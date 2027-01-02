use std::collections::HashMap;
use std::fs;
use std::path::Path;

use regex::Regex;

use crate::error::{CxError, CxResult};

pub const AES_KEY: &str = "u2oh6Vu^HWe4_AES";
pub const COOKIES_PATH: &str = "cookies.txt";
pub const DEFAULT_UA: &str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0";
pub const DEFAULT_SEC_CH_UA: &str =
    r#""Chromium";v="134", "Not:A-Brand";v="24", "Microsoft Edge";v="134""#;
pub const DEFAULT_SEC_CH_UA_MOBILE: &str = "?0";
pub const DEFAULT_SEC_CH_UA_PLATFORM: &str = r#""Windows""#;
pub const DEFAULT_ACCEPT_LANGUAGE: &str = "zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6";
pub const VIDEO_REFERER: &str =
    "https://mooc1.chaoxing.com/ananas/modules/video/index.html?v=2025-0725-1842";
pub const AUDIO_REFERER: &str =
    "https://mooc1.chaoxing.com/ananas/modules/audio/index_new.html?v=2025-0725-1842";
pub const THRESHOLD: u64 = 1;

pub fn str_to_bool(raw: &str) -> bool {
    matches!(
        raw.trim().to_ascii_lowercase().as_str(),
        "1" | "true" | "yes" | "y" | "on"
    )
}

pub fn split_course_list(raw: &str) -> Vec<String> {
    let re = Regex::new(r"[,，;；\s]+").expect("valid regex");
    re.split(raw)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .collect()
}

/// Minimal INI parser matching Python `ConfigParser(interpolation=None)` with UTF-8 BOM support.
/// Keys inside a section are lowercased just like Python ConfigParser.
pub fn parse_ini_str(content: &str) -> HashMap<String, HashMap<String, String>> {
    let text = content.strip_prefix('\u{feff}').unwrap_or(content);
    let mut sections: HashMap<String, HashMap<String, String>> = HashMap::new();
    let mut current_section: Option<String> = None;

    for raw_line in text.lines() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with(';') || line.starts_with('#') {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') && line.len() >= 2 {
            let sec = line[1..line.len() - 1].trim().to_string();
            sections.entry(sec.clone()).or_default();
            current_section = Some(sec);
            continue;
        }
        if let Some(sec) = current_section.as_ref() {
            // Support '=' or ':' delimiter (prefer first occurrence, matching ConfigParser)
            let sep_idx = line.find('=').or_else(|| line.find(':'));
            if let Some(idx) = sep_idx {
                let key = line[..idx].trim().to_ascii_lowercase();
                let val = line[idx + 1..].trim().to_string();
                if !key.is_empty() {
                    if let Some(map) = sections.get_mut(sec) {
                        map.insert(key, val);
                    }
                }
            }
        }
    }
    sections
}

pub fn parse_ini_file(path: &Path) -> CxResult<HashMap<String, HashMap<String, String>>> {
    let raw = fs::read_to_string(path)?;
    Ok(parse_ini_str(&raw))
}

#[derive(Debug, Clone, PartialEq)]
pub struct CommonConfig {
    pub use_cookies: bool,
    pub course_list: Option<Vec<String>>,
    pub speed: f64,
    pub jobs: usize,
    pub use_env_proxy: bool,
    pub proxy_url: String,
    pub profile: String,
    pub device_isolation: bool,
    pub check_exit_ip: bool,
    pub file_log: bool,
    pub browser_channel: String,
    pub skip_completed_courses: bool,
    pub video_mode: String,
    pub browser_headless: bool,
    pub auto_sequential_unlock: bool,
    pub face_auto_capture: bool,
    pub fast_skip_probe: bool,
    pub doc_read_delay: f64,
    pub special_read_seconds: i64,
    pub work_delay_per_question: f64,
    pub course_switch_delay: f64,
    pub notopen_action: String,
    pub retry_interval: f64,
    pub auto_sign: bool,
    pub work_redo_enabled: bool,
    pub work_max_retries: i64,
    pub add_learning_count: bool,
    pub target_count: i64,
    pub remedy_rounds: i64,
    /// True if plaintext `username` or `password` was found in `config.ini` and stripped.
    pub stripped_plaintext_creds: bool,
}

impl Default for CommonConfig {
    fn default() -> Self {
        Self {
            use_cookies: false,
            course_list: None,
            speed: 1.0,
            jobs: 4,
            use_env_proxy: false,
            proxy_url: String::new(),
            profile: String::new(),
            device_isolation: true,
            check_exit_ip: true,
            file_log: true,
            browser_channel: "chrome".to_string(),
            skip_completed_courses: true,
            video_mode: "protocol".to_string(),
            browser_headless: true,
            auto_sequential_unlock: true,
            face_auto_capture: false,
            fast_skip_probe: false,
            doc_read_delay: 18.0,
            special_read_seconds: 60,
            work_delay_per_question: 4.0,
            course_switch_delay: 5.0,
            notopen_action: "retry".to_string(),
            retry_interval: 1.0,
            auto_sign: false,
            work_redo_enabled: false,
            work_max_retries: 3,
            add_learning_count: false,
            target_count: 100,
            remedy_rounds: 2,
            stripped_plaintext_creds: false,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct TikuConfig {
    pub provider: String,
    pub submit: bool,
    pub bank_dir: String,
    pub local_bank: String,
    pub auto_harvest_bank: bool,
    pub cover_rate: f64,
    pub submit_low_cover: bool,
    pub delay: f64,
    pub true_list: Vec<String>,
    pub false_list: Vec<String>,
}

impl Default for TikuConfig {
    fn default() -> Self {
        Self {
            provider: String::new(),
            submit: false,
            bank_dir: String::new(),
            local_bank: String::new(),
            auto_harvest_bank: false,
            cover_rate: 0.8,
            submit_low_cover: false,
            delay: 0.0,
            true_list: vec!["正确", "对", "√", "是"]
                .into_iter()
                .map(String::from)
                .collect(),
            false_list: vec!["错误", "错", "×", "否", "不对", "不正确"]
                .into_iter()
                .map(String::from)
                .collect(),
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct ExamConfig {
    pub enabled: bool,
    pub auto_submit: bool,
    pub allow_retake: bool,
    pub min_cover_rate: f64,
    pub pause_on_low_cover: bool,
    pub auto_harvest_bank: bool,
    pub bank_dir: String,
    pub fill_missing: bool,
    pub auto_retake: bool,
    pub retake_max_times: i64,
    pub retake_pass_score: f64,
    pub headless: bool,
    pub browser_channel: String,
    pub captcha_ncc_threshold: f64,
    pub captcha_max_attempts: i64,
    pub captcha_api_url: String,
    pub exam_min_seconds: f64,
    pub face_auto_capture: bool,
    pub bank: String,
}

impl Default for ExamConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            auto_submit: true,
            allow_retake: false,
            min_cover_rate: 0.5,
            pause_on_low_cover: false,
            auto_harvest_bank: false,
            bank_dir: String::new(),
            fill_missing: true,
            auto_retake: true,
            retake_max_times: 1,
            retake_pass_score: 60.0,
            headless: true,
            browser_channel: "chrome".to_string(),
            captcha_ncc_threshold: 0.75,
            captcha_max_attempts: 9,
            captcha_api_url: String::new(),
            exam_min_seconds: 0.0,
            face_auto_capture: true,
            bank: String::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Default)]
pub struct LoadedConfig {
    pub common: CommonConfig,
    pub tiku: TikuConfig,
    pub exam: ExamConfig,
}

/// Strictly mirrors `main.py::load_config_from_file` + `load_exam_config`.
pub fn load_config_from_str(content: &str) -> CxResult<LoadedConfig> {
    let sections = parse_ini_str(content);
    let mut out = LoadedConfig::default();

    if let Some(sec) = sections.get("common") {
        let mut c = CommonConfig::default();
        if let Some(v) = sec.get("course_list") {
            let trimmed = v.trim();
            if !trimmed.is_empty() {
                c.course_list = Some(split_course_list(trimmed));
            }
        }
        if let Some(v) = sec.get("speed") {
            c.speed = v
                .parse::<f64>()
                .map_err(|e| CxError::ConfigError(format!("invalid speed '{v}': {e}")))?;
        }
        if let Some(v) = sec.get("jobs") {
            let parsed = v
                .parse::<isize>()
                .map_err(|e| CxError::ConfigError(format!("invalid jobs '{v}': {e}")))?;
            if parsed < 1 {
                return Err(CxError::ConfigError("jobs 必须为正整数".to_string()));
            }
            c.jobs = parsed as usize;
        }
        if let Some(v) = sec.get("notopen_action") {
            c.notopen_action = v.trim().to_string();
        }
        if let Some(v) = sec.get("retry_interval") {
            c.retry_interval = v
                .parse::<f64>()
                .map_err(|e| CxError::ConfigError(format!("invalid retry_interval '{v}': {e}")))?;
        }
        if let Some(v) = sec.get("work_max_retries") {
            c.work_max_retries = v.parse::<i64>().unwrap_or(3);
        }
        if let Some(v) = sec.get("work_redo_enabled") {
            c.work_redo_enabled = str_to_bool(v);
        }
        if let Some(v) = sec.get("use_cookies") {
            c.use_cookies = str_to_bool(v);
        }
        if let Some(v) = sec.get("auto_sign") {
            c.auto_sign = str_to_bool(v);
        }
        if let Some(v) = sec.get("add_learning_count") {
            c.add_learning_count = str_to_bool(v);
        }
        if let Some(v) = sec.get("target_count") {
            c.target_count = v
                .parse::<i64>()
                .map_err(|e| CxError::ConfigError(format!("invalid target_count '{v}': {e}")))?;
        }
        if let Some(v) = sec.get("remedy_rounds") {
            c.remedy_rounds = v.parse::<i64>().unwrap_or(2);
        }

        // Plaintext credentials in config.ini MUST be ignored & flagged.
        let has_u = sec.get("username").map(|s| !s.trim().is_empty()).unwrap_or(false);
        let has_p = sec.get("password").map(|s| !s.trim().is_empty()).unwrap_or(false);
        c.stripped_plaintext_creds = has_u || has_p;

        if let Some(v) = sec.get("use_env_proxy") {
            c.use_env_proxy = str_to_bool(v);
        }
        if let Some(v) = sec.get("skip_completed_courses") {
            c.skip_completed_courses = str_to_bool(v);
        }
        if let Some(v) = sec.get("face_auto_capture") {
            c.face_auto_capture = str_to_bool(v);
        }
        if let Some(v) = sec.get("fast_skip_probe") {
            c.fast_skip_probe = str_to_bool(v);
        }
        if let Some(v) = sec.get("device_isolation") {
            c.device_isolation = str_to_bool(v);
        }
        if let Some(v) = sec.get("check_exit_ip") {
            c.check_exit_ip = str_to_bool(v);
        }
        if let Some(v) = sec.get("file_log") {
            c.file_log = str_to_bool(v);
        }
        if let Some(v) = sec.get("browser_headless") {
            c.browser_headless = str_to_bool(v);
        }
        if let Some(v) = sec.get("auto_sequential_unlock") {
            c.auto_sequential_unlock = str_to_bool(v);
        }

        if let Some(v) = sec.get("work_delay_per_question") {
            c.work_delay_per_question = v.parse::<f64>().unwrap_or(0.0).max(0.0);
        }
        if let Some(v) = sec.get("course_switch_delay") {
            c.course_switch_delay = v.parse::<f64>().unwrap_or(0.0).max(0.0);
        }
        if let Some(v) = sec.get("doc_read_delay") {
            c.doc_read_delay = v.parse::<f64>().unwrap_or(0.0).max(0.0);
        }
        if let Some(v) = sec.get("special_read_seconds") {
            c.special_read_seconds = v.parse::<i64>().unwrap_or(60).max(10);
        }

        if let Some(v) = sec.get("video_mode") {
            c.video_mode = v.trim().to_ascii_lowercase();
        }
        if let Some(v) = sec.get("proxy_url") {
            c.proxy_url = v.trim().to_string();
        }
        if let Some(v) = sec.get("profile") {
            c.profile = v.trim().to_string();
        }
        if let Some(v) = sec.get("browser_channel") {
            c.browser_channel = v.trim().to_string();
        }
        out.common = c;
    }

    if let Some(sec) = sections.get("tiku") {
        let mut t = TikuConfig::default();
        if let Some(v) = sec.get("provider") {
            t.provider = v.trim().to_string();
        }
        if let Some(v) = sec.get("submit") {
            t.submit = str_to_bool(v);
        }
        if let Some(v) = sec.get("bank_dir") {
            t.bank_dir = v.trim().to_string();
            if !t.bank_dir.is_empty() {
                out.exam.bank_dir = t.bank_dir.clone();
            }
        }
        if let Some(v) = sec.get("local_bank") {
            t.local_bank = v.trim().to_string();
        }
        if let Some(v) = sec.get("auto_harvest_bank") {
            t.auto_harvest_bank = str_to_bool(v);
            out.exam.auto_harvest_bank = t.auto_harvest_bank;
        }
        if let Some(v) = sec.get("cover_rate") {
            t.cover_rate = v.parse::<f64>().unwrap_or(0.8);
        }
        if let Some(v) = sec.get("submit_low_cover") {
            t.submit_low_cover = str_to_bool(v);
        }
        if let Some(v) = sec.get("delay") {
            t.delay = v.parse::<f64>().unwrap_or(0.0);
        }
        if let Some(v) = sec.get("true_list") {
            t.true_list = v
                .split(',')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned)
                .collect();
        }
        if let Some(v) = sec.get("false_list") {
            t.false_list = v
                .split(',')
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned)
                .collect();
        }
        out.tiku = t;
    }

    if let Some(sec) = sections.get("exam") {
        let e = &mut out.exam;
        if let Some(v) = sec.get("enabled") {
            e.enabled = str_to_bool(v);
        }
        if let Some(v) = sec.get("auto_submit") {
            e.auto_submit = str_to_bool(v);
        }
        if let Some(v) = sec.get("allow_retake") {
            e.allow_retake = str_to_bool(v);
        }
        if let Some(v) = sec.get("headless") {
            e.headless = str_to_bool(v);
        }
        if let Some(v) = sec.get("fill_missing") {
            e.fill_missing = str_to_bool(v);
        }
        if let Some(v) = sec.get("auto_retake") {
            e.auto_retake = str_to_bool(v);
        }
        if let Some(v) = sec.get("face_auto_capture") {
            e.face_auto_capture = str_to_bool(v);
        }
        if let Some(v) = sec.get("pause_on_low_cover") {
            e.pause_on_low_cover = str_to_bool(v);
        }
        if let Some(v) = sec.get("auto_harvest_bank") {
            e.auto_harvest_bank = str_to_bool(v);
        }
        if let Some(v) = sec.get("min_cover_rate") {
            if let Ok(val) = v.parse::<f64>() {
                e.min_cover_rate = val;
            }
        }
        if let Some(v) = sec.get("captcha_ncc_threshold") {
            if let Ok(val) = v.parse::<f64>() {
                e.captcha_ncc_threshold = val;
            }
        }
        if let Some(v) = sec.get("retake_pass_score") {
            if let Ok(val) = v.parse::<f64>() {
                e.retake_pass_score = val;
            }
        }
        if let Some(v) = sec.get("exam_min_seconds") {
            if let Ok(val) = v.parse::<f64>() {
                e.exam_min_seconds = val;
            }
        }
        if let Some(v) = sec.get("captcha_max_attempts") {
            if let Ok(val) = v.parse::<i64>() {
                e.captcha_max_attempts = val;
            }
        }
        if let Some(v) = sec.get("retake_max_times") {
            if let Ok(val) = v.parse::<i64>() {
                e.retake_max_times = val;
            }
        }
        if let Some(v) = sec.get("browser_channel") {
            if !v.trim().is_empty() {
                e.browser_channel = v.trim().to_string();
            }
        }
        if let Some(v) = sec.get("bank") {
            if !v.trim().is_empty() {
                e.bank = v.trim().to_string();
            }
        }
        if let Some(v) = sec.get("bank_dir") {
            if !v.trim().is_empty() {
                e.bank_dir = v.trim().to_string();
            }
        }
        if let Some(v) = sec.get("captcha_api_url") {
            if !v.trim().is_empty() {
                e.captcha_api_url = v.trim().to_string();
            }
        }
    }

    Ok(out)
}

pub fn load_config_file(path: &Path) -> CxResult<LoadedConfig> {
    let content = fs::read_to_string(path)?;
    load_config_from_str(&content)
}
