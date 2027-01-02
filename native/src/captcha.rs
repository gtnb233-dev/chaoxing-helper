use std::env;
use std::sync::Arc;
use std::time::{Duration, Instant};

use base64::{engine::general_purpose::STANDARD as BASE64, Engine as _};
use rand::Rng;
use reqwest::header::{ACCEPT, CONTENT_TYPE, LOCATION, USER_AGENT};
use serde_json::{json, Value};

use crate::cookies::{MemoryCookieJar, SessionManager};
use crate::error::CxResult;
use crate::logger::logger;

/// Optional client for local AntiCAP-WebApi or captcha_lab OCR/slider HTTP gateway.
/// Mirrors `api/captcha.py::CaptchaApiClient`.
pub struct CaptchaApiClient {
    pub base_url: String,
    pub username: String,
    pub password: String,
    pub timeout: Duration,
    jwt: Option<(String, Instant)>,
    no_auth: bool,
    client: reqwest::blocking::Client,
}

impl CaptchaApiClient {
    pub fn new(base_url: &str, username: &str, password: &str, timeout: Duration) -> CxResult<Self> {
        let base = base_url.trim().trim_end_matches('/').to_string();
        let is_loopback = reqwest::Url::parse(&base)
            .ok()
            .and_then(|u| u.host_str().map(|h| h.to_ascii_lowercase()))
            .map(|h| matches!(h.as_str(), "127.0.0.1" | "localhost" | "::1"))
            .unwrap_or(false);

        let mut builder = reqwest::blocking::Client::builder().timeout(timeout);
        if is_loopback {
            builder = builder.no_proxy();
        }
        let client = builder.build().map_err(|e| {
            crate::error::CxError::ConfigError(format!("初始化验证码网关客户端失败: {e}"))
        })?;
        Ok(Self {
            base_url: base,
            username: username.to_string(),
            password: password.to_string(),
            timeout,
            jwt: None,
            no_auth: false,
            client,
        })
    }

    fn try_login(&mut self) -> String {
        if self.no_auth || self.username.is_empty() || self.base_url.is_empty() {
            return String::new();
        }
        if let Some((ref tok, exp)) = self.jwt {
            if Instant::now() < exp {
                return tok.clone();
            }
        }
        let url = format!("{}/api/login", self.base_url);
        let form = [
            ("username", self.username.as_str()),
            ("password", self.password.as_str()),
        ];
        match self
            .client
            .post(&url)
            .timeout(self.timeout.min(Duration::from_secs(4)))
            .form(&form)
            .send()
        {
            Ok(resp) => {
                let code = resp.status().as_u16();
                if code == 404 || code == 405 {
                    self.no_auth = true;
                    return String::new();
                }
                if code == 200 {
                    if let Ok(v) = resp.json::<Value>() {
                        if let Some(tok) = v.get("access_token").and_then(Value::as_str) {
                            if !tok.is_empty() {
                                self.jwt = Some((
                                    tok.to_string(),
                                    Instant::now() + Duration::from_secs(3000),
                                ));
                                return tok.to_string();
                            }
                        }
                    }
                }
                String::new()
            }
            Err(_) => String::new(),
        }
    }

    fn post_json(&mut self, route: &str, body: &Value) -> Option<Value> {
        if self.base_url.is_empty() {
            return None;
        }
        let tok = self.try_login();
        let url = format!("{}{}", self.base_url, route);
        let mut req = self
            .client
            .post(&url)
            .header(CONTENT_TYPE, "application/json; charset=utf-8")
            .json(body);
        if !tok.is_empty() {
            req = req.bearer_auth(tok);
        }
        match req.send() {
            Ok(resp) if resp.status().is_success() => resp.json::<Value>().ok(),
            Ok(resp) => {
                logger().debug(&format!(
                    "外部验证码网关 {} 返回 HTTP {}",
                    route,
                    resp.status().as_u16()
                ));
                None
            }
            Err(e) => {
                logger().debug(&format!("外部验证码网关 {} 请求失败: {}", route, e));
                None
            }
        }
    }

    pub fn health(&self) -> Option<Value> {
        if self.base_url.is_empty() {
            return None;
        }
        let url = format!("{}/api/health", self.base_url);
        self.client
            .get(&url)
            .timeout(Duration::from_secs(4))
            .send()
            .ok()?
            .json::<Value>()
            .ok()
    }

    pub fn solve_ocr(&mut self, img_bytes: &[u8]) -> Option<String> {
        let b64 = BASE64.encode(img_bytes);
        let body = self.post_json("/api/ocr", &json!({"img_base64": b64}))?;
        let val = body.get("result")?;
        let s = match val {
            Value::Null => return None,
            Value::String(s) => s.trim().to_string(),
            other => other.to_string().trim().to_string(),
        };
        if s.is_empty() {
            None
        } else {
            Some(s)
        }
    }

    pub fn solve_slider(&mut self, target_bytes: &[u8], bg_bytes: &[u8]) -> Option<i64> {
        let body = self.post_json(
            "/api/slider/match",
            &json!({
                "target_base64": BASE64.encode(target_bytes),
                "background_base64": BASE64.encode(bg_bytes),
            }),
        )?;
        if let Some(x) = body.get("x").and_then(Value::as_f64) {
            if x >= 0.0 {
                return Some(x as i64);
            }
        }
        if let Some(res) = body.get("result") {
            if let Some(arr) = res.get("target").and_then(Value::as_array) {
                if let Some(first) = arr.first().and_then(Value::as_f64) {
                    return Some(first as i64);
                }
            }
            if let Some(x) = res.as_f64() {
                if x >= 0.0 {
                    return Some(x as i64);
                }
            }
        }
        None
    }
}

/// Chaoxing protocol captcha solver mirroring `api/captcha.py::CxCaptcha`.
///
/// Local ONNX OCR stays an optional external plugin (`CHAOXING_CAPTCHA_API` / `captcha_api_url`)
/// so the core binary remains lightweight with zero heavy runtime model bundled.
pub struct CxCaptcha {
    pub host: String,
    pub user_agent: String,
    pub cookies_header: String,
    client: reqwest::blocking::Client,
    pub jar: Arc<MemoryCookieJar>,
    pub api_client: Option<CaptchaApiClient>,
}

impl CxCaptcha {
    pub fn new(
        session_mgr: &SessionManager,
        host: &str,
        user_agent: &str,
        cookies_header: &str,
        captcha_api_url: &str,
    ) -> CxResult<Self> {
        let base_host = if host.trim().is_empty() {
            "https://mooc1.chaoxing.com".to_string()
        } else {
            host.trim().trim_end_matches('/').to_string()
        };
        let (client, jar) =
            session_mgr.new_ephemeral_client_for_url(&base_host, false, true)?;
        // Inherit domain-isolated cookies from session_mgr so reqwest's cookie_store
        // sends exact host-matched cookies AND preserves Set-Cookie from /processVerifyPng.ac.
        jar.replace_from_jar(&session_mgr.cookie_jar());
        if !cookies_header.trim().is_empty() && jar.is_empty() {
            let host_domain = reqwest::Url::parse(&base_host)
                .ok()
                .and_then(|u| u.host_str().map(ToOwned::to_owned))
                .unwrap_or_default();
            for pair in cookies_header.split(';') {
                if let Some((k, v)) = pair.trim().split_once('=') {
                    let k = k.trim();
                    if !k.is_empty() {
                        jar.set(&host_domain, k, v.trim());
                    }
                }
            }
        }
        let api_url = if !captcha_api_url.trim().is_empty() {
            captcha_api_url.trim().to_string()
        } else {
            env::var("CHAOXING_CAPTCHA_API").unwrap_or_default().trim().to_string()
        };
        let api_client = if !api_url.is_empty() {
            CaptchaApiClient::new(&api_url, "admin", "admin", Duration::from_secs(10)).ok()
        } else {
            None
        };
        Ok(Self {
            host: base_host,
            user_agent: user_agent.to_string(),
            cookies_header: cookies_header.to_string(),
            client,
            jar,
            api_client,
        })
    }

    pub fn get_captcha(&self) -> Option<Vec<u8>> {
        let url = format!("{}/processVerifyPng.ac", self.host);
        let rand_t: i32 = rand::thread_rng().gen_range(0..=i32::MAX);
        let resp = self
            .client
            .get(&url)
            .query(&[("t", rand_t.to_string())])
            .header(USER_AGENT, &self.user_agent)
            .header(
                ACCEPT,
                "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            )
            .timeout(Duration::from_secs(15))
            .send()
            .ok()?;
        let ct = resp
            .headers()
            .get(CONTENT_TYPE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_ascii_lowercase();
        if resp.status().as_u16() == 200 && ct.contains("image/") {
            let bytes = resp.bytes().ok()?;
            if !bytes.is_empty() {
                return Some(bytes.to_vec());
            }
        }
        None
    }

    pub fn submit_captcha(&self, cap_token: &str) -> bool {
        let url = format!("{}/html/processVerify.ac", self.host);
        let Ok(resp) = self
            .client
            .get(&url)
            .query(&[("ucode", cap_token), ("app", "0")])
            .header(USER_AGENT, &self.user_agent)
            .timeout(Duration::from_secs(15))
            .send()
        else {
            return false;
        };
        let code = resp.status().as_u16();
        if !matches!(code, 301 | 302 | 303 | 307 | 308) {
            return false;
        }
        let loc = resp
            .headers()
            .get(LOCATION)
            .and_then(|v| v.to_str().ok())
            .unwrap_or("")
            .to_ascii_lowercase();
        !loc.contains("processverify")
    }

    pub fn recognition(&mut self, img: &[u8]) -> Option<String> {
        if let Some(ref mut api) = self.api_client {
            if let Some(res) = api.solve_ocr(img) {
                return Some(res);
            }
        }
        logger().warning(
            "未配置外部验证码网关（CHAOXING_CAPTCHA_API / captcha_api_url），原生轻量核心未内置重型 OCR 模型，如遇 403 请配置网关或走浏览器验证。",
        );
        None
    }

    pub fn try_pass(&mut self) -> bool {
        let Some(img) = self.get_captcha() else {
            return false;
        };
        let Some(tok) = self.recognition(&img) else {
            return false;
        };
        self.submit_captcha(&tok)
    }
}
