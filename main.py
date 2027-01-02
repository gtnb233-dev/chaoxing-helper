# -*- coding: utf-8 -*-
import argparse
import configparser
import getpass
import os
import random
import re
import sys
import warnings
from pathlib import Path
from typing import Any

from requests import RequestException
from tqdm import tqdm

from api.answer import Tiku
from api.base import Chaoxing, Account, StudyResult
from api.cookies import SessionManager
from api.exceptions import LoginError, InputFormatError, BrowserStudyStopped
from api.logger import logger
from api.progress import Status, course_progress, exit_code
from api.scheduler import ChapterResult, ChapterTask, TaskCancelled, run_tasks, validate_concurrency, wait_or_cancel
from api.live import Live, LiveProcessor
from api.process import increase_learning_count_for_course, sign_in_course

DEFAULT_CONFIG = Path(__file__).resolve().with_name("config.ini")


def str_to_bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


_SUBCOMMANDS = frozenset({"study", "status", "exam", "bank", "auth", "menu"})
_OPTS_WITH_VALUE = frozenset({
    "-c", "--config", "-u", "--username", "-p", "--password",
    "-l", "--list", "-s", "--speed", "-j", "--jobs",
    "-a", "--notopen-action", "--profile", "--video-mode", "--mode",
    "--proxy", "--exam-action", "--course", "--merge-bank",
    "--retry-interval", "-tc", "--target-count",
})


def _extract_subcommand(raw_argv: list[str]) -> tuple[str, list[str], list[str]]:
    """从参数列表中识别统一子命令及位置参数，支持选项与位置参数任意穿插。"""
    subcmd = ""
    sub_pos: list[str] = []
    remaining: list[str] = []
    i = 0
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok in _OPTS_WITH_VALUE:
            remaining.append(tok)
            if i + 1 < len(raw_argv):
                remaining.append(raw_argv[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok.startswith("-"):
            remaining.append(tok)
            i += 1
            continue
        if not subcmd and tok.lower() in _SUBCOMMANDS:
            subcmd = tok.lower()
            i += 1
            continue
        if subcmd:
            sub_pos.append(tok)
            i += 1
            continue
        remaining.append(tok)
        i += 1
    return subcmd, sub_pos, remaining


def parse_args(argv: list[str] | None = None):
    """解析统一子命令与命令行参数（Plan B：带子命令直达，无参/menu 进交互菜单）。"""
    parser = argparse.ArgumentParser(
        prog="cx.cmd",
        description=(
            "超星学习助手单一核心 CLI（默认命令行静默执行，遇人脸按需弹浏览器）\n"
            "子命令:\n"
            "  cx.cmd                          启动极简交互菜单 (Plan B)\n"
            "  cx.cmd status [-l 课程ID]        查询平台真实任务点进度与进度条\n"
            "  cx.cmd study  [-l all|课程ID]    单课串行自动学习（顺序解锁）\n"
            "  cx.cmd exam   [pending|retake|resume|harvest] [--course ID]\n"
            "  cx.cmd bank   [stats|search 关键词|harvest|merge 路径|export]\n"
            "  cx.cmd auth   [status|set|clear] 管理 Windows 凭据管理器加密账密"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    parser.add_argument("--use-cookies", action="store_true", help="使用cookies登录")
    parser.add_argument("-c", "--config", type=str, default=None, help="配置文件路径（子命令默认使用 config.ini）")
    parser.add_argument("-u", "--username", type=str, default=None, help="临时手机号账号（不落盘）")
    parser.add_argument("-p", "--password", type=str, default=None, help="临时登录密码（不落盘）")
    parser.add_argument("-l", "--list", type=str, default=None, help="课程ID列表，逗号分隔（all 表示全部课程）")
    parser.add_argument("-s", "--speed", type=float, default=1.0, help="视频播放倍速 (默认1.0, 禁倍速自动锁1.0)")
    parser.add_argument("-j", "--jobs", type=int, default=1, help="同时进行的章节数 (默认1, 单课串行)")
    parser.add_argument("-v", "--verbose", "--debug", action="store_true", help="输出 DEBUG 调试日志")
    parser.add_argument(
        "-a", "--notopen-action", type=str, default="retry",
        choices=["retry", "ask", "continue"],
        help="遇到关闭任务点时的行为: retry / ask / continue",
    )
    parser.add_argument("--auto-sign", action="store_true", help="自动签到")
    parser.add_argument("--no-exam", action="store_true", help="本次运行不自动做在线考试")
    parser.add_argument("--exam-only", action="store_true", help="只做在线考试，跳过视频/章节学习")
    parser.add_argument("--menu", action="store_true", help="启动交互式控制台菜单")
    parser.add_argument("--profile", type=str, default=None, help="指定凭据/档案别名")
    parser.add_argument(
        "--video-mode", type=str, default=None,
        choices=["protocol", "auto", "browser", "browser_silent"],
        help="视频播放模式：protocol / auto / browser / browser_silent",
    )
    parser.add_argument("--browser-headless", dest="browser_headless", action="store_true", default=None, help="浏览器静默后台运行")
    parser.add_argument("--browser-visible", dest="browser_headless", action="store_false", help="浏览器前台可见运行")
    parser.add_argument("--mode", type=str, default=None, choices=["safe", "fast"], help="运行档位：safe / fast")
    parser.add_argument("--proxy", type=str, default=None, help="本次运行专属代理 URL")
    parser.add_argument(
        "--exam-action", type=str, default=None,
        choices=["pending", "retake", "resume", "harvest"],
        help="单科智能考试动作：pending / retake / resume / harvest",
    )
    parser.add_argument("--course", type=str, default=None, help="指定单门课程 courseId")
    parser.add_argument("--force-submit", action="store_true", help="覆盖低覆盖率保草稿保护，强制交卷")
    parser.add_argument("--pause-on-low-cover", action="store_true", help="覆盖率不足时保草稿不交卷")
    parser.add_argument("--harvest-banks", action="store_true", help="收割全部已交考卷与已批阅测验写入主库")
    parser.add_argument("--merge-bank", type=str, default=None, help="合并外部题库目录或 JSON 文件回主库")
    parser.add_argument("--retry-interval", type=float, default=1.0, help="重试等待秒数 (默认1.0)")
    parser.add_argument("-lc", "--add-learning-count", action="store_true", help="开启章节学习次数增加模式")
    parser.add_argument("-tc", "--target-count", type=int, default=100, help="章节学习次数目标总次数 (默认100)")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if len(raw_argv) == 1 and raw_argv[0] in {"-h", "--help"}:
        parser.print_help()
        sys.exit(0)

    subcmd, sub_pos, remaining = _extract_subcommand(raw_argv)
    args = parser.parse_args(remaining)
    args.subcommand = subcmd
    args.sub_args = sub_pos

    if subcmd and not args.config and DEFAULT_CONFIG.is_file():
        args.config = str(DEFAULT_CONFIG)

    if subcmd == "menu":
        args.menu = True
    elif subcmd in ("study", "status"):
        if sub_pos:
            if args.list:
                parser.error(f"子命令 {subcmd} 不能同时通过位置参数与 -l 指定课程列表")
            args.list = ",".join(sub_pos)
    elif subcmd == "exam":
        if sub_pos and sub_pos[0].lower() in ("pending", "retake", "resume", "harvest"):
            args.exam_action = sub_pos[0].lower()
            extra_courses = [x.strip() for x in sub_pos[1:] if x.strip()]
            if extra_courses and not args.course:
                if len(extra_courses) == 1:
                    args.course = extra_courses[0]
                elif not args.list:
                    args.list = ",".join(extra_courses)
        else:
            args.exam_only = True
            if sub_pos and not args.list:
                args.list = ",".join(sub_pos)

    return args


def read_config(config_path):
    config = configparser.ConfigParser(interpolation=None)
    with Path(config_path).open(encoding="utf-8-sig") as stream:
        config.read_file(stream)
    return config


def load_config_from_file(config_path):
    """从配置文件加载设置"""
    config = read_config(config_path)

    common_config: dict[str, Any] = {}
    tiku_config: dict[str, Any] = {}
    notification_config: dict[str, Any] = {}

    # 检查并读取common节
    if config.has_section("common"):
        common_config = dict(config.items("common"))
        # 处理course_list，将字符串转换为列表（兼容中英文逗号、分号与空格）
        if "course_list" in common_config and common_config["course_list"]:
            common_config["course_list"] = [
                item.strip() for item in re.split(r"[,，;；\s]+", str(common_config["course_list"]))
                if item.strip()
            ]
        # 处理speed，将字符串转换为浮点数
        if "speed" in common_config:
            common_config["speed"] = float(common_config["speed"])
        if "jobs" in common_config:
            common_config["jobs"] = int(common_config["jobs"])
        # 处理notopen_action，设置默认值为retry
        if "notopen_action" not in common_config:
            common_config["notopen_action"] = "retry"
        if "retry_interval" in common_config:
            common_config["retry_interval"] = float(common_config["retry_interval"])
        else:
            common_config["retry_interval"] = 1.0
        if "work_max_retries" in common_config:
            try:
                common_config["work_max_retries"] = int(common_config["work_max_retries"])
            except ValueError:
                common_config["work_max_retries"] = 3
        else:
            common_config["work_max_retries"] = 3
        if "work_redo_enabled" in common_config:
            common_config["work_redo_enabled"] = str_to_bool(common_config["work_redo_enabled"])
        if "use_cookies" in common_config:
            common_config["use_cookies"] = str_to_bool(common_config["use_cookies"])
        if "auto_sign" in common_config:
            common_config["auto_sign"] = str_to_bool(common_config["auto_sign"])
        else:
            common_config["auto_sign"] = False
        if "add_learning_count" in common_config:
            common_config["add_learning_count"] = str_to_bool(common_config["add_learning_count"])
        if "target_count" in common_config:
            common_config["target_count"] = int(common_config["target_count"])
        # 禁止从配置文件读取明文账号或密码（统一交由 Windows 凭据管理器加密保管）
        raw_cfg_u = str(common_config.pop("username", "") or "").strip()
        raw_cfg_p = str(common_config.pop("password", "") or "").strip()
        if raw_cfg_u or raw_cfg_p:
            logger.warning(
                "检测到配置文件中存在明文账号或密码，已自动忽略。请删除配置内明文并运行 cx.cmd auth set 加密保存到 Windows 凭据管理器。"
            )
        for bool_key in (
            "use_env_proxy",
            "skip_completed_courses",
            "face_auto_capture",
            "fast_skip_probe",
            "device_isolation",
            "check_exit_ip",
            "file_log",
            "browser_headless",
            "auto_sequential_unlock",
        ):
            if bool_key in common_config:
                common_config[bool_key] = str_to_bool(common_config[bool_key])
        for float_key in ("work_delay_per_question", "course_switch_delay", "doc_read_delay"):
            if float_key in common_config:
                try:
                    common_config[float_key] = max(0.0, float(common_config[float_key]))
                except ValueError:
                    common_config[float_key] = 0.0
        if "special_read_seconds" in common_config:
            try:
                common_config["special_read_seconds"] = max(10, int(common_config["special_read_seconds"]))
            except ValueError:
                common_config["special_read_seconds"] = 60
        for str_key in ("video_mode", "proxy_url", "profile", "browser_channel"):
            if str_key in common_config and common_config[str_key] is not None:
                val = str(common_config[str_key]).strip()
                common_config[str_key] = val.lower() if str_key == "video_mode" else val

    # 检查并读取tiku节
    if config.has_section("tiku"):
        tiku_config = dict(config.items("tiku"))
        # 处理数值类型转换
        for key in ["delay", "cover_rate"]:
            if key in tiku_config:
                tiku_config[key] = float(tiku_config[key])

    # 检查并读取notification节
    if config.has_section("notification"):
        notification_config = dict(config.items("notification"))

    return common_config, tiku_config, notification_config


def default_exam_config():
    """在线考试自动作答默认配置（[exam] 节缺省时使用）。"""
    return {
        "enabled": True,
        "auto_submit": True,
        "allow_retake": False,
        "min_cover_rate": 0.5,
        "pause_on_low_cover": False,
        "auto_harvest_bank": False,
        "bank_dir": "",
        "fill_missing": True,
        "auto_retake": True,
        "retake_max_times": 1,
        "retake_pass_score": 60.0,
        "headless": True,
        "browser_channel": "chrome",
        "captcha_ncc_threshold": 0.75,
        "captcha_max_attempts": 9,
        "captcha_api_url": "",
        "exam_min_seconds": 0.0,
        "face_auto_capture": True,
        "bank": "",
    }


def load_exam_config(config_path):
    """读取 [exam] 节；不修改 load_config_from_file 的 3 元组返回以兼容已有调用。"""
    cfg = default_exam_config()
    if not config_path:
        return cfg
    config = read_config(config_path)
    if config.has_section("tiku"):
        tiku_raw = dict(config.items("tiku"))
        if str(tiku_raw.get("bank_dir", "") or "").strip():
            cfg["bank_dir"] = str(tiku_raw["bank_dir"]).strip()
        if "auto_harvest_bank" in tiku_raw:
            cfg["auto_harvest_bank"] = str_to_bool(tiku_raw["auto_harvest_bank"])
    if not config.has_section("exam"):
        return cfg
    raw = dict(config.items("exam"))
    for key in (
        "enabled",
        "auto_submit",
        "allow_retake",
        "headless",
        "fill_missing",
        "auto_retake",
        "face_auto_capture",
        "pause_on_low_cover",
        "auto_harvest_bank",
    ):
        if key in raw:
            cfg[key] = str_to_bool(raw[key])
    for key in ("min_cover_rate", "captcha_ncc_threshold", "retake_pass_score", "exam_min_seconds"):
        if key in raw:
            try:
                cfg[key] = float(raw[key])
            except ValueError:
                pass
    for key in ("captcha_max_attempts", "retake_max_times"):
        if key in raw:
            try:
                cfg[key] = int(raw[key])
            except ValueError:
                pass
    for key in ("browser_channel", "bank", "bank_dir", "captcha_api_url"):
        if key in raw and str(raw[key]).strip():
            cfg[key] = str(raw[key]).strip()
    return cfg


def build_config_from_args(args):
    """从命令行参数构建配置"""
    common_config = {
        "use_cookies": args.use_cookies,
        "username": args.username,
        "password": args.password,
        "course_list": [
            item.strip() for item in re.split(r"[,，;；\s]+", str(args.list)) if item.strip()
        ] if args.list else None,
        "speed": args.speed or 1.0,
        "jobs": args.jobs,
        "notopen_action": args.notopen_action or "retry",
        "retry_interval": args.retry_interval,
        "auto_sign": args.auto_sign,
        "add_learning_count": args.add_learning_count,
        "target_count": args.target_count,
    }
    return common_config, {}, {}


def init_config():
    """初始化配置"""
    args = parse_args()

    if args.config:
        common_config, tiku_config, notification_config = load_config_from_file(args.config)
        exam_config = load_exam_config(args.config)
    else:
        common_config, tiku_config, notification_config = build_config_from_args(args)
        exam_config = default_exam_config()
    cli_u = str(getattr(args, "username", None) or "").strip()
    cli_p = str(getattr(args, "password", None) or "")
    if bool(cli_u) != bool(cli_p):
        raise LoginError("命令行指定临时账号时必须同时提供 -u 与 -p，已拒绝静默回退已存凭据。")
    if cli_u and cli_p:
        common_config["username"] = cli_u
        common_config["password"] = cli_p
        common_config["_cli_cred_override"] = True
    if getattr(args, "no_exam", False):
        exam_config["enabled"] = False
    exam_config["exam_only"] = bool(getattr(args, "exam_only", False))
    if getattr(args, "list", None):
        parsed_list = [
            item.strip() for item in re.split(r"[,，;；\s]+", str(args.list)) if item.strip()
        ]
        common_config["course_list"] = parsed_list
        common_config["_cli_list"] = parsed_list
    if getattr(args, "pause_on_low_cover", False):
        exam_config["pause_on_low_cover"] = True
    if getattr(args, "force_submit", False):
        exam_config["pause_on_low_cover"] = False
        exam_config["auto_submit"] = True
    if getattr(args, "verbose", False):
        common_config["verbose"] = True
    if getattr(args, "profile", None):
        common_config["profile"] = str(args.profile).strip()
        common_config["device_isolation"] = True
    if getattr(args, "proxy", None):
        common_config["proxy_url"] = str(args.proxy).strip()
        common_config["use_env_proxy"] = False
        common_config["_cli_proxy_override"] = True
    if getattr(args, "video_mode", None):
        common_config["video_mode"] = str(args.video_mode).strip().lower()
    if getattr(args, "browser_headless", None) is not None:
        common_config["browser_headless"] = bool(args.browser_headless)
    elif "browser_headless" not in common_config:
        common_config["browser_headless"] = True
    if "auto_sequential_unlock" not in common_config:
        common_config["auto_sequential_unlock"] = True
    mode = getattr(args, "mode", None)
    if mode == "safe":
        common_config["speed"] = 1.0
        common_config["jobs"] = 1
        common_config["video_mode"] = "auto"
        common_config["fast_skip_probe"] = False
        common_config["doc_read_delay"] = max(15.0, float(common_config.get("doc_read_delay", 0.0) or 0.0))
    elif mode == "fast":
        common_config["video_mode"] = "protocol"
        if int(common_config.get("jobs", 1) or 1) < 4:
            common_config["jobs"] = 4
        logger.warning("已手动切换到极速兼容档（protocol + 多并发），学校严管或人脸抓拍课程存在清零风险")
    for cli_key in ("menu", "exam_action", "course", "harvest_banks", "merge_bank", "force_submit", "subcommand", "sub_args"):
        val = getattr(args, cli_key, None)
        if val:
            common_config[f"_cli_{cli_key}"] = val
    return common_config, tiku_config, notification_config, exam_config, args.config


def prompt_login():
    if not sys.stdin or not sys.stdin.isatty():
        raise LoginError("请从交互式终端启动，以便隐藏账号和密码。")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            username = getpass.getpass("学习通账号（输入不显示）：").strip()
            if not username:
                raise LoginError("账号不能为空。")
            password = getpass.getpass("登录密码（输入不显示）：")
            if not password:
                raise LoginError("密码不能为空。")
    except (EOFError, OSError, getpass.GetPassWarning):
        raise LoginError("终端无法安全读取输入，请在系统终端中重试。") from None
    return username, password


def init_chaoxing(common_config, tiku_config, config_path=None, *, query_only=False):
    """配置只读。交互输入只交给本次运行的客户端。"""
    # 默认阻断 HTTP_PROXY/HTTPS_PROXY 环境变量代理，防止超星流量误走梯子或与浏览器出口分裂
    proxy_url = str(common_config.get("proxy_url", "") or "").strip()
    use_env_proxy = bool(common_config.get("use_env_proxy", False))
    SessionManager.set_proxy(proxy_url, use_env_proxy=use_env_proxy)

    # 无条件先取出并清除一次性环境变量凭据，严禁残留给 Playwright/浏览器子进程继承
    env_u = os.environ.pop("CX_RUN_USER", "").strip()
    env_p = os.environ.pop("CX_RUN_PASS", "")
    if not common_config.get("_cli_cred_override") and (bool(env_u) != bool(env_p)):
        raise LoginError("一次性环境变量 CX_RUN_USER 与 CX_RUN_PASS 必须同时设置，已拒绝静默回退已存凭据。")
    username = str(common_config.get("username") or "").strip() if common_config.get("_cli_cred_override") else ""
    password = str(common_config.get("password") or "") if common_config.get("_cli_cred_override") else ""
    if common_config.get("_cli_cred_override") and (bool(username) != bool(password)):
        raise LoginError("临时账号与密码必须同时提供，已拒绝静默回退已存凭据。")
    # 凭据优先级：CLI 显式 -u/-p > 一次性环境变量 CX_RUN_USER/CX_RUN_PASS > Windows 原生凭据管理器 > 隐藏交互输入
    if env_u and env_p and not common_config.get("_cli_cred_override"):
        username, password = env_u, env_p
    if not common_config.get("use_cookies") and not (username and password):
        try:
            from api.cred_store import load_credential, mask_username
            cred = load_credential(profile=str(common_config.get("profile") or ""))
            if cred:
                username, password = cred
                logger.info("已从 Windows 凭据管理器读取账号: {}", mask_username(username))
        except Exception as exc:
            logger.debug("读取 Windows 凭据管理器跳过: {}", type(exc).__name__)
    if not common_config.get("use_cookies") and not (username and password):
        username, password = prompt_login()
    account = Account(username, password)

    # 若启用设备随机化/多账号隔离，绑定独立虚拟终端档案与出口代理
    device_profile = None
    profile_lock = None
    if not query_only and (common_config.get("device_isolation") or common_config.get("profile")):
        try:
            from api.device_profile import AccountProcessLock, ProfileManager, account_profile_id
            pm = ProfileManager()
            ident = str(common_config.get("profile") or username or "default")
            cli_override = bool(common_config.get("_cli_proxy_override"))
            has_existing_profile = os.path.isfile(pm._profile_path(account_profile_id(ident)))
            # 已存在的虚拟终端档案必须保留其自身专属出口配置，不能被 config.ini 全局代理覆写
            use_cfg_proxy_default = (not cli_override) and (not has_existing_profile)
            device_profile = pm.get_or_create(
                ident,
                preferred_channel=str(common_config.get("browser_channel", "") or ""),
                proxy_mode=(("custom" if proxy_url else ("env" if use_env_proxy else None)) if use_cfg_proxy_default else None),
                proxy_url=((proxy_url if proxy_url else None) if use_cfg_proxy_default else None),
                persist=True,
            )
            # 命令行 --proxy 仅作为本次运行的内存临时覆盖，不永久改写已持久化的虚拟终端档案
            if cli_override and proxy_url:
                device_profile.proxy_mode = "custom"
                device_profile.proxy_url = proxy_url
            SessionManager.set_active_profile(device_profile)
            profile_lock = AccountProcessLock(pm.profiles_dir, device_profile.profile_id)
            ok_lock, lock_msg = profile_lock.acquire()
            if not ok_lock:
                raise LoginError(lock_msg)
            logger.info(
                "已启用独立虚拟终端档案 {} | 浏览器={} | 分辨率={}x{} | 出口={}",
                device_profile.profile_id,
                device_profile.browser_channel,
                device_profile.screen_width,
                device_profile.screen_height,
                device_profile.proxy_url if device_profile.proxy_mode == "custom" else device_profile.proxy_mode,
            )
        except LoginError:
            raise
        except Exception as exc:
            logger.warning("初始化虚拟终端档案跳过: {}", exc)

    if query_only:
        return Chaoxing(account=account)

    try:
        # 设置题库
        tiku = Tiku.get_tiku_from_config(tiku_config, config_path=config_path)  # 载入本地题库
        tiku.init_tiku()  # 初始化本地题库

        query_delay = tiku_config.get("delay", 0)
        work_max_retries = common_config.get("work_max_retries", 3)
        work_redo_enabled = common_config.get("work_redo_enabled", False)

        auto_harvest = str_to_bool(tiku_config.get("auto_harvest_bank", False))
        bank_dir = str(tiku_config.get("bank_dir", "") or "").strip()
        special_state = ""
        if device_profile is not None:
            special_state = str(Path(device_profile.browser_data_dir).parent / "_special_read_done.json")

        # 实例化超星API
        chaoxing = Chaoxing(
            account=account,
            tiku=tiku,
            query_delay=query_delay,
            work_max_retries=work_max_retries,
            work_redo_enabled=work_redo_enabled,
            video_mode=common_config.get("video_mode", "protocol"),
            browser_headless=bool(common_config.get("browser_headless", True)),
            face_auto_capture=bool(common_config.get("face_auto_capture", True)),
            fast_skip_probe=bool(common_config.get("fast_skip_probe", False)),
            work_delay_per_question=float(common_config.get("work_delay_per_question", 0.0) or 0.0),
            doc_read_delay=float(common_config.get("doc_read_delay", 0.0) or 0.0),
            special_read_seconds=common_config.get("special_read_seconds"),
            special_read_state_file=special_state,
            auto_harvest_bank=auto_harvest,
            bank_dir=bank_dir,
            browser_channel=(device_profile.browser_channel if device_profile else common_config.get("browser_channel", "msedge")),
        )
        chaoxing._device_profile = device_profile
        chaoxing._profile_lock = profile_lock
        return chaoxing
    except BaseException:
        if profile_lock is not None:
            try:
                profile_lock.release()
            except Exception:
                pass
        raise


def process_job(chaoxing: Chaoxing, course: dict, job: dict, job_info: dict, speed: float) -> StudyResult:
    """处理单个任务点"""
    # 视频任务
    if job["type"] == "video":
        logger.trace(f"识别到视频任务, 任务章节: {course['title']} 任务ID: {job['jobid']}")
        # 超星的接口没有返回当前任务是否为Audio音频任务
        video_result = chaoxing.study_video(
            course, job, job_info, _speed=speed, _type="Video"
        )
        if video_result is StudyResult.TIMEOUT:
            return video_result
        if video_result.is_failure():
            logger.warning("当前任务非视频任务, 正在尝试音频任务解码")
            video_result = chaoxing.study_video(
                course, job, job_info, _speed=speed, _type="Audio")
        if video_result.is_failure():
            logger.warning(
                f"出现异常任务 -> 任务章节: {course['title']} 任务ID: {job['jobid']}, 已跳过"
            )
        return video_result
    # 文档任务
    elif job["type"] == "document":
        logger.trace(f"识别到文档任务, 任务章节: {course['title']} 任务ID: {job['jobid']}")
        return chaoxing.study_document(course, job)
    # 测验任务
    elif job["type"] == "workid":
        logger.trace(f"识别到章节检测任务, 任务章节: {course['title']}")
        return chaoxing.study_work(course, job, job_info)
    # 阅读任务
    elif job["type"] == "read":
        logger.trace(f"识别到阅读任务, 任务章节: {course['title']}")
        return chaoxing.study_read(course, job, job_info)
    # 直播任务
    elif job["type"] == "live":
        logger.trace(f"识别到直播任务, 任务章节: {course['title']} 任务ID: {job['jobid']}")
        try:
            # 准备直播所需参数
            defaults = {
                "userid": chaoxing.get_uid(),
                "clazzId": course.get("clazzId"),
                "knowledgeid": job_info.get("knowledgeid")
            }

            # 创建直播对象
            live = Live(
                attachment=job,
                defaults=defaults,
                course_id=course.get("courseId")
            )

            # 已在章节工作线程中，直接返回真实结果，避免子线程失败却报告成功。
            return StudyResult.SUCCESS if LiveProcessor.run_live(live, speed) else StudyResult.ERROR
        except Exception as e:
            logger.error(f"处理直播任务时出错: {str(e)}")
            return StudyResult.ERROR

    logger.error(f"未知任务类型: {job['type']}")
    return StudyResult.ERROR


class JobProcessor:
    def __init__(self, chaoxing: Chaoxing, tasks: list[ChapterTask], config: dict[str, Any]):
        """初始化任务处理器."""
        self.chaoxing = chaoxing
        self.speed = config["speed"]
        self.max_tries = 5
        self.tasks = tasks
        self.failed_tasks: list[ChapterTask] = []
        self.worker_num = config.get("jobs", 4)
        self.config = config
        self.retry_interval = config.get("retry_interval", 1.0)

        validate_concurrency(self.worker_num, self.retry_interval)

    def run(self):
        self.failed_tasks.clear()
        for task in self.tasks:
            task.tries = 0
            task.result = ChapterResult.PENDING
        run_tasks(self.tasks, self._needs_retry, self.worker_num, self.retry_interval)

    def _needs_retry(self, task):
        try:
            task.result = process_chapter(self.chaoxing, task.course, task.point, self.speed)
        except TaskCancelled:
            raise
        except BaseException:
            self.failed_tasks.append(task)
            raise
        if task.result is ChapterResult.SUCCESS:
            return False
        if task.result is ChapterResult.NOT_OPEN and self.config["notopen_action"] == "continue":
            logger.warning("章节未开启，跳过: {} - {}", task.course["title"], task.point["title"])
            return False
        if task.result in (ChapterResult.NOT_OPEN, ChapterResult.ERROR):
            task.tries += 1
            if task.tries < self.max_tries:
                logger.warning("重试任务 {} - {} ({}/{})", task.course["title"],
                               task.point["title"], task.tries, self.max_tries)
                return True
        logger.error("任务未完成: {} - {} ({})", task.course["title"], task.point["title"], task.result)
        self.failed_tasks.append(task)
        return False


def process_chapter(chaoxing: Chaoxing, course: dict[str, Any], point: dict[str, Any], speed: float) -> ChapterResult:
    """处理单个章节（支持同章节内看完前置任务后动态解锁后续栏位的自动续刷）。"""
    logger.info(f'当前章节: {point["title"]}')

    # 随机等待，避免请求过快
    chaoxing.rate_limiter.limit_rate(random_time=True, random_min=0, random_max=0.2)

    processed_keys: set[tuple[str, str, str]] = set()
    max_unlock_rounds = 5
    failed = False

    for round_idx in range(max_unlock_rounds):
        # 获取当前章节的所有未完成任务点
        # 注意: 不依赖章节列表的 has_finished 标记(它只表示"访问过"，不代表作业已提交)。
        # decode_course_card 会过滤掉 isPassed 的任务，因此 jobs 为空才是"真正完成"的可靠信号。
        try:
            jobs, job_info = chaoxing.get_job_list(course, point)
        except RequestException as exc:
            logger.error("读取章节失败 ({}): {}", type(exc).__name__, point["title"])
            return ChapterResult.ERROR

        # 发现未开放章节, 根据配置处理
        if job_info.get("notOpen", False):
            return ChapterResult.NOT_OPEN if round_idx == 0 else (ChapterResult.ERROR if failed else ChapterResult.SUCCESS)

        if round_idx == 0 and point.get("has_finished") and not jobs:
            logger.info(f'章节：{point["title"]} 已完成所有任务点')
            return ChapterResult.SUCCESS

        fresh_jobs = []
        for job in jobs:
            jkey = (
                str(job.get("type") or ""),
                str(job.get("jobid") or ""),
                str(job.get("objectid") or job.get("id") or ""),
            )
            if jkey not in processed_keys:
                fresh_jobs.append((jkey, job))

        if not fresh_jobs:
            break

        if round_idx > 0:
            logger.info(
                "[顺序解锁] 章节《{}》前置完成后新解锁 {} 个任务点，继续顺序完成",
                point["title"], len(fresh_jobs),
            )

        round_succeeded = 0
        for jkey, job in fresh_jobs:
            wait_or_cancel()
            processed_keys.add(jkey)
            if process_job(chaoxing, course, job, job_info, speed).is_failure():
                failed = True
            else:
                round_succeeded += 1

        # 仅当本轮有实际完成且未失败、且章节可能存在内嵌顺序解锁时，重新拉一次卡片探测新栏位
        if failed or round_succeeded == 0:
            break
        # 若本章节原本只有一个非视频任务或未开启顺序解锁且无锁标记，仅对包含视频/测验的场景做一次轻探测
        if not any(k[0] in ("video", "workid") for k, _ in fresh_jobs):
            break

    return ChapterResult.ERROR if failed else ChapterResult.SUCCESS


def run_processor(processor):
    original = tqdm.format_sizeof
    try:
        tqdm.format_sizeof = format_time
        processor.run()
    finally:
        tqdm.format_sizeof = original


def _is_course_sequential_locked(points_data: dict[str, Any]) -> tuple[bool, int]:
    """检测课程是否存在“必须看完上一节才能解锁下一节”的顺序锁定特征。"""
    pts = points_data.get("points") or []
    locked_cnt = sum(1 for p in pts if p.get("need_unlock"))
    has_locked = bool(points_data.get("hasLocked")) or locked_cnt > 0
    return has_locked, locked_cnt


def _run_sequential_unlock_course(
    chaoxing: Chaoxing,
    course: dict[str, Any],
    points_list: list[dict[str, Any]],
    config: dict[str, Any],
) -> bool:
    """顺序解锁模式：严格按章节顺序逐节推进，前置完成后自动解除并检查下一节锁定状态。"""
    total_pts = len(points_list)
    speed = float(config.get("speed", 1.0) or 1.0)
    retry_interval = max(0.0, float(config.get("retry_interval", 1.0) or 1.0))
    notopen_action = str(config.get("notopen_action", "retry") or "retry")
    max_unlock_wait_retries = 3
    all_ok = True
    prev_made_progress = False

    for idx, point in enumerate(points_list):
        wait_or_cancel()
        title = point.get("title", f"章节#{idx + 1}")
        locked_tag = " [需前置解锁]" if point.get("need_unlock") else ""
        logger.info(
            "[顺序解锁 {}/{}] 《{}》 -> {}{}",
            idx + 1, total_pts, course["title"], title, locked_tag,
        )
        res = process_chapter(chaoxing, course, point, speed)
        # 若刚完成上一节而平台解锁有短暂延迟，自动短等并刷新课程章节目录同步解锁状态后重试
        tries = 0
        while res is ChapterResult.NOT_OPEN and tries < max_unlock_wait_retries:
            if not prev_made_progress and notopen_action == "continue" and not point.get("need_unlock"):
                break
            tries += 1
            wait_sec = min(3.0, max(0.2, retry_interval * tries))
            logger.info(
                "[顺序解锁] 等待前置章节解锁同步 ({}/{})，{:.1f}s 后刷新章节解锁态并重检: {}",
                tries, max_unlock_wait_retries, wait_sec, title,
            )
            wait_or_cancel(wait_sec)
            try:
                chaoxing.get_course_point(course["courseId"], course["clazzId"], course["cpi"])
            except Exception:
                pass
            res = process_chapter(chaoxing, course, point, speed)

        if res is ChapterResult.SUCCESS:
            prev_made_progress = True
            logger.info("[顺序解锁 {}/{}] 章节已完成，自动推进解锁下一节: {}", idx + 1, total_pts, title)
        elif res is ChapterResult.NOT_OPEN:
            if notopen_action == "continue":
                logger.warning(
                    "[顺序解锁 {}/{}] 章节仍未开放（可能受时间/前序测验限制），按配置跳过: {}",
                    idx + 1, total_pts, title,
                )
            else:
                logger.error(
                    "[顺序解锁 {}/{}] 章节未解锁（请检查上一节测验/视频是否 100% 完成）: {}",
                    idx + 1, total_pts, title,
                )
                all_ok = False
        else:
            # 普通错误重试
            err_tries = 1
            while res is ChapterResult.ERROR and err_tries < 5:
                logger.warning("重试任务 {} - {} ({}/5)", course["title"], title, err_tries)
                if retry_interval > 0:
                    wait_or_cancel(retry_interval)
                res = process_chapter(chaoxing, course, point, speed)
                err_tries += 1
            if res is ChapterResult.SUCCESS:
                prev_made_progress = True
            else:
                logger.error("任务未完成: {} - {} ({})", course["title"], title, res)
                all_ok = False
    return all_ok


def process_courses(chaoxing: Chaoxing, courses, config):
    """严格逐门串行单刷；自动识别顺序解锁课程并按依赖逐节解锁推进。"""
    if not courses:
        return True
    try:
        switch_delay = max(0.0, float(config.get("course_switch_delay", 0.0) or 0.0))
    except (TypeError, ValueError):
        switch_delay = 0.0
    auto_unlock = bool(config.get("auto_sequential_unlock", True))
    all_ok = True
    total = len(courses)
    for idx, course in enumerate(courses):
        logger.info("正在单课串行学习 ({}/{}): {}", idx + 1, total, course["title"])
        points = chaoxing.get_course_point(course["courseId"], course["clazzId"], course["cpi"])
        pts = points.get("points") or []
        has_locked, locked_cnt = _is_course_sequential_locked(points)

        if pts and auto_unlock and has_locked:
            logger.info(
                "[顺序解锁] 自动识别到课程《{}》存在前置解锁栏（{} 个待解锁章节），"
                "已自动切换为逐节顺序解锁模式（jobs=1），看完上一节自动解锁下一节",
                course["title"], locked_cnt,
            )
            original = tqdm.format_sizeof
            try:
                tqdm.format_sizeof = format_time
                course_ok = _run_sequential_unlock_course(chaoxing, course, pts, config)
            finally:
                tqdm.format_sizeof = original
            if not course_ok:
                all_ok = False
        elif pts:
            course_tasks = [ChapterTask(i, point, course) for i, point in enumerate(pts)]
            processor = JobProcessor(chaoxing, course_tasks, config)
            run_processor(processor)
            # 运行时动态识别：若并发模式命中 NOT_OPEN 且同一课程前面有刚成功的章节，自动切换顺序解锁补跑一次
            not_open_tasks = [t for t in course_tasks if t.result is ChapterResult.NOT_OPEN]
            any_succeeded = any(t.result is ChapterResult.SUCCESS for t in course_tasks)
            if auto_unlock and not_open_tasks and any_succeeded and int(config.get("jobs", 1) or 1) > 1:
                logger.info(
                    "[顺序解锁] 运行时检测到课程《{}》有 {} 个章节因前置锁返回未开放，"
                    "自动切换为顺序解锁模式按序复核解锁",
                    course["title"], len(not_open_tasks),
                )
                remaining_pts = [t.point for t in sorted(not_open_tasks, key=lambda x: x.index)]
                original = tqdm.format_sizeof
                try:
                    tqdm.format_sizeof = format_time
                    course_ok = _run_sequential_unlock_course(chaoxing, course, remaining_pts, config)
                finally:
                    tqdm.format_sizeof = original
                if not course_ok:
                    all_ok = False
            elif any(task.result is ChapterResult.ERROR for task in processor.failed_tasks):
                all_ok = False
        if idx + 1 < total and switch_delay > 0:
            pause = random.uniform(switch_delay * 0.7, switch_delay * 1.3)
            logger.info("课程《{}》本轮结束，停留 {:.1f} 秒后切换下一门课程", course["title"], pause)
            wait_or_cancel(pause)
    return all_ok


def process_course(chaoxing: Chaoxing, course: dict[str, Any], config: dict):
    process_courses(chaoxing, [course], config)


def _dedupe_courses(courses):
    """同一 (courseId, clazzId) 只保留一条."""
    course_task = []
    seen_keys = set()
    for course in courses:
        key = (course["courseId"], course["clazzId"])
        if key not in seen_keys:
            course_task.append(course)
            seen_keys.add(key)
    return course_task


def _format_course_list(all_course):
    """生成可读的课程列表, 用于提示或报错."""
    return "\n".join(
        f"  ID: {course['courseId']} 班级ID: {course['clazzId']} 课程名: {course['title']}"
        for course in all_course
    )


def filter_courses(all_course, course_list):
    """过滤要学习的课程"""
    if not course_list:
        # 手动输入要学习的课程ID列表
        print("*" * 10 + "课程列表" + "*" * 10)
        for course in all_course:
            print(f"ID: {course['courseId']} 班级ID: {course['clazzId']} 课程名: {course['title']}")
        print("*" * 28)
        print("提示: 同一 courseId 下若存在多个班级, 将分别完成。")
        try:
            course_list = [
                item.strip()
                for item in re.split(
                    r"[,，;；\s]+",
                    input(
                        "请输入想要学习的课程列表,以逗号或空格分隔,例: 2151141,189191,198198\n"
                    ),
                )
                if item.strip()
            ]
        except Exception as e:
            raise InputFormatError("输入格式错误") from e

    course_list = [str(item).strip() for item in course_list if str(item).strip()]
    if not course_list:
        raise InputFormatError(
            "未指定要学习的课程。请填写课程ID, 或使用 course_list = all 学习全部课程。\n"
            + _format_course_list(all_course)
        )

    # 学习全部课程需要显式声明 all / *, 避免配置写错时扩大刷课范围
    if any(item in ("all", "*") for item in course_list):
        # all / * 只允许单独出现, 否则同列表里的错误课程ID会被一并吞掉、不报错
        if len(course_list) > 1:
            raise InputFormatError(
                f"all / * 表示全部课程, 不能和课程ID混写: {', '.join(course_list)}"
            )
        logger.info("已显式指定学习全部课程")
        return _dedupe_courses(all_course)

    # 筛选需要学习的课程
    wanted = set(course_list)
    course_task = _dedupe_courses(
        [course for course in all_course if course["courseId"] in wanted]
    )

    # 指定的课程ID一个都没匹配上时直接报错, 不能静默回退成全部课程
    matched = {course["courseId"] for course in course_task}
    unmatched = [item for item in course_list if item not in matched]
    if unmatched:
        raise InputFormatError(
            f"课程ID {', '.join(unmatched)} 不在当前账号的课程列表中"
            "（course_list 只接受 courseId, 课程名无效）, 本次未启动任何刷课任务。"
            "可用课程如下:\n" + _format_course_list(all_course)
        )

    return course_task


def format_time(num, suffix='', divisor=''):
    total_time = round(num)
    sec = total_time % 60
    mins = (total_time % 3600) // 60
    hrs = total_time // 3600

    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{sec:02d}"

    return f"{mins:02d}:{sec:02d}"


def _run_exam_phase(course_task, exam_config, notification=None, tiku=None):
    """在线考试自动作答阶段（[exam] enabled 时执行）。"""
    if not exam_config.get("enabled", True):
        logger.info("在线考试自动作答未启用（[exam] enabled=false）")
        return []
    try:
        from api.exam import run_exams
        session = SessionManager.get_session()
        results = run_exams(session, course_task, exam_config, tiku=tiku)
    except Exception as e:
        logger.error("考试流程异常 ({})", type(e).__name__)
        return None
    submitted = [r for r in results if r.get("status") == "submitted"]
    if submitted:
        msg = "; ".join(
            f"{r.get('course', '')}-{r.get('title', '')} {r.get('score', '?')}分"
            for r in submitted
        )
        logger.info("在线考试已完成 {} 场: {}", len(submitted), msg)
    elif not results:
        logger.info("在线考试：没有待做考试或没有可处理的考试")
    if any(r.get("status") in ("error", "unknown") for r in results):
        logger.error("部分考试提交未确认或考试列表查询失败")
        return None
    return results


def _collect_progress(chaoxing, course_task):
    """重新查询平台任务点并打印每门课程的进度。"""
    try:
        records = chaoxing.get_platform_job_progress(course_task) if course_task else {}
    except Exception as exc:
        logger.warning("平台任务点复核失败: {}", type(exc).__name__)
        records = {}
    rows = course_progress(course_task, records)
    for course, progress in rows:
        logger.info("平台任务点进度 {}: {}", course["title"], progress.describe())
    return rows, records


def _rework_courses(course_task, rows, chapters_ok):
    """仅允许本轮范围内、有明确未完成记录的课程再次入队。"""
    if not chapters_ok or exit_code(rows) == 2:
        return []
    return [
        course for course, progress in rows
        if progress.status in (Status.IN_PROGRESS, Status.NOT_STARTED) and course in course_task
    ]


def run_auth_command(action: str = "status", profile: str = "") -> int:
    """管理 Windows 原生凭据管理器中的加密账密（绝不在项目目录落明文）。"""
    from api.cred_store import (
        build_target_name,
        delete_credential,
        is_supported,
        load_credential,
        mask_username,
        save_credential,
    )

    if not is_supported():
        print("当前系统不支持 Windows 凭据管理器。")
        return 2
    act = (action or "status").strip().lower()
    target = build_target_name(profile)
    if act == "status":
        cred = load_credential(profile=profile)
        if cred:
            print(f"已保存 Windows 加密凭据 [{target}] -> 账号: {mask_username(cred[0])}")
        else:
            print(f"未保存 Windows 凭据 [{target}]（运行 cx.cmd auth set 进行加密保存）")
        return 0
    if act == "set":
        u, p = prompt_login()
        save_credential(u, p, profile=profile)
        print(f"已加密保存到 Windows 凭据管理器 [{target}] -> 账号: {mask_username(u)}（项目目录零明文）")
        return 0
    if act == "clear":
        removed = delete_credential(profile=profile)
        print(f"已清除 Windows 凭据 [{target}]。" if removed else f"未找到可清除的凭据 [{target}]。")
        return 0
    print(f"未知 auth 子动作: {action}（支持 status / set / clear）")
    return 2


def run_status_command(common_config: dict[str, Any], config_path: str | None = None) -> int:
    """查询平台真实任务点进度。"""
    try:
        cx = init_chaoxing(common_config, {}, config_path=config_path, query_only=True)
        if common_config.get("device_isolation") or common_config.get("profile"):
            from api.device_profile import ProfileManager
            pm = ProfileManager(project_root=str(Path(__file__).resolve().parent))
            ident = str(common_config.get("profile") or getattr(getattr(cx, "account", None), "username", "") or "default").strip()
            prof = pm.get_or_create(
                ident,
                preferred_channel=str(common_config.get("browser_channel", "") or ""),
                persist=False,
            )
            if common_config.get("_cli_proxy_override") and common_config.get("proxy_url"):
                prof.proxy_mode = "custom"
                prof.proxy_url = str(common_config["proxy_url"]).strip()
            SessionManager.set_active_profile(prof)
        state = cx.login(login_with_cookies=bool(common_config.get("use_cookies", False)))
        if not state.get("status"):
            raise LoginError(state.get("msg") or "登录失败。")
        courses = _dedupe_courses(cx.get_course_list() or [])
        wanted_list = common_config.get("_cli_list")
        if wanted_list:
            if isinstance(wanted_list, str):
                want = [x.strip() for x in re.split(r"[,，;；\s]+", wanted_list) if x.strip()]
            else:
                want = [str(x).strip() for x in wanted_list if str(x).strip()]
            if want and not (len(want) == 1 and want[0].lower() in ("all", "*")):
                want_set = set(want)
                courses = [c for c in courses if str(c.get("courseId", "")) in want_set]
        records = cx.get_platform_job_progress(courses) if courses else {}
        rows = course_progress(courses, records)
    except KeyboardInterrupt:
        return 130
    except LoginError as exc:
        logger.warning("{}", exc)
        return 2
    except Exception as exc:
        logger.warning("进度查询失败，请检查配置和网络 ({})", type(exc).__name__)
        return 2
    finally:
        SessionManager.clear()

    for course, progress in rows:
        flag = {
            Status.COMPLETED: "OK",
            Status.UNKNOWN: "UNKNOWN",
            Status.NO_TASKS: "EMPTY",
        }.get(progress.status, "PENDING")
        bar_w = 20
        if progress.total > 0 and progress.status is not Status.UNKNOWN:
            filled = min(bar_w, int(progress.done * bar_w // progress.total))
            bar = f"[{'#' * filled}{'-' * (bar_w - filled)}]"
        else:
            bar = f"[{'?' * bar_w}]" if progress.status is Status.UNKNOWN else f"[{'-' * bar_w}]"
        print(f"{flag:7s} {bar} {course['courseId']} {course['title']}: {progress.describe()}")
    code = exit_code(rows)
    if code == 2:
        print("TOTAL 未能核实全部课程进度")
    else:
        print(f"TOTAL {sum(p.done for _, p in rows)}/{sum(p.total for _, p in rows)}")
    return code


def run_bank_offline_command(action: str, sub_args: list[str], tiku_config: dict[str, Any]) -> int:
    """离线本地题库查询/统计/搜索/合并/导出（直连唯一主库 E:\\Project\\chaoxing-bank-local）。"""
    from api.bank_store import BankStore, _read_json_dict, normalize_question_key, resolve_bank_dir

    root = str(Path(__file__).resolve().parent)
    bank_dir = resolve_bank_dir(
        str(tiku_config.get("bank_dir", "") or "").strip(),
        project_root=root,
        prefer_existing_only=False,
    )
    store = BankStore(bank_dir, project_root=root)
    act = (action or "stats").strip().lower()

    if act == "stats":
        st = store.stats()
        print(f"唯一本地主库目录: {st['bank_dir']}")
        print(
            f"考试题库: {st['exam_count']} 题 | 章节题库: ID={st['quiz_by_id']} / 题干={st['quiz_by_title']} | "
            f"视频弹题: {st['video_count']} 题 | 待补缺题: {st['missing_count']} 题"
        )
        return 0
    if act == "export":
        meta = store.export_index_files()
        print(f"已刷新导出 CSV 与 Merged JSON: {meta}")
        return 0
    if act == "merge":
        src = sub_args[0].strip().strip('"') if sub_args else ""
        if not src or not os.path.exists(src):
            print("请提供有效的外部题库目录或 JSON 路径，例如: cx.cmd bank merge D:\\other_bank")
            return 2
        counts = store.merge_external_bank(src)
        print(f"合并完成 ({bank_dir}): 考试+{counts['exam']} 章节+{counts['quiz']} 视频弹题+{counts['video']}")
        return 0
    if act == "search":
        q = " ".join(sub_args).strip()
        if not q:
            print("请提供搜索关键词，例如: cx.cmd bank search 思考帽")
            return 2
        q_low = q.lower()
        q_norm = normalize_question_key(q)
        hits: list[tuple[str, str, str]] = []

        def _hit(text: str) -> bool:
            return (q_low in text.lower()) or (bool(q_norm) and q_norm in normalize_question_key(text))

        exam_data = _read_json_dict(store.exam_path)
        for stem, val in (exam_data.get("by_title") or {}).items():
            ans = " | ".join(str(x) for x in (val.get("answer_texts") or [])) if isinstance(val, dict) else str(val)
            if _hit(stem) or _hit(ans):
                hits.append(("考试", stem, ans))
        quiz_data = _read_json_dict(store.quiz_path)
        for stem, ans in (quiz_data.get("by_title") or {}).items():
            if _hit(stem) or _hit(str(ans)):
                hits.append(("章节", stem, str(ans)))
        video_data = _read_json_dict(store.video_path)
        qmap = video_data.get("questions", video_data) if isinstance(video_data, dict) else {}
        if isinstance(qmap, dict):
            for stem, ans in qmap.items():
                ans_s = str(ans.get("answer", "") if isinstance(ans, dict) else ans)
                if _hit(stem) or _hit(ans_s):
                    hits.append(("弹题", stem, ans_s))
        print(f"检索 \"{q}\" 命中 {len(hits)} 条（展示前 20 条）：")
        for idx, (src_tag, stem, ans) in enumerate(hits[:20], 1):
            print(f"  {idx:02d}. [{src_tag}] {stem[:70]}")
            print(f"      答案 => {ans}")
        return 0

    print(f"未知 bank 子动作: {action}（支持 stats / search / harvest / merge / export）")
    return 2


def main():
    """主程序入口"""
    chaoxing = None
    try:
        # 初始化配置
        common_config, tiku_config, notification_config, exam_config, config_path = init_config()

        subcmd = str(common_config.get("_cli_subcommand") or "").strip().lower()
        sub_args = list(common_config.get("_cli_sub_args") or [])

        # Windows 凭据管理（离线无需登录）
        if subcmd == "auth":
            act = sub_args[0] if sub_args else "status"
            return run_auth_command(act, profile=str(common_config.get("profile") or ""))

        # 本地题库中心离线命令（stats / search / export / merge）；harvest 需登录后执行
        if subcmd == "bank":
            bank_act = sub_args[0].lower() if sub_args else "stats"
            if bank_act == "harvest":
                common_config["_cli_harvest_banks"] = True
            else:
                return run_bank_offline_command(bank_act, sub_args[1:], tiku_config)

        # 交互主控菜单模式 (Plan B)
        if common_config.get("_cli_menu"):
            from cli_menu import run_menu
            return run_menu(config_path or str(DEFAULT_CONFIG))

        # 离线合并外部题库模式（无需登录）
        merge_src = common_config.get("_cli_merge_bank")
        if merge_src:
            from api.bank_store import BankStore, resolve_bank_dir
            root = str(Path(__file__).resolve().parent)
            bank_dir = resolve_bank_dir(str(tiku_config.get("bank_dir", "") or ""), project_root=root, prefer_existing_only=False)
            store = BankStore(bank_dir, project_root=root)
            merged_counts = store.merge_external_bank(str(merge_src))
            logger.info("外部题库合并完成 ({}): {}", bank_dir, merged_counts)
            return 0

        # 配置日志级别与按日文件落盘（在 status 与 study 之前统一初始化，不影响未开项的单元测试隔离）
        if common_config.get("verbose") or common_config.get("file_log"):
            from api.logger import configure_logging
            log_dir = str(Path(config_path).resolve().parent / "logs") if (config_path and common_config.get("file_log")) else None
            configure_logging(
                verbose=bool(common_config.get("verbose")),
                log_dir=log_dir,
                profile_name=str(common_config.get("profile") or ""),
            )

        # 平台真实任务点进度速查
        if subcmd == "status":
            return run_status_command(common_config, config_path=config_path)

        if exam_config["exam_only"] and not exam_config["enabled"]:
            logger.warning("考试入口未开启，本次未登录。")
            return 2
        # 强制播放按照配置文件调节
        common_config["speed"] = min(2.0, max(1.0, common_config.get("speed", 1.0)))
        common_config["notopen_action"] = common_config.get("notopen_action", "retry")

        # 初始化增加章节学习次数配置
        add_learning_count = str_to_bool(common_config.get("add_learning_count", False))
        target_count = int(common_config.get("target_count", 100))

        # 初始化超星实例
        chaoxing = init_chaoxing(common_config, tiku_config, config_path=config_path)

        # 可选出口 IP 归属地与同 IP 多账号聚集预警
        if common_config.get("check_exit_ip") and getattr(chaoxing, "_device_profile", None) is not None:
            try:
                from api.device_profile import ProfileManager, check_exit_ip_guard
                prof = chaoxing._device_profile
                guard = check_exit_ip_guard(SessionManager.get_session(), prof.profile_id, ProfileManager().profiles_dir)
                if guard.get("ip"):
                    logger.info("出口 IP 检测: {} ({} {})", guard["ip"], guard.get("country", ""), guard.get("region", ""))
                for w in guard.get("warnings") or []:
                    logger.warning("[网络防清零预警] {}", w)
            except Exception:
                pass

        # 检查当前登录状态
        _login_state = chaoxing.login(login_with_cookies=common_config.get("use_cookies", False))
        if not _login_state["status"]:
            raise LoginError(_login_state["msg"])

        # 获取所有的课程列表并立即去重，防止文件夹重复条目导致重复收割或重复重考
        all_course = _dedupe_courses(chaoxing.get_course_list() or [])

        if not all_course:
            logger.warning("未获取到课程，无法核实进度。")
            return 2

        # 一键收割全部已交考卷 + 已批阅章节测验答案至本地主库
        if common_config.get("_cli_harvest_banks"):
            from api.bank_store import BankStore, resolve_bank_dir
            from api.exam import run_single_course_exam
            sess = SessionManager.get_session()
            total_exam_new = 0
            for c in all_course:
                res = run_single_course_exam(sess, c, action="harvest", exam_config=exam_config)
                total_exam_new += int(res.get("harvested_count") or 0)
            root_dir = str(Path(__file__).resolve().parent)
            bank_dir = resolve_bank_dir(
                str(tiku_config.get("bank_dir", "") or "").strip(),
                project_root=root_dir,
                prefer_existing_only=False,
            )
            store = BankStore(bank_dir, project_root=root_dir)
            work_res = store.harvest_courses_graded_works(chaoxing, sess, all_course, write_course_index=True)
            logger.info(
                "全课程题库收割完成：考卷新增 {} 题、已批阅测验解析 {} 题（新增 {} 题）；当前主库统计={}",
                total_exam_new,
                work_res.get("questions_parsed", 0),
                work_res.get("newly_added", 0),
                work_res.get("stats", {}),
            )
            return 0

        # 单科智能考试动作（pending / retake / resume / harvest）
        exam_action = common_config.get("_cli_exam_action")
        if exam_action:
            from api.exam import run_single_course_exam
            target_cid = str(common_config.get("_cli_course") or "").strip()
            wanted_ids: set[str] = set()
            if target_cid:
                wanted_ids = {x.strip() for x in re.split(r"[,，;；\s]+", target_cid) if x.strip()}
            elif common_config.get("_cli_list"):
                raw_ids = [str(x).strip() for x in common_config["_cli_list"] if str(x).strip()]
                if raw_ids and not (len(raw_ids) == 1 and raw_ids[0].lower() in ("all", "*")):
                    wanted_ids = set(raw_ids)
            candidates = [c for c in all_course if not wanted_ids or str(c.get("courseId")) in wanted_ids]
            if not candidates:
                raise InputFormatError(f"未找到课程 ID={','.join(sorted(wanted_ids))}\n" + _format_course_list(all_course))
            sess = SessionManager.get_session()
            ok_all = True
            for c in candidates:
                res = run_single_course_exam(
                    sess,
                    c,
                    action=str(exam_action),
                    exam_config=exam_config,
                    tiku=getattr(chaoxing, "tiku", None),
                    force_submit=bool(common_config.get("_cli_force_submit")),
                )
                logger.info(
                    "[单科考试:{}] {} -> status={} score={} msg={}",
                    exam_action, c.get("title"), res.get("status"), res.get("score"), res.get("message", ""),
                )
                if res.get("status") in ("error", "unknown", "blocked"):
                    ok_all = False
            return 0 if ok_all else 2

        # 过滤要学习的课程
        course_task = filter_courses(all_course, common_config.get("course_list"))

        # 开始学习
        logger.info(f"课程列表过滤完毕, 当前课程任务数量: {len(course_task)}")

        # 只做在线考试模式：跳过视频/章节学习，直接进入考试阶段
        if exam_config.get("exam_only"):
            logger.info("已指定 --exam-only，跳过视频/章节学习，仅执行在线考试")
            result = _run_exam_phase(course_task, exam_config, tiku=getattr(chaoxing, "tiku", None))
            return 2 if result is None else 0

        # 签到有时效性, 所以在刷课开始前先处理当前进行中的签到
        if common_config.get("auto_sign"):
            logger.info("已开启自动签到, 开始检查签到活动...")
            for course in course_task:
                sign_in_course(chaoxing, course)

        # 按平台真实任务点自动筛选剩余未完成课程，逐门串行单刷
        learning_courses = list(course_task)
        if common_config.get("skip_completed_courses", False) and learning_courses:
            try:
                pre_records = chaoxing.get_platform_job_progress(learning_courses)
            except Exception as exc:
                logger.error("预检课程进度失败，已停止: {}", type(exc).__name__)
                return 2
            pre_rows = course_progress(learning_courses, pre_records)
            if exit_code(pre_rows) == 2:
                logger.error("预检课程进度不完整，已停止")
                return 2
            pending_courses = []
            for course, progress in pre_rows:
                if progress.status is Status.COMPLETED:
                    logger.info("课程《{}》平台任务点已 100% 完成，跳过刷课: {}", course["title"], progress.describe())
                else:
                    pending_courses.append(course)
            learning_courses = pending_courses
            if not learning_courses:
                logger.info("所选课程平台任务点均已完成，跳过学习阶段")

        chapters_ok = process_courses(chaoxing, learning_courses, common_config) if learning_courses else True

        try:
            remedy_rounds = int(common_config.get("remedy_rounds", 2))
        except (TypeError, ValueError):
            remedy_rounds = 2
        remedy_rounds = max(0, min(5, remedy_rounds))

        rows, records = _collect_progress(chaoxing, course_task)
        last_sig = None
        used = 0
        while used < remedy_rounds:
            if chapters_ok and exit_code(rows) == 0:
                break
            need = _rework_courses(learning_courses, rows, chapters_ok)
            if not need:
                break
            sig = tuple(
                (str(course.get("clazzId", "")), progress.status.value, progress.done, progress.total)
                for course, progress in rows
            )
            if sig == last_sig:
                logger.warning("自动补漏后平台进度没有变化，停止重试，请检查未完成任务点。")
                break
            used += 1
            titles = "、".join(str(course.get("title", "")) for course in need)
            logger.warning("检测到未完成内容，开始第 {}/{} 轮自动补漏: {}", used, remedy_rounds, titles)
            chapters_ok = process_courses(chaoxing, need, common_config)
            rows, records = _collect_progress(chaoxing, course_task)
            last_sig = sig

        progress_code = exit_code(rows)
        if not chapters_ok:
            logger.error("部分章节处理失败，未确认全部完成")
            progress_code = 2
        elif progress_code == 0:
            logger.info("所有课程学习任务已完成（平台任务点已核对 100%）")
        elif progress_code == 1:
            logger.warning("存在未完成或暂无任务的课程，未确认全部完成。")
        else:
            logger.warning("未能核实全部课程进度，请稍后重新查询。")

        # 失败、未完成及无法核实时均不得进入后续写入或考试流程。
        if progress_code != 0:
            return progress_code

        # 刷课完成后，如果开启了增加章节学习次数，则执行
        if add_learning_count:
            logger.info("刷课完成，开始增加章节学习次数...")
            common_config["target_count"] = target_count
            count_failed = False
            for course in course_task:
                if increase_learning_count_for_course(chaoxing, course, common_config) is False:
                    count_failed = True
            if count_failed:
                logger.error("部分课程章节学习次数增加失败")
                return 2
            else:
                logger.info("所有课程章节学习次数增加完成")

        if exam_config.get("enabled") and _run_exam_phase(course_task, exam_config, tiku=getattr(chaoxing, "tiku", None)) is None:
            return 2
        return progress_code
    except KeyboardInterrupt:
        logger.info("已取消。")
        return 130
    except (LoginError, InputFormatError, BrowserStudyStopped) as exc:
        logger.error("{}", exc)
        return 2
    except (configparser.Error, OSError, ValueError) as exc:
        logger.error("请检查配置、文件和网络连接 ({})", type(exc).__name__)
        return 2
    except Exception as exc:
        logger.error("运行失败 ({})", type(exc).__name__)
        return 2
    finally:
        if chaoxing is not None:
            lk = getattr(chaoxing, "_profile_lock", None)
            if lk is not None:
                try:
                    lk.release()
                except Exception:
                    pass
        SessionManager.clear()


if __name__ == "__main__":
    sys.exit(main())
