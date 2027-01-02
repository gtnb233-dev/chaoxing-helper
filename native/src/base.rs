use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use rand::seq::SliceRandom;
use rand::Rng;
use regex::Regex;
use reqwest::header::{HeaderMap, HeaderName, HeaderValue, ACCEPT, CONTENT_TYPE, ORIGIN, REFERER};
use serde_json::{Map, Value};

use crate::answer::{check_judgement, cut, sequence_matcher_ratio, QuestionQuery, TikuLocal};
use crate::bank_store::{resolve_bank_dir, BankStore, WorkYipiyueItem};
use crate::captcha::CxCaptcha;
use crate::cipher::{aes_encrypt_b64, video_enc};
use crate::config::{AUDIO_REFERER, THRESHOLD, VIDEO_REFERER};
use crate::cookies::{use_cookies, SessionManager};
use crate::decode::{
    decode_course_card, decode_course_folder, decode_course_list, decode_course_point,
    decode_questions_info, normalize_answer_text, parse_work_record_detail, CourseInfo,
    CoursePointItem, CoursePointList,
};
use crate::direct_net::DirectNetManager;
use crate::error::{CxError, CxResult};
use crate::logger::logger;
use crate::process::{pending_sign_activities, sign_succeeded};
use crate::scheduler::CancelToken;
use crate::video_quiz::VideoQuizSolver;

pub fn json_val_to_string(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::Bool(b)) => b.to_string(),
        Some(_) => String::new(),
    }
}

pub fn get_timestamp() -> String {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis().to_string())
        .unwrap_or_else(|_| "0".to_string())
}

#[derive(Debug, Clone)]
pub struct Endpoints {
    pub passport_base: String,
    pub mooc2_base: String,
    pub mooc1_base: String,
    pub mobile_base: String,
    pub detect_base: String,
    pub zhibo_base: String,
}

impl Default for Endpoints {
    fn default() -> Self {
        Self {
            passport_base: "https://passport2.chaoxing.com".to_string(),
            mooc2_base: "https://mooc2-ans.chaoxing.com".to_string(),
            mooc1_base: "https://mooc1.chaoxing.com".to_string(),
            mobile_base: "https://mobilelearn.chaoxing.com".to_string(),
            detect_base: "https://detect.chaoxing.com".to_string(),
            zhibo_base: "https://zhibo.chaoxing.com".to_string(),
        }
    }
}

impl Endpoints {
    pub fn all_to(base: &str) -> Self {
        let b = base.trim_end_matches('/').to_string();
        Self {
            passport_base: b.clone(),
            mooc2_base: b.clone(),
            mooc1_base: b.clone(),
            mobile_base: b.clone(),
            detect_base: b.clone(),
            zhibo_base: b,
        }
    }
}

#[derive(Debug, Clone, Default)]
pub struct Account {
    pub username: String,
    pub password: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum StudyResult {
    Success,
    Forbidden,
    Error,
    Timeout,
}

impl StudyResult {
    pub fn is_success(self) -> bool {
        self == StudyResult::Success
    }
    pub fn is_failure(self) -> bool {
        self != StudyResult::Success
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SignType {
    Normal = 0,
    Gesture = 3,
    Location = 4,
}

#[derive(Debug, Clone)]
pub struct LoginState {
    pub status: bool,
    pub msg: String,
}

pub struct RateLimiter {
    last_call: Mutex<Instant>,
    call_interval: f64,
}

impl RateLimiter {
    pub fn new(call_interval: f64) -> Self {
        Self {
            last_call: Mutex::new(Instant::now()),
            call_interval,
        }
    }

    pub fn limit_rate(
        &self,
        random_time: bool,
        random_min: f64,
        random_max: f64,
        scale: f64,
        cancel: &CancelToken,
    ) -> CxResult<()> {
        if scale <= 0.0 {
            return cancel.wait_or_cancel(Duration::ZERO);
        }
        let wait_secs = {
            let mut last = self.last_call.lock().unwrap();
            let now = Instant::now();
            let target = *last + Duration::from_secs_f64(self.call_interval * scale);
            let base_wait = target
                .saturating_duration_since(now)
                .as_secs_f64();
            let extra = if random_time && random_max > random_min {
                rand::thread_rng().gen_range(random_min..=random_max) * scale
            } else {
                0.0
            };
            let total = base_wait + extra;
            *last = now + Duration::from_secs_f64(total);
            total
        };
        if wait_secs > 0.0 {
            cancel.wait_or_cancel(Duration::from_secs_f64(wait_secs))?;
        }
        Ok(())
    }
}

pub fn multi_cut(answer: &str) -> Option<Vec<String>> {
    if answer.contains('|') {
        let parts: Vec<String> = answer
            .split('|')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned)
            .collect();
        if parts.len() >= 2 {
            return Some(parts);
        }
    }
    cut(Some(answer))
}

pub fn clean_res(res: &[String]) -> Vec<String> {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| {
        Regex::new(r"^[A-Za-z]\s*[.、:：)?）]?\s*|[.,!?;:，。！？；：]").unwrap()
    });
    res.iter()
        .map(|c| {
            if c.chars().count() > 1 {
                re.replace_all(c, "").trim().to_string()
            } else {
                c.trim().to_string()
            }
        })
        .collect()
}

pub fn normalize_text(text: &str) -> String {
    static RE_LEAD: OnceLock<Regex> = OnceLock::new();
    static RE_WS: OnceLock<Regex> = OnceLock::new();
    static RE_PUNCT: OnceLock<Regex> = OnceLock::new();
    let mapped: String = text
        .chars()
        .map(|ch| match ch {
            '⻛' => '风',
            '⻔' => '门',
            '⻋' => '车',
            '⻢' => '马',
            '⻘' => '青',
            '⻆' => '角',
            '⻣' => '骨',
            '⻉' => '贝',
            '⻝' => '食',
            '⻓' => '长',
            '⻅' => '见',
            '⻚' => '页',
            '⻜' => '飞',
            '⻥' => '鱼',
            '⻦' => '鸟',
            o => o,
        })
        .collect();
    let re_lead = RE_LEAD.get_or_init(|| Regex::new(r"^[A-Za-z]\s*[.、:：)?）]?\s*").unwrap());
    let re_ws = RE_WS.get_or_init(|| Regex::new(r"\s+").unwrap());
    let re_punct =
        RE_PUNCT.get_or_init(|| Regex::new(r#"[，。！？；：,.!?;:()（）\[\]【】"“”‘’\-_/\\|]"#).unwrap());
    let s1 = re_lead.replace(&mapped, "");
    let s2 = re_ws.replace_all(&s1, "");
    re_punct.replace_all(&s2, "").to_lowercase()
}

pub fn get_option_text(option: &str) -> String {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"^[A-Za-z]\s*[.、:：)?）]?\s*").unwrap());
    re.replace(option, "").trim().to_string()
}

pub fn best_option_by_similarity(target: &str, options: &[String], threshold: f64) -> String {
    let target_norm = normalize_text(target);
    if target_norm.is_empty() || options.is_empty() {
        return String::new();
    }
    let mut best_letter = String::new();
    let mut best_score = 0.0f64;
    for option in options {
        let opt_norm = normalize_text(&get_option_text(option));
        if opt_norm.is_empty() {
            continue;
        }
        let score = sequence_matcher_ratio(&target_norm, &opt_norm);
        if score > best_score {
            best_score = score;
            best_letter = option.chars().take(1).collect();
        }
    }
    if best_score >= threshold {
        logger().info(&format!(
            "相似度兜底匹配成功: {} (score={:.2}, threshold={:.2})",
            best_letter, best_score, threshold
        ));
        best_letter
    } else {
        String::new()
    }
}

pub fn is_subsequence(a: &str, o: &str) -> bool {
    let o_low: Vec<char> = o.to_lowercase().chars().collect();
    let mut pos = 0usize;
    for ch in a.to_lowercase().chars() {
        let mut found = false;
        while pos < o_low.len() {
            if o_low[pos] == ch {
                pos += 1;
                found = true;
                break;
            }
            pos += 1;
        }
        if !found {
            return false;
        }
    }
    true
}

pub fn random_answer(options: &str, q_type: &str) -> String {
    if options.is_empty() {
        return String::new();
    }
    let mut rng = rand::thread_rng();
    match q_type {
        "multiple" => {
            let Some(op_list) = multi_cut(options) else {
                return String::new();
            };
            let avail = op_list.len();
            if avail == 0 {
                return String::new();
            }
            let select_count = if avail <= 1 {
                avail
            } else {
                let min_p = 2.min(avail);
                let max_p = 4.min(avail);
                let weights: &[f64] = match max_p {
                    2 => &[1.0],
                    3 => &[0.3, 0.7],
                    4 => &[0.1, 0.5, 0.4],
                    _ => &[0.3, 0.4, 0.3],
                };
                let counts: Vec<usize> = (min_p..=max_p).collect();
                let w_slice = &weights[..counts.len().min(weights.len())];
                let sum: f64 = w_slice.iter().sum();
                let mut r = rng.gen::<f64>() * sum;
                let mut picked = counts[0];
                for (&cnt, &w) in counts.iter().zip(w_slice.iter()) {
                    if r <= w {
                        picked = cnt;
                        break;
                    }
                    r -= w;
                }
                picked
            };
            let mut chosen: Vec<char> = op_list
                .choose_multiple(&mut rng, select_count)
                .filter_map(|s| s.chars().next())
                .collect();
            chosen.sort();
            chosen.into_iter().collect()
        }
        "single" => {
            let parts: Vec<&str> = options.split('\n').collect();
            parts
                .choose(&mut rng)
                .and_then(|s| s.chars().next())
                .map(|c| c.to_string())
                .unwrap_or_default()
        }
        "judgement" => {
            if rng.gen_bool(0.5) {
                "true".to_string()
            } else {
                "false".to_string()
            }
        }
        _ => String::new(),
    }
}

/// Mirrors `api/base.py::_parse_work_record_list`.
pub fn parse_work_record_list(html_text: &str) -> Vec<(i64, f64)> {
    static RE_TIMES: OnceLock<Regex> = OnceLock::new();
    static RE_SCORE: OnceLock<Regex> = OnceLock::new();
    let re_t = RE_TIMES.get_or_init(|| Regex::new(r#"viewNum">第(\d+)次"#).unwrap());
    let re_s = RE_SCORE.get_or_init(|| Regex::new(r#"viewScore">([\d.]+)分"#).unwrap());
    let times: Vec<&str> = re_t
        .captures_iter(html_text)
        .map(|c| c.get(1).unwrap().as_str())
        .collect();
    let mut scores: Vec<&str> = re_s
        .captures_iter(html_text)
        .map(|c| c.get(1).unwrap().as_str())
        .collect();
    if times.len() != scores.len() {
        logger().warning(&format!(
            "作答记录次数/成绩数量不匹配({}/{}), 成绩按0处理",
            times.len(),
            scores.len()
        ));
        scores = vec!["0"; times.len()];
    }
    let mut out = Vec::new();
    for (t, s) in times.into_iter().zip(scores.into_iter()) {
        if let (Ok(ti), Ok(sf)) = (t.parse::<i64>(), s.parse::<f64>()) {
            out.push((ti, sf));
        }
    }
    out
}

#[derive(Debug, Clone)]
pub struct ChaoxingOptions {
    pub query_delay: f64,
    pub work_max_retries: i64,
    pub work_redo_enabled: bool,
    pub video_mode: String,
    pub browser_headless: bool,
    pub face_auto_capture: bool,
    pub fast_skip_probe: bool,
    pub work_delay_per_question: f64,
    pub doc_read_delay: f64,
    pub special_read_seconds: i64,
    pub auto_harvest_bank: bool,
    pub bank_dir: String,
    pub browser_channel: String,
    pub captcha_api_url: String,
    pub project_root: PathBuf,
    /// `1.0` in production; `0.0` in unit tests for instant execution.
    pub timing_scale: f64,
    /// Seconds advanced per video loop tick in tests when `timing_scale == 0.0` (defaults to `THRESHOLD`).
    pub test_video_step_sec: f64,
}

impl Default for ChaoxingOptions {
    fn default() -> Self {
        Self {
            query_delay: 0.0,
            work_max_retries: 3,
            work_redo_enabled: false,
            video_mode: "protocol".to_string(),
            browser_headless: true,
            face_auto_capture: false,
            fast_skip_probe: false,
            work_delay_per_question: 0.0,
            doc_read_delay: 0.0,
            special_read_seconds: 60,
            auto_harvest_bank: false,
            bank_dir: String::new(),
            browser_channel: "chrome".to_string(),
            captcha_api_url: String::new(),
            project_root: std::env::current_dir().unwrap_or_else(|_| PathBuf::from(".")),
            timing_scale: 1.0,
            test_video_step_sec: THRESHOLD as f64,
        }
    }
}

pub struct Chaoxing {
    pub account: Account,
    pub session: Arc<SessionManager>,
    pub tiku: Option<TikuLocal>,
    pub opts: ChaoxingOptions,
    pub endpoints: Endpoints,
    pub cancel: CancelToken,
    pub rate_limiter: RateLimiter,
    pub video_log_limiter: RateLimiter,
    course_enc_cache: Mutex<HashMap<(String, String), String>>,
}

impl Chaoxing {
    pub fn new(
        account: Account,
        tiku: Option<TikuLocal>,
        opts: ChaoxingOptions,
        endpoints: Endpoints,
        session: Option<Arc<SessionManager>>,
        cancel: CancelToken,
    ) -> Self {
        let sess = session
            .unwrap_or_else(|| Arc::new(SessionManager::new(DirectNetManager::global().clone())));
        Self {
            account,
            session: sess,
            tiku,
            opts,
            endpoints,
            cancel,
            rate_limiter: RateLimiter::new(0.5),
            video_log_limiter: RateLimiter::new(2.0),
            course_enc_cache: Mutex::new(HashMap::new()),
        }
    }

    pub fn login(&self, login_with_cookies: bool) -> LoginState {
        self.session.replace_cookies(std::iter::empty::<(String, String)>());
        if login_with_cookies {
            let cookies = use_cookies(None);
            if !cookies.is_empty() {
                self.session.replace_cookies(cookies);
                if self.validate_cookie_session() {
                    logger().info("登录成功");
                    return LoginState {
                        status: true,
                        msg: "登录成功".to_string(),
                    };
                }
                self.session.replace_cookies(std::iter::empty::<(String, String)>());
            }
            if self.account.username.is_empty() || self.account.password.is_empty() {
                return LoginState {
                    status: false,
                    msg: "未找到有效的 Cookie，请重新登录。".to_string(),
                };
            }
            logger().warning("文件登录失效，尝试使用本次提供的账号。");
        }

        let url = format!("{}/fanyalogin", self.endpoints.passport_base);
        let form = [
            ("fid", "-1".to_string()),
            ("uname", aes_encrypt_b64(&self.account.username)),
            ("password", aes_encrypt_b64(&self.account.password)),
            ("refer", "https%3A%2F%2Fi.chaoxing.com".to_string()),
            ("t", "true".to_string()),
            ("forbidotherlogin", "0".to_string()),
            ("validate", String::new()),
            ("doubleFactorLogin", "0".to_string()),
            ("independentId", "0".to_string()),
        ];

        let Ok((ephem_client, ephem_jar)) =
            self.session.new_ephemeral_client_for_url(&url, true, false)
        else {
            return LoginState {
                status: false,
                msg: "登录客户端初始化失败。".to_string(),
            };
        };

        let resp = match SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
            Ok(ephem_client
                .post(&url)
                .form(&form)
                .timeout(Duration::from_secs(20)))
        }) {
            Ok(r) => r,
            Err(_) => {
                logger().warning("登录请求失败");
                return LoginState {
                    status: false,
                    msg: "登录服务未正常响应，请检查网络或稍后重试。".to_string(),
                };
            }
        };

        if !resp.status().is_success() {
            return LoginState {
                status: false,
                msg: "登录服务未正常响应，请检查网络或稍后重试。".to_string(),
            };
        }

        let Ok(payload) = resp.json::<Value>() else {
            return LoginState {
                status: false,
                msg: "登录服务未正常响应，请检查网络或稍后重试。".to_string(),
            };
        };
        let status_ok = matches!(payload.get("status"), Some(Value::Bool(true)))
            || payload.get("status").and_then(Value::as_i64) == Some(1);
        if !status_ok {
            return LoginState {
                status: false,
                msg: "登录失败，请检查账号、密码或验证状态。".to_string(),
            };
        }
        if ephem_jar.is_empty() {
            return LoginState {
                status: false,
                msg: "未收到有效的登录状态，请重新登录。".to_string(),
            };
        }
        self.session.cookie_jar().replace_from_jar(&ephem_jar);
        logger().info("登录成功");
        LoginState {
            status: true,
            msg: "登录成功".to_string(),
        }
    }

    pub fn validate_cookie_session(&self) -> bool {
        if self.session.cookie_jar().get("_uid").is_none() {
            return false;
        }
        let url = format!("{}/mooc2-ans/visit/courselistdata", self.endpoints.mooc2_base);
        let Ok((ephem_client, ephem_jar)) =
            self.session.new_ephemeral_client_for_url(&url, true, false)
        else {
            return false;
        };
        ephem_jar.replace_from_jar(&self.session.cookie_jar());
        let resp = match ephem_client
            .post(&url)
            .form(&[
                ("courseType", "1"),
                ("courseFolderId", "0"),
                ("query", ""),
                ("superstarClass", "0"),
            ])
            .timeout(Duration::from_secs(8))
            .send()
        {
            Ok(r) => r,
            Err(_) => return false,
        };
        if resp.status().as_u16() != 200 {
            return false;
        }
        let text = resp.text().unwrap_or_default();
        if text.contains("passport2.chaoxing.com") || text.to_ascii_lowercase().contains("login") {
            return false;
        }
        true
    }

    pub fn relogin_if_needed(&self) -> bool {
        let _guard = self.session.relogin_guard();
        if self.validate_cookie_session() {
            return true;
        }
        if self.account.username.is_empty() || self.account.password.is_empty() {
            return false;
        }
        logger().info("当前登录已失效，正在重新登录。");
        self.login(false).status
    }

    pub fn get_name(&self) -> String {
        static RE: OnceLock<Regex> = OnceLock::new();
        let url = format!("{}/mooc/accountManage", self.endpoints.passport_base);
        let Ok(client) = self.session.get_client_for_url(&url) else {
            return String::new();
        };
        let Ok(resp) = client.get(&url).timeout(Duration::from_secs(10)).send() else {
            return String::new();
        };
        if resp.status().as_u16() != 200 {
            return String::new();
        }
        let text = resp.text().unwrap_or_default();
        let re = RE.get_or_init(|| Regex::new(r#"id="messageName"\s+value="([^"]*)""#).unwrap());
        re.captures(&text)
            .map(|c| c[1].trim().to_string())
            .unwrap_or_default()
    }

    pub fn get_fid(&self) -> String {
        self.session
            .cookie_jar()
            .get("fid")
            .unwrap_or_else(|| "1024".to_string())
    }

    pub fn get_uid(&self) -> CxResult<String> {
        let jar = self.session.cookie_jar();
        if let Some(u) = jar.get("_uid").or_else(|| jar.get("UID")) {
            return Ok(u);
        }
        Err(CxError::LoginError("Cannot get uid !".to_string()))
    }

    pub fn get_course_list(&self) -> CxResult<Vec<CourseInfo>> {
        let url = format!("{}/mooc2-ans/visit/courselistdata", self.endpoints.mooc2_base);
        let referer = "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction?moocDomain=https://mooc1-1.chaoxing.com/mooc-ans";
        let client = self.session.get_client_for_url(&url)?;
        let base_form = [
            ("courseType", "1"),
            ("courseFolderId", "0"),
            ("query", ""),
            ("superstarClass", "0"),
        ];

        let primary = SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
            Ok(client
                .post(&url)
                .header(REFERER, referer)
                .form(&base_form))
        });

        match primary {
            Ok(resp) => {
                if resp.status().as_u16() != 200 {
                    return Err(CxError::ConfigError(format!(
                        "读取课程列表失败 (HTTP {})",
                        resp.status().as_u16()
                    )));
                }
                let html = resp.text().unwrap_or_default();
                let mut course_list = decode_course_list(&html);
                logger().info("课程列表读取完毕...");

                let inter_url = format!("{}/mooc2-ans/visit/interaction", self.endpoints.mooc2_base);
                let inter_resp =
                    SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
                        Ok(client.get(&inter_url))
                    })?;
                if inter_resp.status().as_u16() != 200 {
                    return Err(CxError::ConfigError(format!(
                        "读取课程目录失败 (HTTP {})",
                        inter_resp.status().as_u16()
                    )));
                }
                let folders = decode_course_folder(&inter_resp.text().unwrap_or_default());
                for folder in folders {
                    let f_form = [
                        ("courseType", "1".to_string()),
                        ("courseFolderId", folder.id.clone()),
                        ("query", String::new()),
                        ("superstarClass", "0".to_string()),
                    ];
                    let f_resp = SessionManager::send_with_retry(
                        &self.cancel,
                        self.opts.timing_scale,
                        || Ok(client.post(&url).form(&f_form)),
                    )?;
                    if f_resp.status().as_u16() != 200 {
                        return Err(CxError::ConfigError(format!(
                            "读取文件夹课程失败 (HTTP {})",
                            f_resp.status().as_u16()
                        )));
                    }
                    course_list.extend(decode_course_list(&f_resp.text().unwrap_or_default()));
                }
                Ok(course_list)
            }
            Err(_) => {
                logger().warning("mooc2-ans 课程列表网络不可达，自动降级至 mooc1 容灾接口");
                let fb_url = format!("{}/mooc-ans/visit/courselistdata", self.endpoints.mooc1_base);
                let fb_client = self.session.get_client_for_url(&fb_url)?;
                let fb_resp =
                    SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
                        Ok(fb_client.post(&fb_url).form(&base_form))
                    })?;
                if fb_resp.status().as_u16() != 200 {
                    return Err(CxError::ConfigError(format!(
                        "读取课程列表(mooc1容灾)失败 (HTTP {})",
                        fb_resp.status().as_u16()
                    )));
                }
                logger().info("课程列表读取完毕(mooc1容灾)...");
                Ok(decode_course_list(&fb_resp.text().unwrap_or_default()))
            }
        }
    }

    pub fn get_platform_job_progress(
        &self,
        courses: &[CourseInfo],
    ) -> CxResult<Map<String, Value>> {
        if courses.is_empty() {
            return Ok(Map::new());
        }
        let url = format!("{}/mooc2-ans/mycourse/stu-job-info", self.endpoints.mooc2_base);
        let cp_str = courses
            .iter()
            .map(|c| format!("{}_{}", c.clazz_id, c.cpi))
            .collect::<Vec<_>>()
            .join(",");
        let client = self.session.get_client_for_url(&url)?;
        let resp = SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
            Ok(client
                .get(&url)
                .query(&[("clazzPersonStr", cp_str.as_str())])
                .header(
                    REFERER,
                    "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction",
                ))
        })?;
        if !resp.status().is_success() {
            return Err(CxError::ConfigError(format!(
                "查询平台进度失败 (HTTP {})",
                resp.status().as_u16()
            )));
        }
        let data: Value = resp
            .json()
            .map_err(|e| CxError::ConfigError(format!("解析 stu-job-info JSON 失败: {e}")))?;
        let mut out = Map::new();
        if let Some(arr) = data.get("jobArray").and_then(Value::as_array) {
            for item in arr {
                let clazz = match item.get("clazzId") {
                    Some(Value::String(s)) => s.clone(),
                    Some(Value::Number(n)) => n.to_string(),
                    _ => continue,
                };
                out.insert(clazz, item.clone());
            }
        }
        Ok(out)
    }

    pub fn get_activity_list(&self, course: &CourseInfo) -> Vec<Value> {
        let url = format!(
            "{}/v2/apis/active/student/activelist",
            self.endpoints.mobile_base
        );
        let Ok(client) = self.session.get_no_redirect_client_for_url(&url) else {
            return Vec::new();
        };
        let fid = self.get_fid();
        let ts = get_timestamp();
        let Ok(resp) = client
            .get(&url)
            .query(&[
                ("fid", fid.as_str()),
                ("courseId", course.course_id.as_str()),
                ("classId", course.clazz_id.as_str()),
                ("showNotStartedActive", "0"),
                ("_", ts.as_str()),
            ])
            .send()
        else {
            return Vec::new();
        };
        if resp.status().as_u16() != 200 {
            logger().error(&format!(
                "Failed to get activity list, return code: {}",
                resp.status().as_u16()
            ));
            return Vec::new();
        }
        let Ok(data) = resp.json::<Value>() else {
            return Vec::new();
        };
        if data.get("result").and_then(Value::as_i64) != Some(1) {
            return Vec::new();
        }
        data.get("data")
            .and_then(|d| d.get("activeList"))
            .and_then(Value::as_array)
            .cloned()
            .unwrap_or_default()
    }

    pub fn pre_sign(&self, course: &CourseInfo, activity_id: &str) -> String {
        let url = format!("{}/newsign/preSign", self.endpoints.mobile_base);
        let Ok(client) = self.session.get_client_for_url(&url) else {
            return String::new();
        };
        let uid = self.get_uid().unwrap_or_default();
        let Ok(resp) = client
            .get(&url)
            .query(&[
                ("general", "1"),
                ("sys", "1"),
                ("ls", "1"),
                ("appType", "15"),
                ("tid", ""),
                ("ut", "s"),
                ("uid", uid.as_str()),
                ("activePrimaryId", activity_id),
                ("courseId", course.course_id.as_str()),
                ("classId", course.clazz_id.as_str()),
            ])
            .send()
        else {
            return String::new();
        };
        resp.text().unwrap_or_default()
    }

    pub fn sign_in_normal(
        &self,
        course: &CourseInfo,
        activity_id: &str,
        name: &str,
        obj_id: &str,
        lat: f64,
        lon: f64,
    ) -> String {
        let url = format!("{}/pptSign/stuSignajax", self.endpoints.mobile_base);
        let Ok(client) = self.session.get_client_for_url(&url) else {
            return String::new();
        };
        let uid = self.get_uid().unwrap_or_default();
        let fid = self.get_fid();
        let lat_s = if lat == -1.0 {
            "-1".to_string()
        } else {
            lat.to_string()
        };
        let lon_s = if lon == -1.0 {
            "-1".to_string()
        } else {
            lon.to_string()
        };
        let Ok(resp) = client
            .get(&url)
            .query(&[
                ("activeId", activity_id),
                ("uid", uid.as_str()),
                ("fid", fid.as_str()),
                ("courseId", course.course_id.as_str()),
                ("classId", course.clazz_id.as_str()),
                ("clientip", ""),
                ("objectId", obj_id),
                ("name", name),
                ("useragent", ""),
                ("latitude", lat_s.as_str()),
                ("longitude", lon_s.as_str()),
                ("appType", "15"),
            ])
            .send()
        else {
            return String::new();
        };
        resp.text().unwrap_or_default()
    }

    pub fn sign_in_course(&self, course: &CourseInfo) -> usize {
        let activities = self.get_activity_list(course);
        let pending = pending_sign_activities(&activities);
        if pending.is_empty() {
            logger().info(&format!("课程 [{}] 没有进行中的签到活动", course.title));
            return 0;
        }
        let mut signed = 0usize;
        for act in pending {
            let aid = match &act.active_id {
                Value::String(s) => s.clone(),
                other => other.to_string(),
            };
            logger().info(&format!(
                "课程 [{}] 正在签到: {} (activeId={})",
                course.title, act.name, aid
            ));
            let _ = self.pre_sign(course, &aid);
            let res = self.sign_in_normal(course, &aid, "", "aaa", -1.0, -1.0);
            if sign_succeeded(Some(&res)) {
                signed += 1;
                logger().info(&format!("课程 [{}] 签到完成: {}", course.title, res));
            } else {
                logger().warning(&format!(
                    "课程 [{}] 签到未成功, 服务端返回: {}",
                    course.title, res
                ));
            }
        }
        signed
    }

    pub fn get_course_point(
        &self,
        course_id: &str,
        clazz_id: &str,
        cpi: &str,
    ) -> CxResult<CoursePointList> {
        let url = format!(
            "{}/mooc2-ans/mycourse/studentcourse?courseid={}&clazzid={}&cpi={}&ut=s",
            self.endpoints.mooc2_base, course_id, clazz_id, cpi
        );
        let client = self.session.get_client_for_url(&url)?;
        let res = match SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
            Ok(client.get(&url))
        }) {
            Ok(resp) => {
                if resp.status().as_u16() != 200 {
                    return Err(CxError::ConfigError(format!(
                        "读取课程章节失败 (HTTP {})",
                        resp.status().as_u16()
                    )));
                }
                logger().info("课程章节读取成功...");
                decode_course_point(&resp.text().unwrap_or_default())
            }
            Err(_) => {
                logger().warning("mooc2-ans 章节目录网络不可达，自动降级至 mooc1 studentstudycourselist");
                let fb_url = format!(
                    "{}/mooc-ans/mycourse/studentstudycourselist?courseId={}&clazzid={}&cpi={}&mooc2=1",
                    self.endpoints.mooc1_base, course_id, clazz_id, cpi
                );
                let fb_client = self.session.get_client_for_url(&fb_url)?;
                let fb_resp =
                    SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
                        Ok(fb_client.get(&fb_url))
                    })?;
                if fb_resp.status().as_u16() != 200 {
                    return Err(CxError::ConfigError(format!(
                        "读取课程章节(mooc1容灾)失败 (HTTP {})",
                        fb_resp.status().as_u16()
                    )));
                }
                logger().info("课程章节读取成功(mooc1容灾)...");
                decode_course_point(&fb_resp.text().unwrap_or_default())
            }
        };

        if !res.enc.trim().is_empty() {
            self.course_enc_cache.lock().unwrap().insert(
                (course_id.to_string(), clazz_id.to_string()),
                res.enc.trim().to_string(),
            );
        }
        Ok(res)
    }

    pub fn get_job_list(
        &self,
        course: &CourseInfo,
        point: &CoursePointItem,
    ) -> CxResult<(Vec<Value>, Map<String, Value>)> {
        self.rate_limiter
            .limit_rate(false, 0.0, 0.0, self.opts.timing_scale, &self.cancel)?;
        let prefetched_html = self.access_chapter_for_count(course, point);
        if let Some(ref html) = prefetched_html {
            self.extract_and_send_setlog(html);
            self.send_monitor_heartbeat(course, &point.id);
        }

        let mut job_list: Vec<Value> = Vec::new();
        let mut job_info: Map<String, Value> = Map::new();
        let url = format!("{}/mooc-ans/knowledge/cards", self.endpoints.mooc1_base);
        let client = self.session.get_client_for_url(&url)?;
        let mut empty_streak = 0usize;

        for num in 0..=6usize {
            let num_s = num.to_string();
            let resp =
                SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
                    Ok(client.get(&url).query(&[
                        ("clazzid", course.clazz_id.as_str()),
                        ("courseid", course.course_id.as_str()),
                        ("knowledgeid", point.id.as_str()),
                        ("ut", "s"),
                        ("cpi", course.cpi.as_str()),
                        ("v", "2025-0424-1038-3"),
                        ("mooc2", "1"),
                        ("num", num_s.as_str()),
                    ]))
                })?;
            if resp.status().as_u16() != 200 {
                return Err(CxError::ConfigError(format!(
                    "读取章节卡片失败 (HTTP {})",
                    resp.status().as_u16()
                )));
            }
            let body = resp.text().unwrap_or_default();
            let (mut page_jobs, page_info) = decode_course_card(&body);
            if page_info
                .get("notOpen")
                .and_then(Value::as_bool)
                .unwrap_or(false)
            {
                logger().info("该章节未开放");
                return Ok((Vec::new(), page_info));
            }
            let card_id = json_val_to_string(page_info.get("cardid"));
            for item in &mut page_jobs {
                if let Some(obj) = item.as_object_mut() {
                    obj.entry("_card_num".to_string())
                        .or_insert_with(|| Value::from(num as i64));
                    obj.entry("_card_id".to_string())
                        .or_insert_with(|| Value::String(card_id.clone()));
                }
            }
            let page_empty = page_jobs.is_empty();
            job_list.extend(page_jobs);
            for (k, v) in page_info {
                job_info.insert(k, v);
            }
            if page_empty && !body.contains("mArg") {
                empty_streak += 1;
                if num >= 2 && empty_streak >= 2 {
                    break;
                }
            } else {
                empty_streak = 0;
            }
        }

        if job_list.is_empty() && prefetched_html.is_none() && self.study_emptypage(course, point).is_failure() {
            return Err(CxError::ConfigError("空页面任务失败".to_string()));
        }
        logger().info("章节任务点读取成功...");
        Ok((job_list, job_info))
    }

    #[allow(clippy::too_many_arguments)]
    pub fn video_progress_log(
        &self,
        course: &CourseInfo,
        job: &mut Value,
        dtoken: &str,
        duration: i64,
        playing_time: i64,
        media_type: &str,
        isdrag: i32,
        referer: &str,
    ) -> CxResult<(bool, u16)> {
        self.video_log_limiter
            .limit_rate(true, 0.0, 2.0, self.opts.timing_scale, &self.cancel)?;
        let otherinfo = job.get("otherinfo").and_then(Value::as_str).unwrap_or("");
        if otherinfo.contains("courseId") {
            return Err(CxError::ConfigError(format!(
                "otherinfo abnormal: {otherinfo}"
            )));
        }
        let uid = self.get_uid()?;
        let jobid = job.get("jobid").and_then(Value::as_str).unwrap_or("");
        let objectid = job.get("objectid").and_then(Value::as_str).unwrap_or("");
        let enc = video_enc(&course.clazz_id, jobid, objectid, playing_time, duration, &uid);

        let url = format!(
            "{}/mooc-ans/multimedia/log/a/{}/{}",
            self.endpoints.mooc1_base, course.cpi, dtoken
        );
        let client = self.session.get_client_for_url(&url)?;

        let mut base_params: Vec<(String, String)> = vec![
            ("clazzId".into(), course.clazz_id.clone()),
            ("playingTime".into(), playing_time.to_string()),
            ("duration".into(), duration.to_string()),
            ("clipTime".into(), format!("0_{duration}")),
            ("objectId".into(), objectid.to_string()),
            ("otherInfo".into(), otherinfo.to_string()),
            ("courseId".into(), course.course_id.clone()),
            ("jobid".into(), jobid.to_string()),
            ("userid".into(), uid),
            ("isdrag".into(), isdrag.to_string()),
            ("view".into(), "pc".into()),
            ("enc".into(), enc),
            ("dtype".into(), media_type.to_string()),
        ];

        for (jkey, pkey) in [
            ("videoFaceCaptureEnc", "videoFaceCaptureEnc"),
            ("attDuration", "attDuration"),
            ("attDurationEnc", "attDurationEnc"),
        ] {
            if let Some(v) = job.get(jkey) {
                let s = match v {
                    Value::String(s) => s.clone(),
                    Value::Number(n) => n.to_string(),
                    _ => String::new(),
                };
                if !s.is_empty() {
                    base_params.push((pkey.into(), s));
                }
            }
        }

        let perform_request = |rt_val: &str| -> CxResult<(u16, String)> {
            let mut params = base_params.clone();
            params.push(("rt".into(), rt_val.to_string()));
            params.push(("_t".into(), get_timestamp()));
            let resp =
                SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
                    Ok(client
                        .get(&url)
                        .query(&params)
                        .header(REFERER, referer))
                })?;
            let mut status = resp.status().as_u16();
            let mut body = resp.text().unwrap_or_default();
            let need_captcha =
                status == 403 || body.contains("验证码") || body.contains("processVerify");
            if need_captcha {
                logger().warning("检测到验证码拦截，正在尝试自动通过验证码...");
                let cookies_str = reqwest::Url::parse(&url)
                    .ok()
                    .and_then(|u| self.session.format_cookie_header_for_url(&u))
                    .unwrap_or_default();
                let ua = self
                    .session
                    .get_active_headers()
                    .get("User-Agent")
                    .cloned()
                    .unwrap_or_default();
                if let Ok(mut solver) = CxCaptcha::new(
                    &self.session,
                    &self.endpoints.mooc1_base,
                    &ua,
                    &cookies_str,
                    &self.opts.captcha_api_url,
                ) {
                    let mut solved = false;
                    for attempt in 0..3 {
                        logger().info(&format!("第 {} 次尝试通关验证码...", attempt + 1));
                        if solver.try_pass() {
                            logger().info("验证码通关成功！");
                            solved = true;
                            break;
                        }
                        let _ = self.cancel.wait_or_cancel(Duration::from_secs_f64(
                            2.0 * self.opts.timing_scale.max(0.0),
                        ));
                    }
                    if solved {
                        self.session.cookie_jar().merge_from(&solver.jar);
                        if let Ok(retry_resp) = client
                            .get(&url)
                            .query(&params)
                            .header(REFERER, referer)
                            .send()
                        {
                            status = retry_resp.status().as_u16();
                            body = retry_resp.text().unwrap_or_default();
                        }
                    }
                }
            }
            Ok((status, body))
        };

        let extract_passed = |body: &str| -> (bool, u16) {
            let Ok(Value::Object(map)) = serde_json::from_str::<Value>(body) else {
                logger().warning("进度接口返回非 JSON 响应（可能触发风控页或登录失效）");
                return (false, 502);
            };
            match map.get("isPassed") {
                Some(Value::Bool(b)) => (*b, 200),
                Some(Value::Number(n)) => (n.as_i64().unwrap_or(0) != 0, 200),
                _ => {
                    logger().warning("进度接口 JSON 缺少 isPassed 字段");
                    (false, 502)
                }
            }
        };

        static RE_RT: OnceLock<Regex> = OnceLock::new();
        let mut rt = job
            .get("rt")
            .and_then(|v| v.as_str().map(ToOwned::to_owned).or_else(|| v.as_f64().map(|f| f.to_string())))
            .unwrap_or_default();
        if rt.is_empty() {
            let re = RE_RT.get_or_init(|| Regex::new(r"-rt_([1d])").unwrap());
            if let Some(c) = re.captures(otherinfo) {
                rt = if &c[1] == "d" {
                    "0.9".to_string()
                } else {
                    "1".to_string()
                };
            }
        }

        let (status, body) = if !rt.is_empty() {
            if let Some(obj) = job.as_object_mut() {
                obj.insert("rt".to_string(), Value::String(rt.clone()));
            }
            perform_request(&rt)?
        } else {
            let mut last = (500u16, String::new());
            for cand_rt in ["0.9", "1"] {
                let (st, bd) = perform_request(cand_rt)?;
                last = (st, bd);
                if st == 200 {
                    if let Some(obj) = job.as_object_mut() {
                        obj.insert("rt".to_string(), Value::String(cand_rt.to_string()));
                    }
                    return Ok(extract_passed(&last.1));
                } else if st == 403 {
                    logger().warning("出现403报错, 正常尝试切换rt");
                } else {
                    break;
                }
            }
            last
        };

        if status == 200 {
            return Ok(extract_passed(&body));
        }
        if status == 403 {
            logger().error("出现403报错, 尝试修复无效, 正在跳过当前任务点...");
            return Ok((false, 403));
        }
        logger().error(&format!("未知错误: {status}"));
        Ok((false, status))
    }

    pub fn refresh_video_status(&self, job: &Value, media_type: &str) -> Option<Map<String, Value>> {
        let _ = self
            .rate_limiter
            .limit_rate(true, 0.0, 0.2, self.opts.timing_scale, &self.cancel);
        let objectid = job.get("objectid").and_then(Value::as_str).unwrap_or("");
        let url = format!(
            "{}/ananas/status/{}?k={}&flag=normal",
            self.endpoints.mooc1_base,
            objectid,
            self.get_fid()
        );
        let referer = if media_type == "Video" {
            VIDEO_REFERER
        } else {
            AUDIO_REFERER
        };
        let client = self.session.get_client_for_url(&url).ok()?;
        let resp = client
            .get(&url)
            .header(REFERER, referer)
            .timeout(Duration::from_secs(8))
            .send()
            .ok()?;
        if resp.status().as_u16() != 200 {
            return None;
        }
        let Value::Object(data) = resp.json::<Value>().ok()? else {
            return None;
        };
        if data.get("status").and_then(Value::as_str) == Some("success") {
            Some(data)
        } else {
            None
        }
    }

    fn recover_after_forbidden(&self, job: &Value, media_type: &str) -> Option<Map<String, Value>> {
        if let Some(refreshed) = self.refresh_video_status(job, media_type) {
            return Some(refreshed);
        }
        if self.relogin_if_needed() {
            return self.refresh_video_status(job, media_type);
        }
        None
    }

    pub fn study_video(
        &self,
        course: &CourseInfo,
        job: &mut Value,
        job_info: &Map<String, Value>,
        mut speed: f64,
        media_type: &str,
    ) -> CxResult<StudyResult> {
        let referer = if media_type == "Video" {
            VIDEO_REFERER
        } else {
            AUDIO_REFERER
        };
        let objectid = job.get("objectid").and_then(Value::as_str).unwrap_or("");
        let info_url = format!(
            "{}/ananas/status/{}?k={}&flag=normal",
            self.endpoints.mooc1_base,
            objectid,
            self.get_fid()
        );
        let client = self.session.get_client_for_url(&info_url)?;
        let resp = match SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
            Ok(client.get(&info_url).header(REFERER, referer))
        }) {
            Ok(r) => r,
            Err(_) => {
                logger().error("获取视频状态失败");
                return Ok(StudyResult::Error);
            }
        };
        if resp.status().as_u16() != 200 {
            logger().error(&format!("获取视频状态失败: HTTP {}", resp.status().as_u16()));
            return Ok(StudyResult::Error);
        }
        let Ok(Value::Object(video_info)) = resp.json::<Value>() else {
            logger().error("解析视频状态失败");
            return Ok(StudyResult::Error);
        };
        if video_info.get("status").and_then(Value::as_str) != Some("success") {
            logger().error("视频状态返回非 success");
            return Ok(StudyResult::Error);
        }

        let mut dtoken = video_info
            .get("dtoken")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let mut _crc = video_info
            .get("crc")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let mut _key = video_info
            .get("key")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let mut duration = video_info
            .get("duration")
            .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
            .unwrap_or(0);
        let play_time = job
            .get("playTime")
            .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
            .unwrap_or(0)
            / 1000;
        let job_name = job
            .get("name")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();

        // Respect school speed lock (schooldoublespeed == 0)
        if let Some(ds) = job_info.get("schooldoublespeed") {
            let ds_str = match ds {
                Value::String(s) => s.trim().to_string(),
                Value::Number(n) => n.to_string(),
                _ => String::new(),
            };
            if ds_str == "0" && speed > 1.0 {
                logger().warning(&format!(
                    "学校禁止倍速播放 (schooldoublespeed=0)，自动锁定为 1.0 倍速: {}",
                    job_name
                ));
                speed = 1.0;
            }
        }

        // Shadow Coexistence boundary (Stage 4): never silently bypass browser/face requirements!
        let vmode = self.opts.video_mode.trim().to_ascii_lowercase();
        let flag_is_one = |k: &str| {
            job_info.get(k).map(|v| match v {
                Value::String(s) => s.trim() == "1",
                Value::Number(n) => n.as_i64() == Some(1),
                _ => false,
            }).unwrap_or(false)
        };
        let need_playing_face = flag_is_one("playingCapture") || flag_is_one("silentFaceCapture");
        let need_start_face = flag_is_one("startCapture") || flag_is_one("chapterCapture");
        if media_type == "Video"
            && (vmode == "browser"
                || vmode == "browser_silent"
                || (vmode == "auto" && (need_playing_face || need_start_face)))
        {
            return Err(CxError::BrowserStudyStopped(format!(
                "当前视频《{job_name}》命中浏览器/人脸抓拍模式 (video_mode={vmode}, start_face={need_start_face}, playing_face={need_playing_face})；Stage 4 原生核心不静默降级为纯协议，请改用 cx.cmd 或等待 Stage 5 原生浏览器层接管"
            )));
        }

        let mut last_log_time = play_time as f64;
        let mut play_time_f = play_time as f64;
        let mut last_iter = Instant::now();
        let mut last_monitor_at = last_iter;
        let mut last_monitor_play_time = play_time_f;
        let deadline = last_iter
            + Duration::from_secs(((duration - play_time).max(0) as u64) + 300);
        let mut final_checks = 0usize;
        let report_base = job_info
            .get("reportTimeInterval")
            .and_then(|v| v.as_i64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
            .unwrap_or(60)
            .max(30) as f64;
        let mut wait_time = (report_base + rand::thread_rng().gen_range(-2.0..=3.0)).max(15.0);
        let final_wait_sec = 15.0 * self.opts.timing_scale.max(0.0);
        let mut last_final_log_at: Option<Instant> = None;
        let mut started_logged = false;
        let mut next_monitor_gap = 30.0f64;

        logger().info(&format!(
            "开始任务: {}, 总时长: {}s, 已进行: {}s, 倍速: {}",
            job_name, duration, play_time, speed
        ));

        let mut quiz_solver = VideoQuizSolver::new(
            &self.session,
            &self.endpoints.mooc1_base,
            course,
            job.clone(),
            self.tiku.as_ref(),
            &self.opts.bank_dir,
            &self.opts.project_root,
            self.opts.auto_harvest_bank,
            self.opts.timing_scale,
            &self.cancel,
        );
        quiz_solver.prepare(false);

        let ignore_ctrl_zero = job_info
            .get("ignoreVideoCtrl")
            .map(|v| match v {
                Value::String(s) => s.trim() == "0",
                Value::Number(n) => n.as_i64() == Some(0),
                _ => false,
            })
            .unwrap_or(false);
        let allow_fast_probe = self.opts.fast_skip_probe && !ignore_ctrl_zero;
        let mut passed = false;
        if allow_fast_probe {
            let (p, _) = self.video_progress_log(
                course, job, &dtoken, duration, duration, media_type, 4, referer,
            )?;
            if p {
                logger().info(&format!("任务瞬间完成: {job_name}"));
                return Ok(StudyResult::Success);
            }
        }

        let mut forbidden_retry = 0usize;
        const MAX_FORBIDDEN_RETRY: usize = 2;

        while !passed {
            self.cancel.wait_or_cancel(Duration::ZERO)?;
            let now_check = Instant::now();
            if now_check >= deadline || final_checks >= 20 {
                logger().error("等待任务确认超时，未确认完成");
                return Ok(StudyResult::Timeout);
            }

            let is_final = play_time_f >= duration as f64;
            let final_due = match last_final_log_at {
                None => true,
                Some(t) => now_check.duration_since(t).as_secs_f64() >= final_wait_sec,
            };
            let (should_report, isdrag_val) = if !started_logged {
                (true, if is_final { 4 } else { 0 })
            } else if is_final && (final_due || final_checks == 0) {
                (true, 4)
            } else if !is_final && (play_time_f - last_log_time >= wait_time) {
                (true, 3)
            } else {
                (false, 3)
            };

            if should_report {
                if is_final {
                    final_checks += 1;
                    last_final_log_at = Some(now_check);
                }
                let (p, state) = self.video_progress_log(
                    course,
                    job,
                    &dtoken,
                    duration,
                    play_time_f as i64,
                    media_type,
                    isdrag_val,
                    referer,
                )?;
                passed = p;
                started_logged = true;

                if state == 403 {
                    if forbidden_retry >= MAX_FORBIDDEN_RETRY {
                        logger().warning("403重试失败, 跳过当前任务");
                        return Ok(StudyResult::Forbidden);
                    }
                    forbidden_retry += 1;
                    logger().warning(&format!(
                        "出现403报错, 正在尝试刷新会话状态 (第{}次)",
                        forbidden_retry
                    ));
                    let wait_403 =
                        rand::thread_rng().gen_range(2.0..=4.0) * self.opts.timing_scale.max(0.0);
                    self.cancel
                        .wait_or_cancel(Duration::from_secs_f64(wait_403))?;
                    if let Some(refreshed) = self.recover_after_forbidden(job, media_type) {
                        if let (Some(dt), Some(dur)) = (
                            refreshed.get("dtoken").and_then(Value::as_str),
                            refreshed.get("duration").and_then(|v| {
                                v.as_i64()
                                    .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
                            }),
                        ) {
                            dtoken = dt.to_string();
                            duration = dur;
                            if let Some(c) = refreshed.get("crc").and_then(Value::as_str) {
                                _crc = c.to_string();
                            }
                            if let Some(k) = refreshed.get("key").and_then(Value::as_str) {
                                _key = k.to_string();
                            }
                            if let Some(rpt_raw) = refreshed.get("playTime").and_then(|v| {
                                v.as_i64()
                                    .or_else(|| v.as_str().and_then(|s| s.parse().ok()))
                            }) {
                                let mut rpt = rpt_raw;
                                if rpt > duration && rpt / 1000 <= duration {
                                    rpt /= 1000;
                                }
                                if (0..=duration).contains(&rpt) {
                                    play_time_f = rpt as f64;
                                }
                            }
                            started_logged = false;
                            continue;
                        }
                    }
                    logger().error("会话恢复失败，刷新后的元数据缺少必要字段 (dtoken, duration)");
                    return Ok(StudyResult::Error);
                } else if !passed && state != 200 {
                    return Ok(StudyResult::Error);
                }

                wait_time = (report_base + rand::thread_rng().gen_range(-2.0..=3.0)).max(15.0);
                last_log_time = play_time_f;
            }

            if passed {
                break;
            }

            let now = Instant::now();
            let dt = if self.opts.timing_scale <= 0.0 {
                self.opts.test_video_step_sec * speed
            } else {
                now.duration_since(last_iter).as_secs_f64() * speed
            };
            last_iter = now;
            play_time_f = (play_time_f + dt).min(duration as f64);

            let kid = json_val_to_string(job_info.get("knowledgeid"));
            if !kid.is_empty() {
                let monitor_due = if self.opts.timing_scale > 0.0 {
                    now.duration_since(last_monitor_at).as_secs_f64() >= next_monitor_gap
                } else {
                    (play_time_f - last_monitor_play_time) >= next_monitor_gap
                };
                if monitor_due {
                    last_monitor_at = now;
                    last_monitor_play_time = play_time_f;
                    next_monitor_gap = rand::thread_rng().gen_range(27.0..=34.0);
                    self.send_monitor_heartbeat(course, &kid);
                }
            }

            quiz_solver.check_due(play_time_f);

            if self.opts.timing_scale > 0.0 {
                self.cancel.wait_or_cancel(Duration::from_secs_f64(
                    (THRESHOLD as f64) * self.opts.timing_scale,
                ))?;
            }
        }

        logger().info(&format!("任务完成: {job_name}"));
        Ok(StudyResult::Success)
    }

    pub fn study_document(&self, course: &CourseInfo, job: &Value) -> CxResult<StudyResult> {
        static RE_NODE: OnceLock<Regex> = OnceLock::new();
        let otherinfo = job.get("otherinfo").and_then(Value::as_str).unwrap_or("");
        let re = RE_NODE.get_or_init(|| Regex::new(r"nodeId_(.*?)-").unwrap());
        let Some(cap) = re.captures(otherinfo) else {
            logger().error("文档任务缺少 nodeId 参数，无法提交");
            return Ok(StudyResult::Error);
        };
        let node_id = &cap[1];
        if self.opts.doc_read_delay > 0.0 && self.opts.timing_scale > 0.0 {
            let stay = rand::thread_rng()
                .gen_range((self.opts.doc_read_delay * 0.7)..=(self.opts.doc_read_delay * 1.3))
                * self.opts.timing_scale;
            logger().info(&format!("文档任务拟人停留 {:.1} 秒后完成", stay));
            self.cancel.wait_or_cancel(Duration::from_secs_f64(stay))?;
        }
        let jobid = job.get("jobid").and_then(Value::as_str).unwrap_or("");
        let jtoken = job.get("jtoken").and_then(Value::as_str).unwrap_or("");
        let url = format!(
            "{}/ananas/job/document?jobid={}&knowledgeid={}&courseid={}&clazzid={}&jtoken={}&_dc={}",
            self.endpoints.mooc1_base,
            jobid,
            node_id,
            course.course_id,
            course.clazz_id,
            jtoken,
            get_timestamp()
        );
        let client = self.session.get_client_for_url(&url)?;
        let resp = SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
            Ok(client.get(&url))
        })?;
        Ok(if resp.status().as_u16() == 200 {
            StudyResult::Success
        } else {
            StudyResult::Error
        })
    }

    pub fn study_read(
        &self,
        course: &CourseInfo,
        job: &Value,
        job_info: &Map<String, Value>,
    ) -> CxResult<StudyResult> {
        let is_special = job
            .get("special")
            .and_then(Value::as_bool)
            .unwrap_or(false);
        if is_special {
            let title = job.get("title").and_then(Value::as_str).unwrap_or("");
            logger().warning(&format!(
                "专题阅读任务《{title}》需要浏览器阅读门户停留（Stage 5 范围），当前返回未完成以便切回 cx.cmd 处理"
            ));
            return Ok(StudyResult::Error);
        }
        if self.opts.doc_read_delay > 0.0 && self.opts.timing_scale > 0.0 {
            let stay = rand::thread_rng()
                .gen_range((self.opts.doc_read_delay * 0.7)..=(self.opts.doc_read_delay * 1.3))
                * self.opts.timing_scale;
            self.cancel.wait_or_cancel(Duration::from_secs_f64(stay))?;
        }
        let url = format!("{}/ananas/job/readv2", self.endpoints.mooc1_base);
        let client = self.session.get_client_for_url(&url)?;
        let jobid = json_val_to_string(job.get("jobid"));
        let knowledgeid = json_val_to_string(job_info.get("knowledgeid"));
        let jtoken = json_val_to_string(job.get("jtoken"));
        let resp = SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
            Ok(client.get(&url).query(&[
                ("jobid", jobid.as_str()),
                ("knowledgeid", knowledgeid.as_str()),
                ("jtoken", jtoken.as_str()),
                ("courseid", course.course_id.as_str()),
                ("clazzid", course.clazz_id.as_str()),
            ]))
        })?;
        if resp.status().as_u16() != 200 {
            return Ok(StudyResult::Error);
        }
        let Ok(v) = resp.json::<Value>() else {
            return Ok(StudyResult::Error);
        };
        let msg = v.get("msg").and_then(Value::as_str).unwrap_or("");
        let ok = v.get("status").and_then(Value::as_bool).unwrap_or(false)
            || msg.contains("已完成")
            || msg.contains("已经完成");
        if ok {
            logger().info(&format!("阅读任务学习 -> {msg}"));
            return Ok(StudyResult::Success);
        }
        if msg.contains("无效") || msg.to_ascii_lowercase().contains("illegal") {
            logger().warning(&format!(
                "阅读任务返回 '{msg}'，需按专题阅读门户处理（Stage 5 范围），当前返回未完成"
            ));
        }
        Ok(StudyResult::Error)
    }

    pub fn study_work(
        &self,
        course: &CourseInfo,
        job: &Value,
        job_info: &Map<String, Value>,
    ) -> CxResult<StudyResult> {
        let Some(ref tiku) = self.tiku else {
            logger().warning("题库未配置或已禁用，无法作答章节作业；该任务点未提交，返回失败");
            return Ok(StudyResult::Error);
        };
        if tiku.disabled {
            logger().warning("题库未配置或已禁用，无法作答章节作业；该任务点未提交，返回失败");
            return Ok(StudyResult::Error);
        }
        let mut rollback_times: usize = 0;

        let max_retries: usize = if self.opts.work_redo_enabled {
            self.opts.work_max_retries.max(1) as usize
        } else {
            0
        };
        let work_url = format!("{}/mooc-ans/api/work", self.endpoints.mooc1_base);
        let client = self.session.get_client_for_url(&work_url)?;

        let jobid = json_val_to_string(job.get("jobid"));
        let work_id_clean = jobid.replace("work-", "");
        let knowledgeid = json_val_to_string(job_info.get("knowledgeid"));
        let ktoken = json_val_to_string(job_info.get("ktoken"));
        let cpi_raw = json_val_to_string(job_info.get("cpi"));
        let cpi = if cpi_raw.is_empty() {
            course.cpi.clone()
        } else {
            cpi_raw
        };
        let enc = json_val_to_string(job.get("enc"));

        for attempt in 0..=max_retries {
            if attempt > 0 {
                logger().warning(&format!(
                    "章节检测重做第 {}/{} 轮，重新作答",
                    attempt, max_retries
                ));
                self.cancel.wait_or_cancel(Duration::from_secs_f64(
                    2.0 * self.opts.timing_scale.max(0.0),
                ))?;
            }

            // Fetch questions with up to 3 attempts
            let mut fetched: Option<Value> = None;
            let mut skip_success = false;
            for fetch_try in 0..3 {
                let resp = SessionManager::send_with_retry(
                    &self.cancel,
                    self.opts.timing_scale,
                    || {
                        Ok(client.get(&work_url).query(&[
                            ("api", "1"),
                            ("workId", work_id_clean.as_str()),
                            ("jobid", jobid.as_str()),
                            ("originJobId", jobid.as_str()),
                            ("needRedirect", "true"),
                            ("skipHeader", "true"),
                            ("knowledgeid", knowledgeid.as_str()),
                            ("ktoken", ktoken.as_str()),
                            ("cpi", cpi.as_str()),
                            ("ut", "s"),
                            ("clazzId", course.clazz_id.as_str()),
                            ("type", ""),
                            ("enc", enc.as_str()),
                            ("mooc2", "1"),
                            ("courseid", course.course_id.as_str()),
                        ]))
                    },
                );
                if let Ok(r) = resp {
                    let final_url = r.url().to_string();
                    let status = r.status().as_u16();
                    let html = r.text().unwrap_or_default();
                    if html.contains("教师未创建完成该测验")
                        || final_url.contains("selectWorkQuestionYiPiYue")
                        || html.contains("查看已批阅作业")
                    {
                        logger().info("跳过章节检测: 已批阅或教师未创建完成");
                        skip_success = true;
                        break;
                    }
                    let qobj = decode_questions_info(&html);
                    let has_q = qobj
                        .get("questions")
                        .and_then(Value::as_array)
                        .map(|a| !a.is_empty())
                        .unwrap_or(false);
                    if status == 200 && has_q {
                        fetched = Some(qobj);
                        break;
                    }
                }
                if fetch_try < 2 {
                    self.cancel.wait_or_cancel(Duration::from_secs_f64(
                        1.0 * self.opts.timing_scale.max(0.0),
                    ))?;
                }
            }
            if skip_success {
                return Ok(StudyResult::Success);
            }
            let Some(Value::Object(mut form_map)) = fetched else {
                logger().error("获取章节检测题目失败, 达到最大重试次数");
                return Ok(StudyResult::Error);
            };

            let work_start = Instant::now();
            let questions_arr = form_map
                .remove("questions")
                .and_then(|v| match v {
                    Value::Array(a) => Some(a),
                    _ => None,
                })
                .unwrap_or_default();
            let total_questions = questions_arr.len();
            let mut found_answers = 0usize;
            let mut resolved_fields: Vec<(String, String, String, bool)> = Vec::new();

            for q in &questions_arr {
                let qid = q.get("id").and_then(Value::as_str).unwrap_or("");
                let qtitle = q.get("title").and_then(Value::as_str).unwrap_or("");
                let qopts = q.get("options").and_then(Value::as_str).unwrap_or("");
                let qtype = q.get("type").and_then(Value::as_str).unwrap_or("");
                let qtype_code = q
                    .get("answerField")
                    .and_then(|af| af.get(format!("answertype{qid}")))
                    .and_then(Value::as_str)
                    .unwrap_or("");

                if self.opts.query_delay > 0.0 && self.opts.timing_scale > 0.0 {
                    self.cancel.wait_or_cancel(Duration::from_secs_f64(
                        self.opts.query_delay * self.opts.timing_scale,
                    ))?;
                }
                let res = tiku.query(&QuestionQuery {
                    id: qid,
                    title: qtitle,
                    qtype,
                    exam_mode: false,
                });

                let mut answer = String::new();
                let mut covered = false;
                if let Some(ref raw_res) = res {
                    match qtype {
                        "multiple" => {
                            if let (Some(options_list), Some(res_list)) =
                                (multi_cut(qopts), multi_cut(raw_res))
                            {
                                let mut letters: Vec<char> = Vec::new();
                                for a in clean_res(&res_list) {
                                    let mut matched = false;
                                    for o in &options_list {
                                        if is_subsequence(&a, o) {
                                            if let Some(ch) = o.chars().next() {
                                                if !letters.contains(&ch) {
                                                    letters.push(ch);
                                                }
                                            }
                                            matched = true;
                                            break;
                                        }
                                    }
                                    if !matched {
                                        let bl = best_option_by_similarity(&a, &options_list, 0.8);
                                        if let Some(ch) = bl.chars().next() {
                                            if !letters.contains(&ch) {
                                                letters.push(ch);
                                            }
                                        }
                                    }
                                }
                                letters.sort();
                                answer = letters.into_iter().collect();
                            }
                        }
                        "single" => {
                            if let Some(options_list) = multi_cut(qopts) {
                                let t_res = clean_res(&[raw_res.clone()]);
                                if let Some(first) = t_res.first() {
                                    for o in &options_list {
                                        if is_subsequence(first, o) {
                                            answer = o.chars().take(1).collect();
                                            break;
                                        }
                                    }
                                    if answer.is_empty() {
                                        answer =
                                            best_option_by_similarity(first, &options_list, 0.8);
                                    }
                                }
                            }
                        }
                        "judgement" => {
                            match check_judgement(raw_res, &tiku.true_list, &tiku.false_list) {
                                1 => answer = "true".to_string(),
                                0 => answer = "false".to_string(),
                                _ => answer.clear(),
                            }
                        }
                        _ => {
                            answer = raw_res.clone();
                        }
                    }
                    if answer.is_empty() {
                        answer = random_answer(qopts, qtype);
                    } else {
                        covered = true;
                        found_answers += 1;
                    }
                } else {
                    answer = random_answer(qopts, qtype);
                }
                resolved_fields.push((qid.to_string(), answer, qtype_code.to_string(), covered));
            }

            let cover_rate = if total_questions > 0 {
                (found_answers as f64 / total_questions as f64) * 100.0
            } else {
                0.0
            };
            logger().info(&format!("章节检测题库覆盖率： {:.0}%", cover_rate));
            let low_cover = cover_rate < tiku.cover_rate * 100.0;
            let py_flag = if tiku.get_submit_params() == "1" {
                "1"
            } else if !low_cover || rollback_times >= 1 || tiku.submit_low_cover {
                ""
            } else {
                logger().info(&format!(
                    "章节检测题库覆盖率低于{:.0}%，不予提交",
                    tiku.cover_rate * 100.0
                ));
                "1"
            };
            form_map.insert("pyFlag".to_string(), Value::String(py_flag.to_string()));

            for (qid, ans, qtc, covered) in resolved_fields {
                let final_ans = if py_flag == "1" && !covered {
                    String::new()
                } else {
                    ans
                };
                form_map.insert(format!("answer{qid}"), Value::String(final_ans));
                form_map.insert(format!("answertype{qid}"), Value::String(qtc));
            }

            if self.opts.work_delay_per_question > 0.0
                && total_questions > 0
                && self.opts.timing_scale > 0.0
            {
                let per_q = rand::thread_rng().gen_range(
                    (self.opts.work_delay_per_question * 0.75)
                        ..=(self.opts.work_delay_per_question * 1.25),
                );
                let target_wait = (180.0f64).min((12.0f64).max(total_questions as f64 * per_q))
                    * self.opts.timing_scale;
                let remain = target_wait - work_start.elapsed().as_secs_f64();
                if remain > 0.0 {
                    self.cancel.wait_or_cancel(Duration::from_secs_f64(remain))?;
                }
            }

            let submit_url = format!(
                "{}/mooc-ans/work/addStudentWorkNew",
                self.endpoints.mooc1_base
            );
            let form_pairs: Vec<(String, String)> = form_map
                .iter()
                .map(|(k, v)| {
                    let s = match v {
                        Value::String(s) => s.clone(),
                        Value::Null => String::new(),
                        other => other.to_string(),
                    };
                    (k.clone(), s)
                })
                .collect();

            let mut extra_headers = HeaderMap::new();
            for (k, v) in [
                ("X-Requested-With", "XMLHttpRequest"),
                ("Sec-Fetch-Site", "same-origin"),
                ("Sec-Fetch-Mode", "cors"),
                ("Sec-Fetch-Dest", "empty"),
            ] {
                if let (Ok(hn), Ok(hv)) = (
                    HeaderName::from_bytes(k.as_bytes()),
                    HeaderValue::from_str(v),
                ) {
                    extra_headers.insert(hn, hv);
                }
            }
            extra_headers.insert(
                ACCEPT,
                HeaderValue::from_static("application/json, text/javascript, */*; q=0.01"),
            );
            extra_headers.insert(
                CONTENT_TYPE,
                HeaderValue::from_static("application/x-www-form-urlencoded; charset=UTF-8"),
            );
            if let Ok(orig) = HeaderValue::from_str(&self.endpoints.mooc1_base) {
                extra_headers.insert(ORIGIN, orig);
            }

            let submit_resp =
                SessionManager::send_with_retry(&self.cancel, self.opts.timing_scale, || {
                    Ok(client
                        .post(&submit_url)
                        .headers(extra_headers.clone())
                        .form(&form_pairs))
                })?;
            if submit_resp.status().as_u16() != 200 {
                return Ok(StudyResult::Error);
            }
            let Ok(res_json) = submit_resp.json::<Value>() else {
                logger().error("章节检测提交返回非 JSON 响应");
                return Ok(StudyResult::Error);
            };
            let ok_status = res_json
                .get("status")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let msg = res_json.get("msg").and_then(Value::as_str).unwrap_or("");
            if !ok_status {
                logger().error(&format!("答题提交失败 -> {msg}"));
                return Ok(StudyResult::Error);
            }
            logger().info(&format!(
                "{}答题成功 -> {}",
                if py_flag.is_empty() { "提交" } else { "保存" },
                msg
            ));

            if py_flag == "1" {
                return Ok(StudyResult::Success);
            }

            let Some((all_correct, score, unknown, wrong_cnt)) =
                self.check_work_result(course, job, job_info, &form_map)?
            else {
                return Ok(StudyResult::Success);
            };
            if all_correct || score >= 99.95 || unknown > 0 {
                return Ok(StudyResult::Success);
            }
            if attempt >= max_retries {
                logger().warning(&format!(
                    "章节检测有 {}/{} 题回答错误（成绩 {} 分），已保留本次成绩",
                    wrong_cnt, total_questions, score
                ));
                return Ok(StudyResult::Success);
            }
            rollback_times += 1;
        }
        Ok(StudyResult::Error)
    }

    fn check_work_result(
        &self,
        course: &CourseInfo,
        job: &Value,
        job_info: &Map<String, Value>,
        form_map: &Map<String, Value>,
    ) -> CxResult<Option<(bool, f64, usize, usize)>> {
        let jobid = json_val_to_string(job.get("jobid"));
        let work_id_form = json_val_to_string(
            form_map
                .get("workId")
                .or_else(|| form_map.get("workRelationId")),
        );
        let work_id = if !work_id_form.is_empty() {
            work_id_form
        } else {
            jobid.replace("work-", "")
        };
        let work_answer_id = json_val_to_string(form_map.get("workAnswerId"));
        let cpi_owned = if !course.cpi.is_empty() {
            course.cpi.clone()
        } else {
            let fc = json_val_to_string(form_map.get("cpi"));
            if !fc.is_empty() {
                fc
            } else {
                json_val_to_string(job_info.get("cpi"))
            }
        };
        let cpi = cpi_owned.as_str();

        let rec_url = format!("{}/mooc-ans/work/record-list", self.endpoints.mooc1_base);
        let client = self.session.get_client_for_url(&rec_url)?;
        let mut records: Vec<(i64, f64)> = Vec::new();
        for attempt in 0..5 {
            if let Ok(resp) = client
                .get(&rec_url)
                .query(&[
                    ("courseId", course.course_id.as_str()),
                    ("classId", course.clazz_id.as_str()),
                    ("workId", work_id.as_str()),
                    ("workAnswerId", work_answer_id.as_str()),
                    ("cpi", cpi),
                    ("api", "1"),
                    ("mooc2", "1"),
                    ("ut", "s"),
                ])
                .timeout(Duration::from_secs(20))
                .send()
            {
                let html = resp.text().unwrap_or_default();
                let parsed = parse_work_record_list(&html);
                if !parsed.is_empty() {
                    records = parsed;
                    break;
                }
            }
            if attempt < 4 {
                self.cancel.wait_or_cancel(Duration::from_secs_f64(
                    1.5 * self.opts.timing_scale.max(0.0),
                ))?;
            }
        }

        if records.is_empty() {
            // Fallback: check /mooc-ans/api/work page state
            let work_url = format!("{}/mooc-ans/api/work", self.endpoints.mooc1_base);
            let knowledgeid = json_val_to_string(job_info.get("knowledgeid"));
            let ktoken = json_val_to_string(job_info.get("ktoken"));
            let enc = json_val_to_string(job.get("enc"));
            let work_id_clean = jobid.replace("work-", "");
            let Ok(resp) = client
                .get(&work_url)
                .query(&[
                    ("api", "1"),
                    ("workId", work_id_clean.as_str()),
                    ("jobid", jobid.as_str()),
                    ("originJobId", jobid.as_str()),
                    ("needRedirect", "true"),
                    ("skipHeader", "true"),
                    ("knowledgeid", knowledgeid.as_str()),
                    ("ktoken", ktoken.as_str()),
                    ("cpi", cpi),
                    ("ut", "s"),
                    ("clazzId", course.clazz_id.as_str()),
                    ("type", ""),
                    ("enc", enc.as_str()),
                    ("mooc2", "1"),
                    ("courseid", course.course_id.as_str()),
                ])
                .timeout(Duration::from_secs(20))
                .send()
            else {
                return Ok(None);
            };
            let html = resp.text().unwrap_or_default();
            if html.contains("answerwqbid") {
                return Ok(Some((false, 0.0, 0, 0)));
            }
            if html.contains("正确答案") && html.contains("我的答案") {
                let detail = parse_work_record_detail(&html);
                if detail.is_empty() {
                    return Ok(None);
                }
                self.harvest_work_detail_to_bank(&detail);
                let (all_c, unk, wrong) = evaluate_work_detail(&detail);
                static RE_SC: OnceLock<Regex> = OnceLock::new();
                let re_sc = RE_SC.get_or_init(|| Regex::new(r"本次成绩<i>([\d.]+)</i>分").unwrap());
                let score = re_sc
                    .captures(&html)
                    .and_then(|c| c[1].parse::<f64>().ok())
                    .unwrap_or(0.0);
                return Ok(Some((all_c, score, unk, wrong)));
            }
            return Ok(None);
        }

        let (latest_times, latest_score) = records
            .iter()
            .copied()
            .max_by_key(|(t, _)| *t)
            .unwrap_or((0, 0.0));
        let det_url = format!("{}/mooc-ans/work/record-detail", self.endpoints.mooc1_base);
        let times_s = latest_times.to_string();
        let Ok(resp) = client
            .get(&det_url)
            .query(&[
                ("courseId", course.course_id.as_str()),
                ("classId", course.clazz_id.as_str()),
                ("workId", work_id.as_str()),
                ("workAnswerId", work_answer_id.as_str()),
                ("times", times_s.as_str()),
                ("cpi", cpi),
                ("ut", "s"),
                ("isdisplaytable", "0"),
                ("firstHeader", "2"),
                ("isWork", "false"),
                ("workSystem", "0"),
                ("api", "1"),
                ("archive", "false"),
                ("mooc2", "1"),
            ])
            .timeout(Duration::from_secs(20))
            .send()
        else {
            return Ok(None);
        };
        let detail = parse_work_record_detail(&resp.text().unwrap_or_default());
        if detail.is_empty() {
            return Ok(None);
        }
        self.harvest_work_detail_to_bank(&detail);
        let (all_c, unk, wrong) = evaluate_work_detail(&detail);
        Ok(Some((all_c, latest_score, unk, wrong)))
    }

    fn harvest_work_detail_to_bank(&self, detail: &[crate::decode::WorkRecordDetail]) {
        if detail.is_empty() || !self.opts.auto_harvest_bank {
            return;
        }
        let dir = resolve_bank_dir(&self.opts.bank_dir, &self.opts.project_root, false);
        let store = BankStore::new(dir, None);
        let items: Vec<WorkYipiyueItem> = detail
            .iter()
            .map(|d| WorkYipiyueItem {
                id: d.id.clone(),
                title: d.title.clone(),
                type_label: d.type_label.clone(),
                correct_answer: d.correct_answer.clone(),
                answer_texts: Vec::new(),
                parse_ok: d.parse_ok,
            })
            .collect();
        let _ = store.harvest_work_detail(&items, false, true);
    }

    pub fn send_monitor_heartbeat(&self, course: &CourseInfo, point_id: &str) {
        let version = get_timestamp();
        let mut rng = rand::thread_rng();
        let cb_hi: u64 = rng.gen_range(100_000_000_000..=999_999_999_999);
        let cb_lo: u64 = rng.gen_range(100_000_000..=999_999_999);
        let callback = format!("jsonp{cb_hi}{cb_lo}");
        let course_enc = self
            .course_enc_cache
            .lock()
            .unwrap()
            .get(&(course.course_id.clone(), course.clazz_id.clone()))
            .cloned()
            .unwrap_or_default();
        let enc_part = if course_enc.is_empty() {
            String::new()
        } else {
            format!("&enc={course_enc}")
        };
        let referer_url = format!(
            "https://mooc1.chaoxing.com/mycourse/studentstudy?chapterId={}&courseId={}&clazzid={}&cpi={}{}&mooc2=1",
            point_id, course.course_id, course.clazz_id, course.cpi, enc_part
        );
        let url = format!("{}/api/monitor", self.endpoints.detect_base);
        let Ok(client) = self.session.get_client_for_url(&url) else {
            return;
        };
        let fid = self.get_fid();
        let ts = get_timestamp();
        let _ = client
            .get(&url)
            .query(&[
                ("version", version.as_str()),
                ("refer", "http://i.mooc.chaoxing.com"),
                ("from", ""),
                ("fid", fid.as_str()),
                ("jsoncallback", callback.as_str()),
                ("t", ts.as_str()),
            ])
            .header(REFERER, referer_url)
            .timeout(Duration::from_secs(5))
            .send();
    }

    pub fn study_emptypage(&self, course: &CourseInfo, point: &CoursePointItem) -> StudyResult {
        if self.access_chapter_for_count(course, point).is_some() {
            logger().info(&format!("空页面任务完成 -> {}", point.title));
            StudyResult::Success
        } else {
            logger().error(&format!("空页面任务失败 -> {}", point.title));
            StudyResult::Error
        }
    }

    pub fn access_chapter_for_count(
        &self,
        course: &CourseInfo,
        point: &CoursePointItem,
    ) -> Option<String> {
        let url = format!(
            "{}/mooc-ans/mycourse/studentstudyAjax",
            self.endpoints.mooc1_base
        );
        let client = self.session.get_client_for_url(&url).ok()?;
        let resp = client
            .get(&url)
            .query(&[
                ("courseId", course.course_id.as_str()),
                ("clazzid", course.clazz_id.as_str()),
                ("chapterId", point.id.as_str()),
                ("cpi", course.cpi.as_str()),
                ("verificationcode", ""),
                ("mooc2", "1"),
                ("microTopicId", "0"),
                ("editorPreview", "0"),
            ])
            .timeout(Duration::from_secs(8))
            .send()
            .ok()?;
        if resp.status().as_u16() == 200 {
            resp.text().ok()
        } else {
            None
        }
    }

    pub fn extract_and_send_setlog(&self, html_text: &str) {
        static RE_SETLOG: OnceLock<Regex> = OnceLock::new();
        let re = RE_SETLOG.get_or_init(|| {
            Regex::new(r#"<script[^>]+src="(https?://[^"]+/log/setlog[^"]+)""#).unwrap()
        });
        let Some(cap) = re.captures(html_text) else {
            return;
        };
        let url = &cap[1];
        if let Ok(client) = self.session.get_client_for_url(url) {
            let _ = client.get(url).timeout(Duration::from_secs(5)).send();
        }
    }

    pub fn increase_chapter_learning_count(
        &self,
        course: &CourseInfo,
        points: &[CoursePointItem],
        target_count: i64,
    ) -> CxResult<StudyResult> {
        if points.is_empty() {
            return Ok(StudyResult::Success);
        }
        let mut total = 0i64;
        let mut consecutive_failures = 0usize;
        while total < target_count {
            for point in points {
                if total >= target_count {
                    break;
                }
                self.rate_limiter.limit_rate(
                    true,
                    0.0,
                    0.2,
                    self.opts.timing_scale,
                    &self.cancel,
                )?;
                let Some(html) = self.access_chapter_for_count(course, point) else {
                    consecutive_failures += 1;
                    if consecutive_failures >= 10 {
                        return Ok(StudyResult::Error);
                    }
                    continue;
                };
                consecutive_failures = 0;
                self.extract_and_send_setlog(&html);
                self.send_monitor_heartbeat(course, &point.id);
                self.cancel.wait_or_cancel(Duration::from_secs_f64(
                    30.0 * self.opts.timing_scale.max(0.0),
                ))?;
                self.send_monitor_heartbeat(course, &point.id);
                total += 1;
            }
        }
        Ok(StudyResult::Success)
    }

    pub fn increase_learning_count_for_course(
        &self,
        course: &CourseInfo,
        target_count: i64,
    ) -> CxResult<bool> {
        let pt_list = self.get_course_point(&course.course_id, &course.clazz_id, &course.cpi)?;
        if pt_list.points.is_empty() {
            return Ok(true);
        }
        let res = self.increase_chapter_learning_count(course, &pt_list.points, target_count)?;
        Ok(res.is_success())
    }
}

fn evaluate_work_detail(detail: &[crate::decode::WorkRecordDetail]) -> (bool, usize, usize) {
    let mut all_correct = true;
    let mut unknown = 0usize;
    let mut wrong = 0usize;
    for q in detail {
        if !q.parse_ok {
            unknown += 1;
            all_correct = false;
            continue;
        }
        if normalize_answer_text(Some(&q.my_answer))
            != normalize_answer_text(Some(&q.correct_answer))
        {
            all_correct = false;
            wrong += 1;
        }
    }
    (all_correct, unknown, wrong)
}

/// Ensures `BTreeMap` stays in use if needed for future extensions.
#[allow(dead_code)]
fn _keep_btreemap(_: BTreeMap<String, String>) {}
