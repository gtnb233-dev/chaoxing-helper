# -*- coding: utf-8 -*-
"""Playwright 浏览器去特征与原生指纹对齐工具。

1. 移除硬编码旧版 Chrome/118 UA，沿用浏览器原生 UA（无头模式下仅替换 HeadlessChrome -> Chrome），
   确保 User-Agent 与 sec-ch-ua / navigator.userAgentData 版本完全一致；
2. 添加 --disable-blink-features=AutomationControlled 并通过 init script 隐藏 navigator.webdriver；
3. 无头模式下修正 screen.width / screen.height 为标准桌面 1920x1080（availHeight=1040）；
4. 支持授予摄像头权限，适配超星人脸采集与虚拟摄像头。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit


STEALTH_LAUNCH_ARGS = [
    "--no-sandbox",
    "--disable-blink-features=AutomationControlled",
    "--disable-infobars",
    "--disable-background-timer-throttling",
    "--disable-backgrounding-occluded-windows",
    "--disable-renderer-backgrounding",
]

STEALTH_INIT_SCRIPT = """
(() => {
    try {
        Object.defineProperty(navigator, 'webdriver', {
            get: () => undefined,
            configurable: true
        });
    } catch (e) {}
    try {
        if (!window.chrome) {
            window.chrome = { runtime: {} };
        }
    } catch (e) {}
    try {
        if (window.screen && window.screen.width === window.innerWidth && window.screen.height === window.innerHeight) {
            Object.defineProperty(window.screen, 'width', { get: () => 1920, configurable: true });
            Object.defineProperty(window.screen, 'height', { get: () => 1080, configurable: true });
            Object.defineProperty(window.screen, 'availWidth', { get: () => 1920, configurable: true });
            Object.defineProperty(window.screen, 'availHeight', { get: () => 1040, configurable: true });
        }
    } catch (e) {}
})();
"""


def build_launch_args(
    extra_args: Optional[List[str]] = None,
    *,
    direct_no_proxy: bool = False,
) -> List[str]:
    args = list(STEALTH_LAUNCH_ARGS)
    if direct_no_proxy and "--no-proxy-server" not in args:
        args.append("--no-proxy-server")
    for item in extra_args or []:
        if item not in args:
            args.append(item)
    return args


def parse_playwright_proxy(proxy_url: str) -> Optional[Dict[str, str]]:
    """将 http://user:pass@host:port 或 socks5://... 规范拆解为 Playwright proxy 字典。"""
    raw = str(proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = "http://" + raw
    parts = urlsplit(raw)
    if not parts.hostname:
        return {"server": raw}
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    server = f"{parts.scheme}://{host}"
    if parts.port:
        server += f":{parts.port}"
    out: Dict[str, str] = {"server": server}
    if parts.username is not None:
        out["username"] = unquote(parts.username)
    if parts.password is not None:
        out["password"] = unquote(parts.password)
    return out


def _resolve_proxy_for_browser(
    profile: Any = None,
    proxy_url: Optional[str] = None,
    use_env_proxy: Optional[bool] = None,
) -> Tuple[Optional[Dict[str, str]], bool]:
    """返回 (playwright_proxy_dict_or_none, direct_no_proxy_flag)，保证浏览器与主会话出口 100% 一致。"""
    if proxy_url is not None and str(proxy_url).strip():
        return parse_playwright_proxy(str(proxy_url).strip()), False
    if profile is not None and hasattr(profile, "proxy_settings"):
        env_flag, purl = profile.proxy_settings()
        if purl:
            return parse_playwright_proxy(purl), False
        return None, (not env_flag)
    if use_env_proxy is not None:
        return None, (not bool(use_env_proxy))
    try:
        from api.cookies import SessionManager
        env_flag, purl = SessionManager.get_proxy_config()
        if purl:
            return parse_playwright_proxy(purl), False
        return None, (not env_flag)
    except Exception:
        return None, False


def launch_browser_with_fallback(
    playwright: Any,
    *,
    preferred_channel: str = "msedge",
    headless: bool = True,
    extra_args: Optional[List[str]] = None,
    profile: Any = None,
    proxy_url: Optional[str] = None,
    use_env_proxy: Optional[bool] = None,
) -> Any:
    """按 优先通道 -> chrome -> msedge -> Playwright Chromium 依次启动去特征浏览器。"""
    if profile is None:
        try:
            from api.cookies import SessionManager
            profile = SessionManager.get_active_profile()
        except Exception:
            profile = None
    channel = str(preferred_channel or (getattr(profile, "browser_channel", "") if profile else "") or "").strip()
    tries: List[Optional[str]] = []
    if channel and channel.lower() != "auto":
        tries.append(channel)
    for fallback in ("chrome", "msedge"):
        if fallback not in tries:
            tries.append(fallback)
    tries.append(None)

    proxy_dict, direct_no_proxy = _resolve_proxy_for_browser(
        profile=profile, proxy_url=proxy_url, use_env_proxy=use_env_proxy
    )
    merged_extra = list(extra_args or [])
    if direct_no_proxy:
        try:
            from api.direct_net import get_chromium_host_resolver_arg
            resolver_arg = get_chromium_host_resolver_arg()
            if resolver_arg and not any(str(a).startswith("--host-resolver-rules=") for a in merged_extra):
                merged_extra.append(resolver_arg)
        except Exception:
            pass
    args = build_launch_args(merged_extra, direct_no_proxy=direct_no_proxy)
    errors: List[str] = []
    for ch in tries:
        kwargs: Dict[str, Any] = {
            "headless": headless,
            "args": args,
            "ignore_default_args": ["--enable-automation"],
        }
        if proxy_dict:
            kwargs["proxy"] = proxy_dict
        if ch:
            kwargs["channel"] = ch
        try:
            return playwright.chromium.launch(**kwargs)
        except TypeError:
            kwargs.pop("ignore_default_args", None)
            try:
                return playwright.chromium.launch(**kwargs)
            except Exception as e:
                errors.append(f"{ch or 'chromium'}: {e}")
        except Exception as e:
            errors.append(f"{ch or 'chromium'}: {e}")
    raise RuntimeError(
        "浏览器启动失败: " + " | ".join(errors) +
        "；请先执行 python -m playwright install chromium（有 Edge/Chrome 时会自动使用系统浏览器）"
    )


def resolve_native_user_agent(browser: Any) -> Optional[str]:
    """读取浏览器原生 UA 并清洗 HeadlessChrome 字样，确保与 sec-ch-ua 完全匹配。"""
    probe_ctx = None
    try:
        probe_ctx = browser.new_context()
        probe_page = probe_ctx.new_page()
        raw_ua = probe_page.evaluate("() => navigator.userAgent")
        if isinstance(raw_ua, str) and raw_ua.strip():
            return raw_ua.replace("HeadlessChrome/", "Chrome/").replace("HeadlessEdg/", "Edg/")
    except Exception:
        return None
    finally:
        if probe_ctx is not None:
            try:
                probe_ctx.close()
            except Exception:
                pass
    return None


def create_stealth_context(
    browser: Any,
    cookies: Optional[List[Dict[str, str]]] = None,
    *,
    headless: bool = True,
    grant_camera: bool = False,
    viewport: Optional[Dict[str, int]] = None,
    timeout_ms: int = 15000,
    profile: Any = None,
    proxy_url: Optional[str] = None,
) -> Any:
    """创建与本机浏览器版本或账号设备档案一致、且抹除自动化标记的 Playwright Context。"""
    if profile is None:
        try:
            from api.cookies import SessionManager
            profile = SessionManager.get_active_profile()
        except Exception:
            profile = None

    effective_viewport = viewport or (profile.viewport() if profile is not None and hasattr(profile, "viewport") else {"width": 1366, "height": 820})
    ctx_kwargs: Dict[str, Any] = {
        "locale": "zh-CN",
        "timezone_id": "Asia/Shanghai",
        "viewport": effective_viewport,
    }
    if headless:
        native_ua = resolve_native_user_agent(browser)
        if native_ua:
            ctx_kwargs["user_agent"] = native_ua
    if grant_camera:
        ctx_kwargs["permissions"] = ["camera"]
    if proxy_url and str(proxy_url).strip():
        parsed_proxy = parse_playwright_proxy(str(proxy_url).strip())
        if parsed_proxy:
            ctx_kwargs["proxy"] = parsed_proxy

    try:
        context = browser.new_context(**ctx_kwargs)
    except TypeError:
        ctx_kwargs.pop("timezone_id", None)
        try:
            context = browser.new_context(**ctx_kwargs)
        except TypeError:
            context = browser.new_context(viewport=effective_viewport)

    try:
        context.set_default_timeout(timeout_ms)
    except Exception:
        pass
    try:
        if profile is not None:
            from api.device_profile import build_profile_init_script
            init_js = build_profile_init_script(profile)
        else:
            init_js = STEALTH_INIT_SCRIPT
        context.add_init_script(init_js)
    except Exception:
        pass
    if cookies:
        context.add_cookies(cookies)
    return context
