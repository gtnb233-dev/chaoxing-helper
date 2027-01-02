import os
import shutil
import sys
import threading
import unicodedata
from typing import Optional

from loguru import logger
from tqdm import tqdm

tqdm_stream = sys.stderr

_CONSOLE_SINK_ID: Optional[int] = None
_FILE_SINK_ID: Optional[int] = None
_INLINE_LOCK = threading.RLock()
_LAST_INLINE_PROGRESS_COLS: int = 0
_INLINE_VT_ENABLED: Optional[bool] = None


def _display_width(text: str) -> int:
    """计算字符串在等宽终端中的真实显示列宽（中日韩全角字符按 2 列计算）。"""
    w = 0
    for ch in text:
        if unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def _fit_terminal_width(text: str, max_cols: int) -> str:
    """将单行进度严格裁剪至终端列宽以内，防止自动折行导致 \\r 原地覆盖失效。"""
    if max_cols < 20 or _display_width(text) <= max_cols:
        return text
    # 优先保留右侧进度条与百分比/时长（以 " |" 为界），只截断左侧过长的视频标题
    # 中文 Windows 终端常将 "…"（East Asian Width = A）按 2 列渲染，固定预留 2 列防止贴边折行
    ellipsis_cols = 2
    sep_idx = text.find(" |")
    if sep_idx > 0:
        left = text[:sep_idx]
        right = text[sep_idx:]
        right_w = _display_width(right)
        budget = max_cols - right_w - ellipsis_cols
        if budget >= 12:
            acc = []
            cur = 0
            for ch in left:
                cw = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
                if cur + cw > budget:
                    break
                acc.append(ch)
                cur += cw
            return "".join(acc).rstrip() + "…" + right
    # 兜底整体裁剪
    acc = []
    cur = 0
    for ch in text:
        cw = 0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1)
        if cur + cw > max_cols - ellipsis_cols:
            break
        acc.append(ch)
        cur += cw
    return "".join(acc) + "…"


_COMPACT_CONSOLE_FMT = "{time:HH:mm:ss} | {level: <5} | {message}"
_VERBOSE_CONSOLE_FMT = (
    "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
    "<level>{level: <8}</level> | "
    "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
    "<level>{message}</level>"
)
_VERBOSE_PLAIN_FMT = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}"
_COMPACT_COLOR_FMT = "<green>{time:HH:mm:ss}</green> | <level>{level: <5}</level> | <level>{message}</level>"


def _supports_ansi_color(stream) -> bool:
    """仅当输出目标是支持 VT100 的真实交互终端时启用彩色转义，管道/旧版 cmd 一律纯文本防乱码。"""
    if os.environ.get("NO_COLOR") or os.environ.get("CX_NO_COLOR"):
        return False
    try:
        if not stream or not stream.isatty():
            return False
    except Exception:
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        std_id = -12 if stream is sys.stderr else -11
        handle = kernel32.GetStdHandle(std_id)
        if not handle or handle == -1:
            return False
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        if mode.value & ENABLE_VIRTUAL_TERMINAL_PROCESSING:
            return True
        return bool(kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


def clear_inline_progress() -> None:
    """若此前在真实终端画过单行原地进度条，打印普通日志前先清掉该行避免文字叠字。"""
    global _LAST_INLINE_PROGRESS_COLS
    with _INLINE_LOCK:
        if _LAST_INLINE_PROGRESS_COLS <= 0:
            return
        try:
            if tqdm_stream.isatty():
                if _INLINE_VT_ENABLED:
                    tqdm_stream.write("\r\x1b[2K")
                else:
                    tqdm_stream.write("\r" + (" " * _LAST_INLINE_PROGRESS_COLS) + "\r")
                tqdm_stream.flush()
        except Exception:
            pass
        _LAST_INLINE_PROGRESS_COLS = 0


def emit_inline_progress(text: str) -> None:
    """单行原地更新进度：TTY 按中文真实列宽截断并 \\r 原地覆盖，永不折行刷屏；非 TTY 输出单行。"""
    global _LAST_INLINE_PROGRESS_COLS, _INLINE_VT_ENABLED
    clean = " ".join(str(text or "").splitlines()).strip()
    if not clean:
        return
    with _INLINE_LOCK:
        try:
            if tqdm_stream.isatty():
                if _INLINE_VT_ENABLED is None:
                    _INLINE_VT_ENABLED = _supports_ansi_color(tqdm_stream)
                cols = shutil.get_terminal_size((100, 24)).columns
                fitted = _fit_terminal_width(clean, max(40, cols - 2))
                cur_cols = _display_width(fitted)
                if _INLINE_VT_ENABLED:
                    tqdm_stream.write(f"\r\x1b[2K{fitted}")
                else:
                    pad = max(0, _LAST_INLINE_PROGRESS_COLS - cur_cols)
                    tqdm_stream.write(f"\r{fitted}{' ' * pad}")
                tqdm_stream.flush()
                _LAST_INLINE_PROGRESS_COLS = cur_cols
            else:
                tqdm_stream.write(f"{clean}\n")
                tqdm_stream.flush()
        except Exception:
            pass


def tqdm_sink(msg):
    with _INLINE_LOCK:
        clear_inline_progress()
        tqdm.write(msg.rstrip(), file=tqdm_stream)
        tqdm_stream.flush()


def configure_logging(
    *,
    verbose: bool = False,
    log_dir: Optional[str] = None,
    profile_name: str = "",
) -> Optional[str]:
    """调整控制台日志级别，并按需启用 logs/ 按日轮转文件落盘。"""
    global _CONSOLE_SINK_ID, _FILE_SINK_ID
    level = "DEBUG" if verbose else "INFO"
    use_color = _supports_ansi_color(tqdm_stream)
    if verbose:
        console_fmt = _VERBOSE_CONSOLE_FMT if use_color else _VERBOSE_PLAIN_FMT
    else:
        console_fmt = _COMPACT_COLOR_FMT if use_color else _COMPACT_CONSOLE_FMT
    try:
        if _CONSOLE_SINK_ID is not None:
            logger.remove(_CONSOLE_SINK_ID)
    except Exception:
        pass
    _CONSOLE_SINK_ID = logger.add(
        tqdm_sink,
        level=level,
        format=console_fmt,
        colorize=use_color,
        enqueue=True,
        diagnose=False,
        backtrace=bool(verbose),
    )

    log_path: Optional[str] = None
    if log_dir:
        try:
            if _FILE_SINK_ID is not None:
                logger.remove(_FILE_SINK_ID)
        except Exception:
            pass
        try:
            os.makedirs(log_dir, exist_ok=True)
            safe_profile = "".join(c if (c.isalnum() or c in "-_") else "_" for c in str(profile_name or "")).strip("_")[:32]
            prefix = f"run_{safe_profile}_" if safe_profile else "run_"
            log_path = os.path.join(log_dir, f"{prefix}{{time:YYYY-MM-DD}}.log")
            _FILE_SINK_ID = logger.add(
                log_path,
                level="DEBUG" if verbose else "INFO",
                encoding="utf-8",
                rotation="10 MB",
                retention="14 days",
                enqueue=True,
                diagnose=False,
                backtrace=bool(verbose),
            )
        except Exception:
            _FILE_SINK_ID = None
            log_path = None
    return log_path


logger.remove()
_INIT_COLOR = _supports_ansi_color(tqdm_stream)
_CONSOLE_SINK_ID = logger.add(
    tqdm_sink,
    level="INFO",
    format=_COMPACT_COLOR_FMT if _INIT_COLOR else _COMPACT_CONSOLE_FMT,
    colorize=_INIT_COLOR,
    enqueue=True,
    diagnose=False,
    backtrace=False,
)
