"""仅在本次进程内管理登录状态。只有显式选择旧版文件登录才读取文件。"""
import threading
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from api.config import GlobalConst
from api.logger import logger
from api.scheduler import wait_or_cancel


def _build_retry_adapter() -> HTTPAdapter:
    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=0.5,
        status_forcelist=(429, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST", "HEAD", "OPTIONS"]),
        raise_on_status=False,
    )
    return HTTPAdapter(max_retries=retry)


def use_cookies() -> dict:
    """兼容用户主动提供的文件，不创建、不更新、不删除。"""
    try:
        content = Path(GlobalConst.COOKIES_PATH).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return {}
    result = {}
    for item in content.strip().split(";"):
        name, sep, value = item.strip().partition("=")
        if sep and name.strip():
            result[name.strip()] = value.strip()
    return result


class _Session(requests.Session):
    def request(self, method, url, **kwargs):
        wait_or_cancel()
        kwargs.setdefault("timeout", 15)
        use_direct_bypass = (not self.trust_env) and (not self.proxies) and ("chaoxing.com" in str(url).lower())
        bypass_ready = False
        set_bypass_fn = None
        if use_direct_bypass:
            try:
                from api.direct_net import ensure_direct_bypass_ready, set_thread_bypass
                lan_ip, _ = ensure_direct_bypass_ready()
                if lan_ip:
                    bypass_ready = True
                    set_bypass_fn = set_thread_bypass
            except Exception:
                bypass_ready = False
        if bypass_ready and set_bypass_fn is not None:
            set_bypass_fn(True)
            try:
                return super().request(method, url, **kwargs)
            finally:
                set_bypass_fn(False)
        return super().request(method, url, **kwargs)


class SessionManager:
    """每个线程复用自己的连接池。切换登录状态时替换整份 Cookie，避免账号混用。"""

    _login_lock = threading.RLock()
    _local = threading.local()
    _cookies = requests.cookies.RequestsCookieJar()
    _generation = 0
    _config_generation = 0
    # 默认禁用环境变量代理（如 HTTP_PROXY=127.0.0.1:7890），防止超星流量误走代理或与浏览器出口 IP 分裂。
    _use_env_proxy = False
    _proxy_url = ""
    _profile_headers: Optional[Dict[str, str]] = None
    _active_profile: Any = None

    @classmethod
    def set_use_env_proxy(cls, enabled: bool) -> None:
        with cls._login_lock:
            cls._use_env_proxy = bool(enabled)
            if cls._use_env_proxy:
                cls._proxy_url = ""
            cls._config_generation += 1
            if hasattr(cls._local, "session"):
                cls._apply_session_config(cls._local.session)

    @classmethod
    def set_proxy(cls, proxy_url: str = "", *, use_env_proxy: bool = False) -> None:
        """统一配置主协议、验证码与浏览器的出口策略（direct / env / custom proxy）。"""
        with cls._login_lock:
            url = str(proxy_url or "").strip()
            if url:
                cls._proxy_url = url
                cls._use_env_proxy = False
            else:
                cls._proxy_url = ""
                cls._use_env_proxy = bool(use_env_proxy)
            cls._config_generation += 1
            if hasattr(cls._local, "session"):
                cls._apply_session_config(cls._local.session)

    @classmethod
    def get_proxy_config(cls) -> Tuple[bool, str]:
        with cls._login_lock:
            return bool(cls._use_env_proxy), str(cls._proxy_url or "")

    @classmethod
    def set_profile_headers(cls, headers: Optional[Dict[str, str]]) -> None:
        with cls._login_lock:
            cls._profile_headers = dict(headers) if headers else None
            cls._config_generation += 1
            if hasattr(cls._local, "session"):
                cls._apply_session_config(cls._local.session)

    @classmethod
    def set_active_profile(cls, profile: Any) -> None:
        with cls._login_lock:
            cls._active_profile = profile
            if profile is not None and hasattr(profile, "http_headers"):
                cls._profile_headers = dict(profile.http_headers())
                use_env, proxy_url = profile.proxy_settings()
                cls._use_env_proxy = bool(use_env)
                cls._proxy_url = str(proxy_url or "")
            elif profile is None:
                cls._profile_headers = None
            cls._config_generation += 1
            if hasattr(cls._local, "session"):
                cls._apply_session_config(cls._local.session)

    @classmethod
    def get_active_profile(cls) -> Any:
        with cls._login_lock:
            return cls._active_profile

    @classmethod
    def new_ephemeral_session(cls) -> requests.Session:
        """创建继承当前账号代理、直连加速与设备档案请求头的临时会话（供登录与 Cookie 校验使用，防双 IP/UA 分裂）。"""
        session = _Session()
        session.mount("https://", _build_retry_adapter())
        session.mount("http://", _build_retry_adapter())
        with cls._login_lock:
            cls._apply_session_config(session)
        return session

    @classmethod
    def get_active_headers(cls) -> Dict[str, str]:
        with cls._login_lock:
            return dict(cls._profile_headers or GlobalConst.HEADERS)

    @classmethod
    def _apply_session_config(cls, session: requests.Session) -> None:
        new_trust = bool(cls._use_env_proxy)
        new_proxies = {"http": cls._proxy_url, "https": cls._proxy_url} if cls._proxy_url else {}
        if session.trust_env != new_trust or dict(session.proxies or {}) != new_proxies:
            # 出口策略切换时关闭旧 keep-alive 连接池，防止继续复用旧出口 TCP 连接
            try:
                session.close()
                session.mount("https://", _build_retry_adapter())
                session.mount("http://", _build_retry_adapter())
            except Exception:
                pass
        session.trust_env = new_trust
        session.proxies = new_proxies
        session.headers.clear()
        session.headers.update(cls._profile_headers or GlobalConst.HEADERS)

    @classmethod
    def get_session(cls) -> requests.Session:
        local = cls._local
        if not hasattr(local, "session"):
            session = _Session()
            session.mount("https://", _build_retry_adapter())
            session.mount("http://", _build_retry_adapter())
            with cls._login_lock:
                cls._apply_session_config(session)
                local.config_generation = cls._config_generation
            local.session = session
        with cls._login_lock:
            if getattr(local, "config_generation", None) != cls._config_generation:
                cls._apply_session_config(local.session)
                local.config_generation = cls._config_generation
            if getattr(local, "generation", None) != cls._generation:
                local.session.cookies.clear()
                local.session.cookies.update(cls._cookies)
                local.generation = cls._generation
        return local.session

    @classmethod
    def replace(cls, cookies):
        with cls._login_lock:
            cls._cookies.clear()
            cls._cookies.update(cookies)
            cls._generation += 1
            if hasattr(cls._local, "session"):
                cls.get_session()

    @classmethod
    def clear(cls):
        with cls._login_lock:
            cls.replace({})
            cls._active_profile = None
            cls._profile_headers = None
            cls._proxy_url = ""
            cls._use_env_proxy = False
            cls._config_generation += 1
            if hasattr(cls._local, "session"):
                cls._local.session.close()
                del cls._local.session, cls._local.generation
                if hasattr(cls._local, "config_generation"):
                    del cls._local.config_generation

    @classmethod
    def relogin_if_needed(cls, chaoxing_instance) -> bool:
        with cls._login_lock:
            if chaoxing_instance._validate_cookie_session():
                return True
            account = chaoxing_instance.account
            if not account or not account.username or not account.password:
                return False
            logger.info("当前登录已失效，正在重新登录。")
            return bool(chaoxing_instance.login(login_with_cookies=False).get("status"))
