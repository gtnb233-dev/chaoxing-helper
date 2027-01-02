# -*- coding: utf-8 -*-
"""一账号一虚拟终端档案（Device Profile）与多终端网络/锁隔离模块。

设计原则：
1. 跨账号随机隔离、单账号内长期稳定：
   每个账号独立生成并持久化一套真实桌面设备画像（UA、匹配版本的 sec-ch-ua、屏幕分辨率、
   视口、CPU 核数、内存、WebGL 显卡字符串、Canvas/Audio 确定性微扰动种子及独立浏览器数据目录），
   彻底避免多账号共用同一套固定指纹，也避免同一账号在学习中途频繁“瞬间换电脑”。
2. 全通道网络出口强一致：
   每个账号档案独立指定代理出口（direct 国内直连 / env 跟随系统代理 / custom 专属代理 URL），
   同时注入 requests SessionManager、CxCaptcha 与 Playwright 浏览器，杜绝同会话双 IP 分裂。
3. 出口 IP 聚集与海外机房预警：
   按自然日记录本机已使用的出口 IP 与账号映射（脱敏哈希），同一出口 IP 当天跑多个不同账号
   或识别为非中国大陆出口时主动输出预警。
4. 账号级互斥进程锁：
   防止同一账号被误开双进程冲突，同时允许不同账号在各自独立代理下多终端并发运行。
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import socket
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger


_BROWSER_PROFILES = (
    {
        "channel": "msedge",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0",
        "sec_ch_ua": '"Chromium";v="134", "Not:A-Brand";v="24", "Microsoft Edge";v="134"',
    },
    {
        "channel": "msedge",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 Edg/135.0.0.0",
        "sec_ch_ua": '"Chromium";v="135", "Not-A.Brand";v="8", "Microsoft Edge";v="135"',
    },
    {
        "channel": "msedge",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36 Edg/136.0.0.0",
        "sec_ch_ua": '"Chromium";v="136", "Microsoft Edge";v="136", "Not.A/Brand";v="99"',
    },
    {
        "channel": "chrome",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
        "sec_ch_ua": '"Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134"',
    },
    {
        "channel": "chrome",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        "sec_ch_ua": '"Google Chrome";v="135", "Not-A.Brand";v="8", "Chromium";v="135"',
    },
    {
        "channel": "chrome",
        "ua": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
        "sec_ch_ua": '"Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99"',
    },
)

_SCREEN_PRESETS = (
    {"screen_w": 1920, "screen_h": 1080, "avail_h": 1040, "vp_w": 1440, "vp_h": 860},
    {"screen_w": 1920, "screen_h": 1080, "avail_h": 1032, "vp_w": 1366, "vp_h": 820},
    {"screen_w": 1536, "screen_h": 864, "avail_h": 824, "vp_w": 1360, "vp_h": 780},
    {"screen_w": 1600, "screen_h": 900, "avail_h": 860, "vp_w": 1400, "vp_h": 810},
    {"screen_w": 1440, "screen_h": 900, "avail_h": 860, "vp_w": 1320, "vp_h": 800},
    {"screen_w": 2560, "screen_h": 1440, "avail_h": 1392, "vp_w": 1536, "vp_h": 900},
)

_WEBGL_PRESETS = (
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 Laptop GPU Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon(TM) Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6600 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
)

_HW_CONCURRENCY_POOL = (4, 6, 8, 12, 16)
_DEVICE_MEMORY_POOL = (8, 16)
_LOCK_GUARD = threading.Lock()


def mask_account_label(username: str) -> str:
    s = str(username or "").strip()
    if len(s) >= 7:
        return s[:3] + "****" + s[-4:]
    if len(s) >= 3:
        return s[0] + "***" + s[-1]
    return "default"


def account_profile_id(identifier: str) -> str:
    """将账号名/档案名映射为安全的本地档案 ID（不暴露明文手机号在目录/日志中）。"""
    raw = str(identifier or "").strip()
    if not raw:
        return "default"
    # 如果用户传入的是显式档案别名（如 acc_a / profile1），保留安全字符
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{1,31}", raw):
        return raw.lower()
    digest = hashlib.sha256(f"cx-device-v1:{raw}".encode("utf-8")).hexdigest()[:12]
    return f"u_{digest}"


@dataclass
class DeviceProfile:
    """单个账号绑定的持久化虚拟终端画像与网络出口设置（严禁存储明文密码）。"""

    profile_id: str
    label: str = ""
    browser_channel: str = "msedge"
    user_agent: str = ""
    sec_ch_ua: str = ""
    sec_ch_ua_platform: str = '"Windows"'
    accept_language: str = "zh-CN,zh;q=0.9,en;q=0.8"
    screen_width: int = 1920
    screen_height: int = 1080
    avail_height: int = 1040
    viewport_width: int = 1366
    viewport_height: int = 820
    hardware_concurrency: int = 8
    device_memory: int = 8
    webgl_vendor: str = "Google Inc. (Intel)"
    webgl_renderer: str = "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"
    canvas_seed: int = 17
    audio_seed: int = 31
    proxy_mode: str = "direct"  # direct | env | custom
    proxy_url: str = ""
    browser_data_dir: str = ""
    created_at: str = ""
    notes: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def http_headers(self) -> Dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "sec-ch-ua": self.sec_ch_ua,
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": self.sec_ch_ua_platform,
            "Accept-Language": self.accept_language,
        }

    def viewport(self) -> Dict[str, int]:
        return {"width": int(self.viewport_width), "height": int(self.viewport_height)}

    def proxy_settings(self) -> Tuple[bool, str]:
        """返回 (use_env_proxy, explicit_proxy_url)。"""
        mode = str(self.proxy_mode or "direct").strip().lower()
        url = str(self.proxy_url or "").strip()
        if mode == "custom" and url:
            return False, url
        if mode == "env":
            return True, ""
        return False, ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DeviceProfile":
        valid = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        filtered = {k: v for k, v in (data or {}).items() if k in valid}
        if not filtered.get("profile_id"):
            filtered["profile_id"] = "default"
        return cls(**filtered)


def generate_device_profile(
    identifier: str,
    *,
    label: str = "",
    preferred_channel: str = "",
    proxy_mode: str = "direct",
    proxy_url: str = "",
    profiles_dir: str = "",
    randomize: bool = False,
) -> DeviceProfile:
    """按账号/档案标识生成一套协调一致的真实桌面虚拟设备画像。"""
    pid = account_profile_id(identifier)
    if randomize:
        rng = random.SystemRandom()
    else:
        seed_int = int(hashlib.sha256(f"device-seed:{pid}".encode("utf-8")).hexdigest()[:16], 16)
        rng = random.Random(seed_int)

    pool = list(_BROWSER_PROFILES)
    ch = str(preferred_channel or "").strip().lower()
    if ch in ("msedge", "chrome"):
        sub = [p for p in pool if p["channel"] == ch]
        if sub:
            pool = sub
    bp = rng.choice(pool)
    sc = rng.choice(_SCREEN_PRESETS)
    wg_vendor, wg_renderer = rng.choice(_WEBGL_PRESETS)

    data_dir = ""
    if profiles_dir:
        data_dir = os.path.abspath(os.path.join(profiles_dir, pid, "browser_data"))

    return DeviceProfile(
        profile_id=pid,
        label=label or mask_account_label(identifier),
        browser_channel=bp["channel"],
        user_agent=bp["ua"],
        sec_ch_ua=bp["sec_ch_ua"],
        screen_width=sc["screen_w"],
        screen_height=sc["screen_h"],
        avail_height=sc["avail_h"],
        viewport_width=sc["vp_w"],
        viewport_height=sc["vp_h"],
        hardware_concurrency=rng.choice(_HW_CONCURRENCY_POOL),
        device_memory=rng.choice(_DEVICE_MEMORY_POOL),
        webgl_vendor=wg_vendor,
        webgl_renderer=wg_renderer,
        canvas_seed=rng.randint(1, 250),
        audio_seed=rng.randint(1, 250),
        proxy_mode=str(proxy_mode or "direct").strip().lower(),
        proxy_url=str(proxy_url or "").strip(),
        browser_data_dir=data_dir,
        created_at=datetime.now().isoformat(timespec="seconds"),
    )


def build_profile_init_script(profile: Optional[DeviceProfile] = None) -> str:
    """生成针对该虚拟终端档案的 Playwright init script（隐藏 webdriver + 注入稳定独立指纹）。"""
    p = profile or DeviceProfile(profile_id="default")
    sw = int(p.screen_width or 1920)
    sh = int(p.screen_height or 1080)
    ah = int(p.avail_height or max(sh - 40, 720))
    hc = int(p.hardware_concurrency or 8)
    dm = int(p.device_memory or 8)
    vendor_js = json.dumps(str(p.webgl_vendor or "Google Inc. (Intel)"))
    renderer_js = json.dumps(str(p.webgl_renderer or "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"))
    c_seed = int(p.canvas_seed or 17) & 0xFF
    a_seed = float((int(p.audio_seed or 31) % 97) + 1) * 1e-7

    return f"""
(() => {{
    try {{
        Object.defineProperty(navigator, 'webdriver', {{
            get: () => undefined,
            configurable: true
        }});
    }} catch (e) {{}}
    try {{
        if (!window.chrome) {{
            window.chrome = {{ runtime: {{}} }};
        }}
    }} catch (e) {{}}
    try {{
        Object.defineProperty(navigator, 'languages', {{
            get: () => ['zh-CN', 'zh', 'en'],
            configurable: true
        }});
    }} catch (e) {{}}
    try {{
        Object.defineProperty(navigator, 'hardwareConcurrency', {{
            get: () => {hc},
            configurable: true
        }});
    }} catch (e) {{}}
    try {{
        Object.defineProperty(navigator, 'deviceMemory', {{
            get: () => {dm},
            configurable: true
        }});
    }} catch (e) {{}}
    try {{
        if (!navigator.plugins || navigator.plugins.length === 0) {{
            const fakePlugins = [
                {{ name: 'PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' }},
                {{ name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' }},
                {{ name: 'Chromium PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' }},
                {{ name: 'Microsoft Edge PDF Viewer', filename: 'internal-pdf-viewer', description: 'Portable Document Format' }}
            ];
            Object.defineProperty(navigator, 'plugins', {{
                get: () => fakePlugins,
                configurable: true
            }});
        }}
    }} catch (e) {{}}
    try {{
        if (window.screen && (window.screen.width === window.innerWidth && window.screen.height === window.innerHeight)) {{
            Object.defineProperty(window.screen, 'width', {{ get: () => {sw}, configurable: true }});
            Object.defineProperty(window.screen, 'height', {{ get: () => {sh}, configurable: true }});
            Object.defineProperty(window.screen, 'availWidth', {{ get: () => {sw}, configurable: true }});
            Object.defineProperty(window.screen, 'availHeight', {{ get: () => {ah}, configurable: true }});
        }}
    }} catch (e) {{}}
    try {{
        const patchWebGL = (proto) => {{
            if (!proto || !proto.getParameter) return;
            const orig = proto.getParameter;
            proto.getParameter = function(param) {{
                if (param === 37445) return {vendor_js};
                if (param === 37446) return {renderer_js};
                return orig.apply(this, arguments);
            }};
        }};
        if (typeof WebGLRenderingContext !== 'undefined') patchWebGL(WebGLRenderingContext.prototype);
        if (typeof WebGL2RenderingContext !== 'undefined') patchWebGL(WebGL2RenderingContext.prototype);
    }} catch (e) {{}}
    try {{
        const origGetImageData = CanvasRenderingContext2D && CanvasRenderingContext2D.prototype && CanvasRenderingContext2D.prototype.getImageData;
        if (origGetImageData) {{
            CanvasRenderingContext2D.prototype.getImageData = function(sx, sy, sw, sh) {{
                const img = origGetImageData.apply(this, arguments);
                try {{
                    if (img && img.data && img.data.length >= 4) {{
                        const idx = ({c_seed} * 4) % (img.data.length - 3);
                        img.data[idx] = img.data[idx] ^ 1;
                    }}
                }} catch (e) {{}}
                return img;
            }};
        }}
    }} catch (e) {{}}
    try {{
        const origChannel = typeof AudioBuffer !== 'undefined' && AudioBuffer.prototype && AudioBuffer.prototype.getChannelData;
        if (origChannel) {{
            AudioBuffer.prototype.getChannelData = function() {{
                const arr = origChannel.apply(this, arguments);
                try {{
                    if (arr && arr.length > 0 && !arr.__cxPatched) {{
                        arr[0] = arr[0] + {a_seed};
                        Object.defineProperty(arr, '__cxPatched', {{ value: true }});
                    }}
                }} catch (e) {{}}
                return arr;
            }};
        }}
    }} catch (e) {{}}
}})();
"""


class ProfileManager:
    """持久化管理多个账号的虚拟终端档案与独立配置目录。"""

    def __init__(self, profiles_dir: Optional[str] = None, *, project_root: Optional[str] = None):
        root = project_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env_dir = str(os.environ.get("CHAOXING_PROFILES_DIR", "") or "").strip()
        self.profiles_dir = os.path.abspath(profiles_dir or env_dir or os.path.join(root, "profiles"))

    def _profile_path(self, profile_id: str) -> str:
        return os.path.join(self.profiles_dir, f"{profile_id}.json")

    def get_or_create(
        self,
        identifier: str,
        *,
        label: str = "",
        preferred_channel: str = "",
        proxy_mode: Optional[str] = None,
        proxy_url: Optional[str] = None,
        persist: bool = True,
    ) -> DeviceProfile:
        pid = account_profile_id(identifier)
        path = self._profile_path(pid)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                prof = DeviceProfile.from_dict(raw)
                changed = False
                if proxy_mode is not None and prof.proxy_mode != proxy_mode:
                    prof.proxy_mode = str(proxy_mode).strip().lower()
                    changed = True
                if proxy_url is not None and prof.proxy_url != proxy_url:
                    prof.proxy_url = str(proxy_url).strip()
                    changed = True
                if not prof.browser_data_dir:
                    prof.browser_data_dir = os.path.abspath(os.path.join(self.profiles_dir, pid, "browser_data"))
                    changed = True
                if changed and persist:
                    self.save(prof)
                return prof
            except Exception as exc:
                logger.warning("读取设备档案 {} 失败，将重新生成: {}", path, exc)

        prof = generate_device_profile(
            identifier,
            label=label,
            preferred_channel=preferred_channel,
            proxy_mode=proxy_mode or "direct",
            proxy_url=proxy_url or "",
            profiles_dir=self.profiles_dir,
        )
        if persist:
            self.save(prof)
        return prof

    def save(self, profile: DeviceProfile) -> str:
        os.makedirs(self.profiles_dir, exist_ok=True)
        path = self._profile_path(profile.profile_id)
        fd, tmp = tempfile.mkstemp(prefix=profile.profile_id + ".", suffix=".tmp", dir=self.profiles_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fp:
                json.dump(profile.to_dict(), fp, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass
            raise
        return path

    def regenerate_fingerprint(self, profile_id: str) -> Optional[DeviceProfile]:
        path = self._profile_path(profile_id)
        if not os.path.isfile(path):
            return None
        old = self.get_or_create(profile_id, persist=False)
        fresh = generate_device_profile(
            profile_id,
            label=old.label,
            preferred_channel=old.browser_channel,
            proxy_mode=old.proxy_mode,
            proxy_url=old.proxy_url,
            profiles_dir=self.profiles_dir,
            randomize=True,
        )
        fresh.profile_id = old.profile_id
        fresh.notes = old.notes
        self.save(fresh)
        return fresh

    def list_profiles(self) -> List[DeviceProfile]:
        if not os.path.isdir(self.profiles_dir):
            return []
        out: List[DeviceProfile] = []
        for fn in sorted(os.listdir(self.profiles_dir)):
            if not fn.endswith(".json") or fn.startswith("_"):
                continue
            p = os.path.join(self.profiles_dir, fn)
            try:
                with open(p, "r", encoding="utf-8") as f:
                    out.append(DeviceProfile.from_dict(json.load(f)))
            except Exception:
                continue
        return out


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return False
            try:
                code = ctypes.c_ulong()
                if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return True
            finally:
                ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class AccountProcessLock:
    """账号级操作系统原子排他互斥锁：跨进程彻底防同一账号并发双开，同时允许不同账号多终端并行。"""

    def __init__(self, profiles_dir: str, profile_id: str):
        self.lock_dir = os.path.abspath(profiles_dir)
        self.profile_id = str(profile_id or "default")
        self.lock_path = os.path.join(self.lock_dir, f".lock_{self.profile_id}.json")
        self._acquired = False
        self._token = f"{os.getpid()}:{id(self)}:{time.time_ns()}"

    def acquire(self) -> Tuple[bool, str]:
        os.makedirs(self.lock_dir, exist_ok=True)
        payload = json.dumps({
            "pid": os.getpid(),
            "token": self._token,
            "profile_id": self.profile_id,
            "host": socket.gethostname(),
            "started_at": datetime.now().isoformat(timespec="seconds"),
        }, ensure_ascii=False).encode("utf-8")

        with _LOCK_GUARD:
            for _ in range(3):
                try:
                    # O_CREAT | O_EXCL 由操作系统内核保证原子创建，杜绝跨进程 TOCTOU 竞态
                    fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    try:
                        os.write(fd, payload)
                    finally:
                        os.close(fd)
                    self._acquired = True
                    return True, ""
                except FileExistsError:
                    # 仅当锁文件中的 PID 确认已死亡时才清理死锁文件并重试一次原子创建
                    old_pid = 0
                    try:
                        with open(self.lock_path, "r", encoding="utf-8") as fp:
                            info = json.load(fp)
                        old_pid = int(info.get("pid") or 0)
                    except Exception:
                        # 另一进程可能刚创建但尚未写完内容，短暂让步再复核
                        time.sleep(0.05)
                        try:
                            with open(self.lock_path, "r", encoding="utf-8") as fp:
                                info = json.load(fp)
                            old_pid = int(info.get("pid") or 0)
                        except Exception:
                            old_pid = 0
                    if old_pid and _is_pid_alive(old_pid):
                        return False, f"账号档案 {self.profile_id} 正在由 PID {old_pid} 运行中，已阻止重复双开"
                    try:
                        os.remove(self.lock_path)
                    except OSError:
                        time.sleep(0.05)
                except Exception as exc:
                    return False, f"创建账号互斥锁失败: {exc}"
            return False, f"账号档案 {self.profile_id} 并发争锁失败，请确认无其他终端正在运行该账号"

    def release(self) -> None:
        if not self._acquired:
            return
        with _LOCK_GUARD:
            try:
                if os.path.isfile(self.lock_path):
                    with open(self.lock_path, "r", encoding="utf-8") as fp:
                        info = json.load(fp)
                    if info.get("token") == self._token or int(info.get("pid") or 0) == os.getpid():
                        os.remove(self.lock_path)
            except Exception:
                pass
            self._acquired = False

    def __enter__(self):
        ok, msg = self.acquire()
        if not ok:
            raise RuntimeError(msg)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()
        return False


def check_exit_ip_guard(
    session: Any,
    profile_id: str,
    profiles_dir: Optional[str] = None,
    *,
    timeout: float = 4.0,
    record: bool = True,
) -> Dict[str, Any]:
    """轻量探测当前出口 IP 与归属地，检测海外代理或同出口 IP 当天多账号聚集并发出预警。"""
    result: Dict[str, Any] = {
        "ip": "",
        "country": "",
        "region": "",
        "isp": "",
        "warnings": [],
    }
    # 若当前为国内直连会话且检测到本机启用 TUN Fake-IP (198.18.x.x)，超星流量已由物理网卡 + DoH 直连；
    # 第三方 ipinfo/ip-api 探针仍会走 TUN 代理出口，跳过探测避免误报海外预警及污染 _ip_history.json。
    if (not getattr(session, "trust_env", False)) and (not getattr(session, "proxies", None)):
        try:
            from api.direct_net import ensure_direct_bypass_ready
            lan_ip, cnt = ensure_direct_bypass_ready()
            if lan_ip and cnt > 0:
                result["ip"] = lan_ip
                result["country"] = "CN"
                result["region"] = "物理网卡国内直连"
                result["isp"] = "DirectBypass"
                return result
        except Exception:
            pass

    probes = (
        ("https://ipinfo.io/json", "ipinfo"),
        ("http://ip-api.com/json/?lang=zh-CN", "ipapi"),
    )
    for url, kind in probes:
        try:
            r = session.get(url, timeout=timeout)
            if getattr(r, "status_code", 0) != 200:
                continue
            d = r.json()
            if kind == "ipinfo" and d.get("ip"):
                result["ip"] = str(d.get("ip") or "")
                result["country"] = str(d.get("country") or "")
                result["region"] = str(d.get("region") or d.get("city") or "")
                result["isp"] = str(d.get("org") or "")
                break
            if kind == "ipapi" and d.get("query"):
                result["ip"] = str(d.get("query") or "")
                result["country"] = str(d.get("countryCode") or d.get("country") or "")
                result["region"] = str(d.get("regionName") or d.get("city") or "")
                result["isp"] = str(d.get("isp") or "")
                break
        except Exception:
            continue

    ip = result["ip"]
    if not ip:
        return result

    country_up = result["country"].upper()
    if country_up and country_up not in ("CN", "CHINA", "中国"):
        result["warnings"].append(
            f"当前出口 IP ({ip}, {result['country']}/{result['region']}) 位于非中国大陆，刷国内高校超星课程极易触发异地/机房代理清零，建议改用国内直连 (proxy_mode=direct) 或国内独立出口"
        )

    if profiles_dir:
        from api.bank_store import _atomic_write_json, _interprocess_lock
        hist_path = os.path.join(os.path.abspath(profiles_dir), "_ip_history.json")
        today_dt = date.today()
        today = today_dt.isoformat()
        cutoff = (today_dt - timedelta(days=7)).isoformat()
        try:
            os.makedirs(os.path.dirname(hist_path), exist_ok=True)
            with _interprocess_lock(hist_path):
                hist: Dict[str, Any] = {}
                if os.path.isfile(hist_path):
                    with open(hist_path, "r", encoding="utf-8") as fp:
                        hist = json.load(fp)
                if not isinstance(hist, dict):
                    hist = {}
                hist = {k: v for k, v in hist.items() if isinstance(k, str) and k >= cutoff}
                day_map = hist.get(today)
                if not isinstance(day_map, dict):
                    day_map = {}
                hist[today] = day_map
                prev_accounts = list(day_map.get(ip) or [])
                others = [a for a in prev_accounts if a != profile_id]
                if others:
                    result["warnings"].append(
                        f"同出口 IP ({ip}) 今日已运行过 {len(others)} 个其他账号档案 ({', '.join(others[:3])})，同校多号挤同一出口易触发批量代刷风控，建议为不同账号绑定不同代理/热点出口"
                    )
                if record and profile_id and profile_id != "default" and profile_id not in prev_accounts:
                    prev_accounts.append(profile_id)
                    day_map[ip] = prev_accounts
                    _atomic_write_json(hist_path, hist)
        except Exception:
            pass

    return result
