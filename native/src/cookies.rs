use std::collections::{BTreeMap, HashMap};
use std::fs;
use std::net::IpAddr;
use std::path::Path;
use std::sync::{Arc, Mutex, RwLock};
use std::time::Duration;

use reqwest::cookie::CookieStore;
use reqwest::header::{HeaderMap, HeaderName, HeaderValue, COOKIE};
use reqwest::redirect::Policy;
use reqwest::{Proxy, Url};

use crate::config::{
    COOKIES_PATH, DEFAULT_ACCEPT_LANGUAGE, DEFAULT_SEC_CH_UA, DEFAULT_SEC_CH_UA_MOBILE,
    DEFAULT_SEC_CH_UA_PLATFORM, DEFAULT_UA,
};
use crate::device_profile::DeviceProfile;
use crate::direct_net::{DirectDnsResolver, DirectNetManager};
use crate::error::{CxError, CxResult};
use crate::scheduler::CancelToken;

/// Read-only loader for legacy `cookies.txt` (UTF-8 BOM tolerant; never creates/updates/deletes).
pub fn use_cookies(path: Option<&Path>) -> BTreeMap<String, String> {
    let p = path.unwrap_or_else(|| Path::new(COOKIES_PATH));
    let Ok(raw) = fs::read_to_string(p) else {
        return BTreeMap::new();
    };
    let text = raw.strip_prefix('\u{feff}').unwrap_or(&raw).trim();
    let mut out = BTreeMap::new();
    for item in text.split(';') {
        if let Some((k, v)) = item.trim().split_once('=') {
            let key = k.trim();
            if !key.is_empty() {
                out.insert(key.to_string(), v.trim().to_string());
            }
        }
    }
    out
}

/// Strictly in-memory cookie jar implementing `reqwest::cookie::CookieStore`.
#[derive(Default)]
pub struct MemoryCookieJar {
    /// Keyed by `(domain_lowercase, cookie_name)` -> value.
    entries: RwLock<HashMap<(String, String), String>>,
}

impl MemoryCookieJar {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn replace<I, K, V>(&self, cookies: I)
    where
        I: IntoIterator<Item = (K, V)>,
        K: Into<String>,
        V: Into<String>,
    {
        let mut map = self.entries.write().unwrap();
        map.clear();
        for (k, v) in cookies {
            let name = k.into();
            if !name.is_empty() {
                map.insert(("".to_string(), name), v.into());
            }
        }
    }

    pub fn clear(&self) {
        self.entries.write().unwrap().clear();
    }

    pub fn set(&self, domain: &str, name: &str, value: &str) {
        let mut map = self.entries.write().unwrap();
        map.insert(
            (domain.trim().trim_start_matches('.').to_ascii_lowercase(), name.to_string()),
            value.to_string(),
        );
    }

    pub fn get(&self, name: &str) -> Option<String> {
        let map = self.entries.read().unwrap();
        let mut best: Option<&String> = None;
        for ((dom, k), v) in map.iter() {
            if k != name {
                continue;
            }
            if dom == "chaoxing.com" {
                return Some(v.clone());
            }
            if best.is_none() {
                best = Some(v);
            }
        }
        best.cloned()
    }

    pub fn replace_from_jar(&self, other: &MemoryCookieJar) {
        let src = other.entries.read().unwrap().clone();
        let mut dst = self.entries.write().unwrap();
        *dst = src;
    }

    pub fn merge_from(&self, other: &MemoryCookieJar) {
        let src = other.entries.read().unwrap().clone();
        let mut dst = self.entries.write().unwrap();
        for (k, v) in src {
            dst.insert(k, v);
        }
    }

    pub fn format_all_cookie_header(&self) -> String {
        let snap = self.snapshot();
        snap.into_iter()
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join("; ")
    }

    pub fn snapshot(&self) -> BTreeMap<String, String> {
        let map = self.entries.read().unwrap();
        let mut out = BTreeMap::new();
        for ((_, k), v) in map.iter() {
            out.insert(k.clone(), v.clone());
        }
        out
    }

    pub fn is_empty(&self) -> bool {
        self.entries.read().unwrap().is_empty()
    }

    fn domain_matches(cookie_domain: &str, req_host: &str) -> bool {
        if cookie_domain.is_empty() {
            return true;
        }
        let h = req_host.to_ascii_lowercase();
        h == cookie_domain || h.ends_with(&format!(".{cookie_domain}"))
    }
}

impl CookieStore for MemoryCookieJar {
    fn set_cookies(&self, cookie_headers: &mut dyn Iterator<Item = &HeaderValue>, url: &Url) {
        let req_host = url.host_str().unwrap_or("").to_ascii_lowercase();
        let mut map = self.entries.write().unwrap();
        for hv in cookie_headers {
            let Ok(raw) = hv.to_str() else {
                continue;
            };
            let mut parts = raw.split(';');
            let Some(first) = parts.next() else {
                continue;
            };
            let Some((name, val)) = first.trim().split_once('=') else {
                continue;
            };
            let name = name.trim();
            if name.is_empty() {
                continue;
            }
            let mut domain = req_host.clone();
            let mut expired = false;
            for attr in parts {
                let a = attr.trim();
                if let Some((ak, av)) = a.split_once('=') {
                    let ak_low = ak.trim().to_ascii_lowercase();
                    let av_trim = av.trim();
                    if ak_low == "domain" && !av_trim.is_empty() {
                        domain = av_trim.trim_start_matches('.').to_ascii_lowercase();
                    } else if ak_low == "max-age" {
                        if let Ok(secs) = av_trim.parse::<i64>() {
                            if secs <= 0 {
                                expired = true;
                            }
                        }
                    }
                }
            }
            let key = (domain, name.to_string());
            if expired {
                map.remove(&key);
            } else {
                map.insert(key, val.trim().to_string());
            }
        }
    }

    fn cookies(&self, url: &Url) -> Option<HeaderValue> {
        let req_host = url.host_str().unwrap_or("");
        let map = self.entries.read().unwrap();
        let mut matched: Vec<(&str, &str, &str)> = map
            .iter()
            .filter(|((dom, _), _)| Self::domain_matches(dom, req_host))
            .map(|((dom, name), val)| (dom.as_str(), name.as_str(), val.as_str()))
            .collect();
        // Sort by ascending domain specificity so more specific domains deterministically win.
        matched.sort_by(|a, b| a.0.len().cmp(&b.0.len()).then_with(|| a.0.cmp(b.0)).then_with(|| a.1.cmp(b.1)));
        let mut dedup: BTreeMap<&str, &str> = BTreeMap::new();
        for (_, name, val) in matched {
            dedup.insert(name, val);
        }
        if dedup.is_empty() {
            return None;
        }
        let joined = dedup
            .into_iter()
            .map(|(k, v)| format!("{k}={v}"))
            .collect::<Vec<_>>()
            .join("; ");
        HeaderValue::from_str(&joined).ok()
    }
}

pub fn default_headers_map() -> BTreeMap<String, String> {
    let mut h = BTreeMap::new();
    h.insert("User-Agent".to_string(), DEFAULT_UA.to_string());
    h.insert("sec-ch-ua".to_string(), DEFAULT_SEC_CH_UA.to_string());
    h.insert(
        "sec-ch-ua-mobile".to_string(),
        DEFAULT_SEC_CH_UA_MOBILE.to_string(),
    );
    h.insert(
        "sec-ch-ua-platform".to_string(),
        DEFAULT_SEC_CH_UA_PLATFORM.to_string(),
    );
    h.insert(
        "Accept-Language".to_string(),
        DEFAULT_ACCEPT_LANGUAGE.to_string(),
    );
    h
}

struct SessionConfigState {
    use_env_proxy: bool,
    proxy_url: String,
    profile_headers: Option<BTreeMap<String, String>>,
    active_profile: Option<DeviceProfile>,
    generation: u64,
}

impl Default for SessionConfigState {
    fn default() -> Self {
        Self {
            use_env_proxy: false,
            proxy_url: String::new(),
            profile_headers: None,
            active_profile: None,
            generation: 0,
        }
    }
}

struct CachedClients {
    generation: u64,
    direct: Option<reqwest::blocking::Client>,
    plain: Option<reqwest::blocking::Client>,
    direct_no_redirect: Option<reqwest::blocking::Client>,
    plain_no_redirect: Option<reqwest::blocking::Client>,
}

/// Thread-safe HTTP session manager mirroring `api/cookies.py::SessionManager`.
pub struct SessionManager {
    jar: Arc<MemoryCookieJar>,
    cfg: RwLock<SessionConfigState>,
    cached: RwLock<CachedClients>,
    relogin_lock: Mutex<()>,
    direct_net: Arc<DirectNetManager>,
}

impl SessionManager {
    pub fn new(direct_net: Arc<DirectNetManager>) -> Self {
        Self {
            jar: Arc::new(MemoryCookieJar::new()),
            cfg: RwLock::new(SessionConfigState::default()),
            cached: RwLock::new(CachedClients {
                generation: u64::MAX,
                direct: None,
                plain: None,
                direct_no_redirect: None,
                plain_no_redirect: None,
            }),
            relogin_lock: Mutex::new(()),
            direct_net,
        }
    }

    pub fn direct_net(&self) -> &Arc<DirectNetManager> {
        &self.direct_net
    }

    pub fn relogin_guard(&self) -> std::sync::MutexGuard<'_, ()> {
        self.relogin_lock.lock().unwrap()
    }

    pub fn set_use_env_proxy(&self, enabled: bool) {
        let mut st = self.cfg.write().unwrap();
        st.use_env_proxy = enabled;
        if enabled {
            st.proxy_url.clear();
        }
        st.generation += 1;
    }

    pub fn set_proxy(&self, proxy_url: &str, use_env_proxy: bool) {
        let mut st = self.cfg.write().unwrap();
        let trimmed = proxy_url.trim();
        if !trimmed.is_empty() {
            st.proxy_url = trimmed.to_string();
            st.use_env_proxy = false;
        } else {
            st.proxy_url.clear();
            st.use_env_proxy = use_env_proxy;
        }
        st.generation += 1;
    }

    pub fn get_proxy_config(&self) -> (bool, String) {
        let st = self.cfg.read().unwrap();
        (st.use_env_proxy, st.proxy_url.clone())
    }

    pub fn set_active_profile(&self, profile: Option<DeviceProfile>) {
        let mut st = self.cfg.write().unwrap();
        if let Some(ref p) = profile {
            st.profile_headers = Some(p.http_headers());
            let (use_env, purl) = p.proxy_settings();
            st.use_env_proxy = use_env;
            st.proxy_url = purl;
        } else {
            st.profile_headers = None;
        }
        st.active_profile = profile;
        st.generation += 1;
    }

    pub fn get_active_headers(&self) -> BTreeMap<String, String> {
        let st = self.cfg.read().unwrap();
        st.profile_headers
            .clone()
            .unwrap_or_else(default_headers_map)
    }

    pub fn cookie_jar(&self) -> Arc<MemoryCookieJar> {
        Arc::clone(&self.jar)
    }

    pub fn replace_cookies<I, K, V>(&self, cookies: I)
    where
        I: IntoIterator<Item = (K, V)>,
        K: Into<String>,
        V: Into<String>,
    {
        self.jar.replace(cookies);
    }

    pub fn clear(&self) {
        self.jar.clear();
        let mut st = self.cfg.write().unwrap();
        st.active_profile = None;
        st.profile_headers = None;
        st.proxy_url.clear();
        st.use_env_proxy = false;
        st.generation += 1;
        let mut c = self.cached.write().unwrap();
        c.generation = u64::MAX;
        c.direct = None;
        c.plain = None;
        c.direct_no_redirect = None;
        c.plain_no_redirect = None;
    }

    fn url_wants_direct_bypass(url: &str) -> bool {
        url.to_ascii_lowercase().contains("chaoxing.com")
    }

    fn build_client_with_jar(
        &self,
        jar: Arc<MemoryCookieJar>,
        allow_direct_bypass: bool,
        follow_redirects: bool,
        accept_invalid_certs: bool,
    ) -> CxResult<reqwest::blocking::Client> {
        let (use_env, proxy_url, headers_map) = {
            let st = self.cfg.read().unwrap();
            (
                st.use_env_proxy,
                st.proxy_url.clone(),
                st.profile_headers
                    .clone()
                    .unwrap_or_else(default_headers_map),
            )
        };

        let mut hmap = HeaderMap::new();
        for (k, v) in headers_map {
            if let (Ok(hn), Ok(hv)) = (
                HeaderName::from_bytes(k.as_bytes()),
                HeaderValue::from_str(&v),
            ) {
                hmap.insert(hn, hv);
            }
        }

        let mut builder = reqwest::blocking::Client::builder()
            .default_headers(hmap)
            .cookie_provider(jar)
            .timeout(Duration::from_secs(15));

        if !follow_redirects {
            builder = builder.redirect(Policy::none());
        }
        if accept_invalid_certs {
            builder = builder.danger_accept_invalid_certs(true);
        }

        if !proxy_url.is_empty() {
            let proxy = Proxy::all(&proxy_url)
                .map_err(|e| CxError::ConfigError(format!("无效代理地址 '{proxy_url}': {e}")))?;
            builder = builder.proxy(proxy);
        } else if !use_env {
            builder = builder.no_proxy();
            if allow_direct_bypass {
                let (lan_ip, cnt) = self.direct_net.ensure_ready();
                if let (Some(v4), true) = (lan_ip, cnt > 0) {
                    builder = builder
                        .local_address(IpAddr::V4(v4))
                        .dns_resolver(Arc::new(DirectDnsResolver::new(Arc::clone(
                            &self.direct_net,
                        ))));
                }
            }
        }

        builder
            .build()
            .map_err(|e| CxError::ConfigError(format!("构建 HTTP 客户端失败: {e}")))
    }

    /// Returns a cached client (for chaoxing.com hosts, binds physical NIC + AliDNS DoH when needed).
    pub fn get_client_for_url(&self, url: &str) -> CxResult<reqwest::blocking::Client> {
        let want_direct = Self::url_wants_direct_bypass(url);
        let direct_ready = !want_direct || self.direct_net.is_initialized();
        let gen = self.cfg.read().unwrap().generation;
        if direct_ready {
            let c = self.cached.read().unwrap();
            if c.generation == gen {
                let slot = if want_direct { &c.direct } else { &c.plain };
                if let Some(ref cli) = slot {
                    return Ok(cli.clone());
                }
            }
        }
        let client = self.build_client_with_jar(Arc::clone(&self.jar), want_direct, true, false)?;
        // Never cache a plain client into `c.direct` while DoH initialization is still in fail-cooldown.
        if !want_direct || self.direct_net.is_initialized() {
            let mut c = self.cached.write().unwrap();
            if c.generation != gen {
                c.generation = gen;
                c.direct = None;
                c.plain = None;
                c.direct_no_redirect = None;
                c.plain_no_redirect = None;
            }
            if want_direct {
                c.direct = Some(client.clone());
            } else {
                c.plain = Some(client.clone());
            }
        }
        Ok(client)
    }

    pub fn get_no_redirect_client_for_url(&self, url: &str) -> CxResult<reqwest::blocking::Client> {
        let want_direct = Self::url_wants_direct_bypass(url);
        let direct_ready = !want_direct || self.direct_net.is_initialized();
        let gen = self.cfg.read().unwrap().generation;
        if direct_ready {
            let c = self.cached.read().unwrap();
            if c.generation == gen {
                let slot = if want_direct {
                    &c.direct_no_redirect
                } else {
                    &c.plain_no_redirect
                };
                if let Some(ref cli) = slot {
                    return Ok(cli.clone());
                }
            }
        }
        let client = self.build_client_with_jar(Arc::clone(&self.jar), want_direct, false, false)?;
        if !want_direct || self.direct_net.is_initialized() {
            let mut c = self.cached.write().unwrap();
            if c.generation != gen {
                c.generation = gen;
                c.direct = None;
                c.plain = None;
                c.direct_no_redirect = None;
                c.plain_no_redirect = None;
            }
            if want_direct {
                c.direct_no_redirect = Some(client.clone());
            } else {
                c.plain_no_redirect = Some(client.clone());
            }
        }
        Ok(client)
    }

    /// Returns default cached client (chaoxing.com direct-bypass capable).
    pub fn get_client(&self) -> CxResult<reqwest::blocking::Client> {
        self.get_client_for_url("https://mooc1.chaoxing.com")
    }

    /// Returns an isolated client inheriting proxy/direct-bypass/profile headers with a fresh cookie jar.
    pub fn new_ephemeral_client_for_url(
        &self,
        url: &str,
        follow_redirects: bool,
        accept_invalid_certs: bool,
    ) -> CxResult<(reqwest::blocking::Client, Arc<MemoryCookieJar>)> {
        let ephem_jar = Arc::new(MemoryCookieJar::new());
        let client = self.build_client_with_jar(
            Arc::clone(&ephem_jar),
            Self::url_wants_direct_bypass(url),
            follow_redirects,
            accept_invalid_certs,
        )?;
        Ok((client, ephem_jar))
    }

    pub fn new_ephemeral_client(&self) -> CxResult<(reqwest::blocking::Client, Arc<MemoryCookieJar>)> {
        self.new_ephemeral_client_for_url("https://passport2.chaoxing.com", true, false)
    }

    /// Sends a reqwest RequestBuilder with Python urllib3 Retry semantics
    /// (`total=3`, `backoff_factor=0.5`, `status_forcelist=(429, 502, 503, 504)`).
    pub fn send_with_retry<F>(
        cancel: &CancelToken,
        backoff_scale: f64,
        mut build_req: F,
    ) -> Result<reqwest::blocking::Response, CxError>
    where
        F: FnMut() -> CxResult<reqwest::blocking::RequestBuilder>,
    {
        const MAX_RETRIES: usize = 3;
        let mut last_err: Option<String> = None;
        for attempt in 0..=MAX_RETRIES {
            cancel.wait_or_cancel(Duration::ZERO)?;
            let rb = build_req()?;
            match rb.send() {
                Ok(resp) => {
                    let code = resp.status().as_u16();
                    if matches!(code, 429 | 502 | 503 | 504) && attempt < MAX_RETRIES {
                        let wait_sec = 0.5 * (1u64 << attempt) as f64 * backoff_scale.max(0.0);
                        cancel.wait_or_cancel(Duration::from_secs_f64(wait_sec))?;
                        continue;
                    }
                    return Ok(resp);
                }
                Err(err) => {
                    last_err = Some(err.to_string());
                    if attempt < MAX_RETRIES {
                        let wait_sec = 0.5 * (1u64 << attempt) as f64 * backoff_scale.max(0.0);
                        cancel.wait_or_cancel(Duration::from_secs_f64(wait_sec))?;
                        continue;
                    }
                }
            }
        }
        Err(CxError::ConfigError(format!(
            "HTTP 请求失败: {}",
            last_err.unwrap_or_else(|| "unknown error".to_string())
        )))
    }

    pub fn format_cookie_header_for_url(&self, url: &Url) -> Option<String> {
        self.jar
            .cookies(url)
            .and_then(|hv| hv.to_str().ok().map(ToOwned::to_owned))
    }

    /// Sanity helper for verifying header constant usage.
    pub fn cookie_header_name() -> HeaderName {
        COOKIE
    }
}
