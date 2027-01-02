"""
Captcha API for Chaoxing

本模块用于通过CX验证码，提供包括验证码获取、识别、验证等接口。
使用了开源的验证码识别库[DdddOcr](https://github.com/sml2h3/ddddocr)

Author: skreon
Email: 1340554713@qq.com
Date: 2025-06-05
Version: 1.0.0
"""

__author__ = "skreon 1340554713@qq.com"
__version__ = "1.0.0"

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from random import randint
from typing import Any, Dict, Optional

from loguru import logger
from requests import session

try:
    from PIL import Image as _PILImage
    if not hasattr(_PILImage, "ANTIALIAS") and hasattr(_PILImage, "Resampling"):
        _PILImage.ANTIALIAS = _PILImage.Resampling.LANCZOS  # type: ignore[attr-defined]
except Exception:
    pass

try:
    from ddddocr import DdddOcr

    HAS_DDDDOCR = True
except ImportError:
    DdddOcr = None
    HAS_DDDDOCR = False


class CaptchaApiClient:
    """可选对接本机 AntiCAP-WebApi 或 AutoOrderApp captcha_lab 识别网关（默认端口 6688）。

    零强制新增依赖（仅用标准库 urllib）；若服务端需要 OAuth2 /api/login 自动获取 Bearer JWT，
    若为免认证本地网关（如 AutoOrderApp/captcha_lab/captcha_solver_api.py）直接透传调用。
    """

    def __init__(
        self,
        base_url: str,
        username: str = "admin",
        password: str = "admin",
        timeout: float = 10.0,
    ) -> None:
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.username = username
        self.password = password
        self.timeout = float(timeout)
        self._jwt = ""
        self._jwt_exp = 0.0
        self._no_auth = False
        host = (urllib.parse.urlsplit(self.base_url).hostname or "").lower()
        self._opener = (
            urllib.request.build_opener(urllib.request.ProxyHandler({}))
            if host in ("127.0.0.1", "localhost", "::1")
            else urllib.request.build_opener()
        )

    def _try_login(self) -> str:
        if self._no_auth or not self.username:
            return ""
        now = time.time()
        if self._jwt and now < self._jwt_exp:
            return self._jwt
        try:
            form = urllib.parse.urlencode({"username": self.username, "password": self.password}).encode("utf-8")
            req = urllib.request.Request(
                f"{self.base_url}/api/login",
                data=form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self._opener.open(req, timeout=min(4.0, self.timeout)) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                token = str(data.get("access_token") or "")
                if token:
                    self._jwt = token
                    self._jwt_exp = now + 3000.0
                return token
        except urllib.error.HTTPError as he:
            if he.code in (404, 405):
                self._no_auth = True
            return ""
        except Exception:
            return ""

    def _post_json(self, route: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not self.base_url:
            return None
        raw = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
        token = self._try_login()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(f"{self.base_url}{route}", data=raw, headers=headers, method="POST")
        try:
            with self._opener.open(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.debug("外部验证码网关 {} 请求失败: {}", route, exc)
            return None

    def health(self) -> Optional[Dict[str, Any]]:
        if not self.base_url:
            return None
        try:
            req = urllib.request.Request(f"{self.base_url}/api/health", method="GET")
            with self._opener.open(req, timeout=4.0) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception:
            return None

    def solve_ocr(self, img_bytes: bytes) -> Optional[str]:
        b64 = base64.b64encode(img_bytes).decode("ascii")
        body = self._post_json("/api/ocr", {"img_base64": b64})
        if not isinstance(body, dict):
            return None
        val = body.get("result")
        if val is None:
            return None
        s = str(val).strip()
        return s or None

    def solve_slider(self, target_bytes: bytes, bg_bytes: bytes) -> Optional[int]:
        payload = {
            "target_base64": base64.b64encode(target_bytes).decode("ascii"),
            "background_base64": base64.b64encode(bg_bytes).decode("ascii"),
        }
        body = self._post_json("/api/slider/match", payload)
        if not isinstance(body, dict):
            return None
        if isinstance(body.get("x"), (int, float)) and int(body["x"]) >= 0:
            return int(body["x"])
        res = body.get("result")
        if isinstance(res, dict) and isinstance(res.get("target"), (list, tuple)) and res["target"]:
            return int(res["target"][0])
        if isinstance(res, (int, float)) and int(res) >= 0:
            return int(res)
        return None


def ocr_init() -> Optional[DdddOcr]:
    """
    初始化OCR对象

    Returns: DdddOcr对象
    """
    if not HAS_DDDDOCR:
        logger.warning("未检测到 ddddocr 依赖，自动验证码识别将不可用。如遇403限制请在浏览器端手动完成验证。")
        return None
    try:
        return DdddOcr(show_ad=False)
    except Exception as e:
        logger.warning(f"ddddocr 初始化失败: {e}，自动验证码识别将不可用")
        return None


_MISSING = object()


class CxCaptcha:
    """
    CxCaptcha 类用于处理学习任务中出现的验证码

    该类提供了获取、识别和提交验证码的方法，使用 requests 库进行 HTTP 请求，
    并利用 DdddOcr 进行验证码识别。

    Attributes:
        host (str): 超星平台的主机地址。
        api (dict): 包含获取和提交验证码的 API 路径。
        user_agent (str): 用户代理字符串。
        cookies (str): 会话 cookies。
        s (requests.Session): 用于管理会话的请求对象。
    """

    host = 'https://mooc1.chaoxing.com'
    api = {
        'get': '/processVerifyPng.ac',
        'submit': '/html/processVerify.ac'
    }

    def __init__(
        self,
        user_agent: str,
        cookies: str,
        ocr: Optional[DdddOcr] = _MISSING,
        *,
        use_env_proxy: Optional[bool] = None,
        proxy_url: Optional[str] = None,
        captcha_api_url: str = "",
    ):
        """
        初始化 CxCaptcha 实例。
        """

        self.user_agent = user_agent
        self.cookies = cookies
        # 复用 _Session 以继承 FlClash TUN 物理网卡 + AliDNS DoH 直连通道，防止验证码与主会话出口分裂
        try:
            from api.cookies import SessionManager
            self.s = SessionManager.new_ephemeral_session()
            if use_env_proxy is None and proxy_url is None:
                use_env_proxy, proxy_url = SessionManager.get_proxy_config()
        except Exception:
            self.s = session()
            if use_env_proxy is None and proxy_url is None:
                use_env_proxy, proxy_url = False, ""
        self.s.trust_env = bool(use_env_proxy)
        self.s.proxies = {"http": str(proxy_url), "https": str(proxy_url)} if proxy_url else {}
        self.s.headers.clear()
        self.s.headers.update({
            'User-Agent': self.user_agent,
            'Cookie': self.cookies,
            'Accept': 'image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8'
        })
        self.s.verify = False

        self.ocr = ocr_init() if ocr is _MISSING else ocr
        api_url = str(captcha_api_url or os.environ.get("CHAOXING_CAPTCHA_API", "") or "").strip()
        self.api_client = CaptchaApiClient(api_url) if api_url else None

    def getCaptcha(self) -> Optional[bytes]:
        """
        获取验证码图片。

        Returns:
            Optional[bytes]: 返回验证码图片的二进制数据，如果获取失败则返回 None。
        """
        api = self.host + self.api['get']
        random_t = randint(0, 2147483647)

        res = self.s.get(api, params={'t': random_t}, timeout=15)
        content_type = str(res.headers.get('Content-Type') or '').lower()
        if res.status_code == 200 and 'image/' in content_type and res.content:
            return res.content
        else:
            # 提供的Cookies或UA存在问题，导致未能正常获取验证码内容
            return None

    def submitCaptcha(self, cap_token: str) -> bool:
        """
        提交验证码以完成验证。

        Returns:
            bool: 重定向且未跳回验证页时返回 True；否则返回 False。
        """
        api = self.host + self.api['submit']
        params = {
            'ucode': cap_token,
            'app': 0
        }
        res = self.s.get(api, params=params, allow_redirects=False, timeout=15)
        if res.status_code not in (301, 302, 303, 307, 308):
            return False
        loc = str(res.headers.get('Location') or '').lower()
        if 'processverify' in loc:
            return False
        return True

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def recognition(self, img: bytes) -> str:
        """
        使用外部 AntiCAP 网关（可选）或 DdddOcr 对验证码图片进行识别。
        """
        if self.api_client is not None:
            api_res = self.api_client.solve_ocr(img)
            if api_res:
                return api_res
        if not self.ocr:
            logger.error("ddddocr 实例未成功初始化，无法执行验证码识别")
            raise RuntimeError("ddddocr is not available")
        res = self.ocr.classification(img)
        return res

    def try_pass(self) -> bool:
        """
        尝试通过验证码验证流程。

        该方法会自动获取验证码、识别并提交。

        Returns:
            bool: 如果验证码成功通过验证，则返回 True；否则返回 False。
        """
        try:
            cap_img = self.getCaptcha()
            if not cap_img:
                return False
            cap_token = self.recognition(cap_img)
            return self.submitCaptcha(cap_token)
        except Exception as e:
            logger.error(f"验证码自动验证时发生异常: {e}")
            return False
