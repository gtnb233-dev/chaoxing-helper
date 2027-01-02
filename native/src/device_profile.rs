use std::collections::{BTreeMap, HashMap};
use std::env;
use std::fs::{self, File, OpenOptions};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use chrono::{Days, Local};
use rand::rngs::StdRng;
use rand::{Rng, SeedableRng};
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

use crate::direct_net::DirectNetManager;
use crate::error::{CxError, CxResult};

struct BrowserPreset {
    channel: &'static str,
    ua: &'static str,
    sec_ch_ua: &'static str,
}

const BROWSER_PROFILES: &[BrowserPreset] = &[
    BrowserPreset {
        channel: "msedge",
        ua: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36 Edg/134.0.0.0",
        sec_ch_ua: r#""Chromium";v="134", "Not:A-Brand";v="24", "Microsoft Edge";v="134""#,
    },
    BrowserPreset {
        channel: "msedge",
        ua: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 Edg/135.0.0.0",
        sec_ch_ua: r#""Chromium";v="135", "Not-A.Brand";v="8", "Microsoft Edge";v="135""#,
    },
    BrowserPreset {
        channel: "msedge",
        ua: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36 Edg/136.0.0.0",
        sec_ch_ua: r#""Chromium";v="136", "Microsoft Edge";v="136", "Not.A/Brand";v="99""#,
    },
    BrowserPreset {
        channel: "chrome",
        ua: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36",
        sec_ch_ua: r#""Chromium";v="134", "Not:A-Brand";v="24", "Google Chrome";v="134""#,
    },
    BrowserPreset {
        channel: "chrome",
        ua: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36",
        sec_ch_ua: r#""Google Chrome";v="135", "Not-A.Brand";v="8", "Chromium";v="135""#,
    },
    BrowserPreset {
        channel: "chrome",
        ua: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
        sec_ch_ua: r#""Chromium";v="136", "Google Chrome";v="136", "Not.A/Brand";v="99""#,
    },
];

const SCREEN_PRESETS: &[(i32, i32, i32, i32, i32)] = &[
    (1920, 1080, 1040, 1440, 860),
    (1920, 1080, 1032, 1366, 820),
    (1536, 864, 824, 1360, 780),
    (1600, 900, 860, 1400, 810),
    (1440, 900, 860, 1320, 800),
    (2560, 1440, 1392, 1536, 900),
];

const WEBGL_PRESETS: &[(&str, &str)] = &[
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) UHD Graphics 630 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (Intel)", "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (NVIDIA)", "ANGLE (NVIDIA, NVIDIA GeForce RTX 4060 Laptop GPU Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon(TM) Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)"),
    ("Google Inc. (AMD)", "ANGLE (AMD, AMD Radeon RX 6600 Direct3D11 vs_5_0 ps_5_0, D3D11)"),
];

const HW_CONCURRENCY_POOL: &[i32] = &[4, 6, 8, 12, 16];
const DEVICE_MEMORY_POOL: &[i32] = &[8, 16];

/// Mirrors `api/device_profile.py::mask_account_label`.
pub fn mask_account_label(username: &str) -> String {
    let s = username.trim();
    let chars: Vec<char> = s.chars().collect();
    if chars.len() >= 7 {
        let head: String = chars[..3].iter().collect();
        let tail: String = chars[chars.len() - 4..].iter().collect();
        format!("{head}****{tail}")
    } else if chars.len() >= 3 {
        format!("{}***{}", chars[0], chars[chars.len() - 1])
    } else {
        "default".to_string()
    }
}

/// Mirrors `api/device_profile.py::account_profile_id`.
pub fn account_profile_id(identifier: &str) -> String {
    let raw = identifier.trim();
    if raw.is_empty() {
        return "default".to_string();
    }
    let re = Regex::new(r"^[A-Za-z][A-Za-z0-9_-]{1,31}$").expect("valid regex");
    if re.is_match(raw) {
        return raw.to_ascii_lowercase();
    }
    let mut hasher = Sha256::new();
    hasher.update(format!("cx-device-v1:{raw}").as_bytes());
    let digest = hex::encode(hasher.finalize());
    format!("u_{}", &digest[..12])
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DeviceProfile {
    #[serde(default = "default_profile_id")]
    pub profile_id: String,
    #[serde(default)]
    pub label: String,
    #[serde(default = "default_channel")]
    pub browser_channel: String,
    #[serde(default)]
    pub user_agent: String,
    #[serde(default)]
    pub sec_ch_ua: String,
    #[serde(default = "default_platform")]
    pub sec_ch_ua_platform: String,
    #[serde(default = "default_lang")]
    pub accept_language: String,
    #[serde(default = "default_screen_w")]
    pub screen_width: i32,
    #[serde(default = "default_screen_h")]
    pub screen_height: i32,
    #[serde(default = "default_avail_h")]
    pub avail_height: i32,
    #[serde(default = "default_vp_w")]
    pub viewport_width: i32,
    #[serde(default = "default_vp_h")]
    pub viewport_height: i32,
    #[serde(default = "default_hw")]
    pub hardware_concurrency: i32,
    #[serde(default = "default_mem")]
    pub device_memory: i32,
    #[serde(default = "default_wg_vendor")]
    pub webgl_vendor: String,
    #[serde(default = "default_wg_renderer")]
    pub webgl_renderer: String,
    #[serde(default = "default_canvas_seed")]
    pub canvas_seed: i32,
    #[serde(default = "default_audio_seed")]
    pub audio_seed: i32,
    #[serde(default = "default_proxy_mode")]
    pub proxy_mode: String,
    #[serde(default)]
    pub proxy_url: String,
    #[serde(default)]
    pub browser_data_dir: String,
    #[serde(default)]
    pub created_at: String,
    #[serde(default)]
    pub notes: String,
    #[serde(default)]
    pub extra: serde_json::Map<String, Value>,
}

fn default_profile_id() -> String {
    "default".to_string()
}
fn default_channel() -> String {
    "msedge".to_string()
}
fn default_platform() -> String {
    r#""Windows""#.to_string()
}
fn default_lang() -> String {
    "zh-CN,zh;q=0.9,en;q=0.8".to_string()
}
fn default_screen_w() -> i32 {
    1920
}
fn default_screen_h() -> i32 {
    1080
}
fn default_avail_h() -> i32 {
    1040
}
fn default_vp_w() -> i32 {
    1366
}
fn default_vp_h() -> i32 {
    820
}
fn default_hw() -> i32 {
    8
}
fn default_mem() -> i32 {
    8
}
fn default_wg_vendor() -> String {
    "Google Inc. (Intel)".to_string()
}
fn default_wg_renderer() -> String {
    "ANGLE (Intel, Intel(R) Iris(R) Xe Graphics Direct3D11 vs_5_0 ps_5_0, D3D11)".to_string()
}
fn default_canvas_seed() -> i32 {
    17
}
fn default_audio_seed() -> i32 {
    31
}
fn default_proxy_mode() -> String {
    "direct".to_string()
}

impl DeviceProfile {
    pub fn http_headers(&self) -> BTreeMap<String, String> {
        let mut h = BTreeMap::new();
        h.insert("User-Agent".to_string(), self.user_agent.clone());
        h.insert("sec-ch-ua".to_string(), self.sec_ch_ua.clone());
        h.insert("sec-ch-ua-mobile".to_string(), "?0".to_string());
        h.insert(
            "sec-ch-ua-platform".to_string(),
            self.sec_ch_ua_platform.clone(),
        );
        h.insert("Accept-Language".to_string(), self.accept_language.clone());
        h
    }

    pub fn proxy_settings(&self) -> (bool, String) {
        let mode = self.proxy_mode.trim().to_ascii_lowercase();
        let url = self.proxy_url.trim().to_string();
        if mode == "custom" && !url.is_empty() {
            (false, url)
        } else if mode == "env" {
            (true, String::new())
        } else {
            (false, String::new())
        }
    }
}

pub fn generate_device_profile(
    identifier: &str,
    label: &str,
    preferred_channel: &str,
    proxy_mode: &str,
    proxy_url: &str,
    profiles_dir: Option<&Path>,
    randomize: bool,
) -> DeviceProfile {
    let pid = account_profile_id(identifier);
    let mut rng: StdRng = if randomize {
        StdRng::from_entropy()
    } else {
        let mut hasher = Sha256::new();
        hasher.update(format!("device-seed:{pid}").as_bytes());
        let digest = hasher.finalize();
        let mut seed = [0u8; 32];
        seed.copy_from_slice(&digest[..32]);
        StdRng::from_seed(seed)
    };

    let ch = preferred_channel.trim().to_ascii_lowercase();
    let pool: Vec<&BrowserPreset> = if ch == "msedge" || ch == "chrome" {
        let filtered: Vec<&BrowserPreset> = BROWSER_PROFILES
            .iter()
            .filter(|p| p.channel == ch)
            .collect();
        if filtered.is_empty() {
            BROWSER_PROFILES.iter().collect()
        } else {
            filtered
        }
    } else {
        BROWSER_PROFILES.iter().collect()
    };

    let bp = pool[rng.gen_range(0..pool.len())];
    let sc = SCREEN_PRESETS[rng.gen_range(0..SCREEN_PRESETS.len())];
    let (wg_vendor, wg_renderer) = WEBGL_PRESETS[rng.gen_range(0..WEBGL_PRESETS.len())];
    let hw = HW_CONCURRENCY_POOL[rng.gen_range(0..HW_CONCURRENCY_POOL.len())];
    let mem = DEVICE_MEMORY_POOL[rng.gen_range(0..DEVICE_MEMORY_POOL.len())];

    let browser_data_dir = profiles_dir
        .map(|d| d.join(&pid).join("browser_data").to_string_lossy().into_owned())
        .unwrap_or_default();

    DeviceProfile {
        profile_id: pid,
        label: if label.is_empty() {
            mask_account_label(identifier)
        } else {
            label.to_string()
        },
        browser_channel: bp.channel.to_string(),
        user_agent: bp.ua.to_string(),
        sec_ch_ua: bp.sec_ch_ua.to_string(),
        sec_ch_ua_platform: default_platform(),
        accept_language: default_lang(),
        screen_width: sc.0,
        screen_height: sc.1,
        avail_height: sc.2,
        viewport_width: sc.3,
        viewport_height: sc.4,
        hardware_concurrency: hw,
        device_memory: mem,
        webgl_vendor: wg_vendor.to_string(),
        webgl_renderer: wg_renderer.to_string(),
        canvas_seed: rng.gen_range(1..=250),
        audio_seed: rng.gen_range(1..=250),
        proxy_mode: if proxy_mode.trim().is_empty() {
            "direct".to_string()
        } else {
            proxy_mode.trim().to_ascii_lowercase()
        },
        proxy_url: proxy_url.trim().to_string(),
        browser_data_dir,
        created_at: Local::now().format("%Y-%m-%dT%H:%M:%S").to_string(),
        notes: String::new(),
        extra: serde_json::Map::new(),
    }
}

pub fn atomic_write_json<T: Serialize>(path: &Path, data: &T) -> CxResult<()> {
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let stamp = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    let fname = path
        .file_name()
        .and_then(|s| s.to_str())
        .unwrap_or("data.json");
    let tmp = path.with_file_name(format!("{fname}.{}.{stamp}.tmp", std::process::id()));
    let content = serde_json::to_string_pretty(data)
        .map_err(|e| CxError::ConfigError(format!("JSON 序列化失败: {e}")))?;

    let write_res = (|| -> std::io::Result<()> {
        let mut f = File::create(&tmp)?;
        f.write_all(content.as_bytes())?;
        f.sync_all()?;
        Ok(())
    })();
    if let Err(e) = write_res {
        let _ = fs::remove_file(&tmp);
        return Err(CxError::Io(e));
    }

    for attempt in 0..5 {
        match fs::rename(&tmp, path) {
            Ok(()) => return Ok(()),
            Err(_) if attempt < 4 => {
                // Retry replacement without ever unlinking the last good file.
                thread::sleep(Duration::from_millis(40 * (attempt + 1)));
            }
            Err(e) => {
                let _ = fs::remove_file(&tmp);
                return Err(CxError::Io(e));
            }
        }
    }
    Ok(())
}

pub struct ProfileManager {
    pub profiles_dir: PathBuf,
}

impl ProfileManager {
    pub fn new(profiles_dir: Option<&Path>, project_root: &Path) -> Self {
        let dir = if let Some(d) = profiles_dir {
            d.to_path_buf()
        } else if let Ok(env_d) = env::var("CHAOXING_PROFILES_DIR") {
            let trimmed = env_d.trim();
            if !trimmed.is_empty() {
                PathBuf::from(trimmed)
            } else {
                project_root.join("profiles")
            }
        } else {
            project_root.join("profiles")
        };
        Self { profiles_dir: dir }
    }

    pub fn profile_path(&self, profile_id: &str) -> PathBuf {
        self.profiles_dir.join(format!("{profile_id}.json"))
    }

    pub fn load_existing(&self, profile_id: &str) -> Option<DeviceProfile> {
        let path = self.profile_path(profile_id);
        let raw = fs::read_to_string(&path).ok()?;
        let mut prof: DeviceProfile = serde_json::from_str(&raw).ok()?;
        if prof.profile_id.is_empty() {
            prof.profile_id = profile_id.to_string();
        }
        Some(prof)
    }

    pub fn get_or_create(
        &self,
        identifier: &str,
        label: &str,
        preferred_channel: &str,
        proxy_mode: Option<&str>,
        proxy_url: Option<&str>,
        persist: bool,
    ) -> CxResult<DeviceProfile> {
        let pid = account_profile_id(identifier);
        if let Some(mut prof) = self.load_existing(&pid) {
            let mut changed = false;
            if let Some(pm) = proxy_mode {
                let norm = pm.trim().to_ascii_lowercase();
                if prof.proxy_mode != norm {
                    prof.proxy_mode = norm;
                    changed = true;
                }
            }
            if let Some(pu) = proxy_url {
                let norm = pu.trim().to_string();
                if prof.proxy_url != norm {
                    prof.proxy_url = norm;
                    changed = true;
                }
            }
            if prof.browser_data_dir.is_empty() {
                prof.browser_data_dir = self
                    .profiles_dir
                    .join(&pid)
                    .join("browser_data")
                    .to_string_lossy()
                    .into_owned();
                changed = true;
            }
            if changed && persist {
                self.save(&prof)?;
            }
            return Ok(prof);
        }

        let prof = generate_device_profile(
            identifier,
            label,
            preferred_channel,
            proxy_mode.unwrap_or("direct"),
            proxy_url.unwrap_or(""),
            Some(&self.profiles_dir),
            false,
        );
        if persist {
            self.save(&prof)?;
        }
        Ok(prof)
    }

    pub fn save(&self, profile: &DeviceProfile) -> CxResult<PathBuf> {
        let path = self.profile_path(&profile.profile_id);
        atomic_write_json(&path, profile)?;
        Ok(path)
    }

    pub fn list_profiles(&self) -> Vec<DeviceProfile> {
        let Ok(entries) = fs::read_dir(&self.profiles_dir) else {
            return Vec::new();
        };
        let mut names: Vec<PathBuf> = entries
            .filter_map(|e| e.ok().map(|x| x.path()))
            .filter(|p| {
                p.file_name()
                    .and_then(|s| s.to_str())
                    .map(|n| n.ends_with(".json") && !n.starts_with('_') && !n.starts_with('.'))
                    .unwrap_or(false)
            })
            .collect();
        names.sort();
        let mut out = Vec::new();
        for p in names {
            if let Ok(raw) = fs::read_to_string(&p) {
                if let Ok(prof) = serde_json::from_str::<DeviceProfile>(&raw) {
                    out.push(prof);
                }
            }
        }
        out
    }
}

#[cfg(windows)]
pub fn is_pid_alive(pid: u32) -> bool {
    if pid == 0 {
        return false;
    }
    #[link(name = "kernel32")]
    extern "system" {
        fn OpenProcess(desired_access: u32, inherit_handle: i32, process_id: u32) -> isize;
        fn GetExitCodeProcess(handle: isize, exit_code: *mut u32) -> i32;
        fn CloseHandle(handle: isize) -> i32;
    }
    const PROCESS_QUERY_LIMITED_INFORMATION: u32 = 0x1000;
    const STILL_ACTIVE: u32 = 259;

    unsafe {
        let handle = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, pid);
        if handle == 0 {
            return false;
        }
        let mut code = 0u32;
        let ok = GetExitCodeProcess(handle, &mut code);
        CloseHandle(handle);
        if ok != 0 {
            code == STILL_ACTIVE
        } else {
            true
        }
    }
}

#[cfg(not(windows))]
pub fn is_pid_alive(pid: u32) -> bool {
    pid > 0
}

static LOCK_GUARD: OnceLock<Mutex<()>> = OnceLock::new();

pub struct AccountProcessLock {
    lock_dir: PathBuf,
    profile_id: String,
    lock_path: PathBuf,
    acquired: bool,
    token: String,
}

impl AccountProcessLock {
    pub fn new(profiles_dir: &Path, profile_id: &str) -> Self {
        let pid_str = if profile_id.trim().is_empty() {
            "default".to_string()
        } else {
            profile_id.to_string()
        };
        let lock_dir = profiles_dir.to_path_buf();
        let lock_path = lock_dir.join(format!(".lock_{pid_str}.json"));
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let token = format!("{}:{nanos}", std::process::id());
        Self {
            lock_dir,
            profile_id: pid_str,
            lock_path,
            acquired: false,
            token,
        }
    }

    pub fn acquire(&mut self) -> Result<(), String> {
        if let Err(e) = fs::create_dir_all(&self.lock_dir) {
            return Err(format!("创建锁目录失败: {e}"));
        }
        let host = env::var("COMPUTERNAME")
            .or_else(|_| env::var("HOSTNAME"))
            .unwrap_or_else(|_| "localhost".to_string());
        let body = json!({
            "pid": std::process::id(),
            "token": self.token,
            "profile_id": self.profile_id,
            "host": host,
            "started_at": Local::now().format("%Y-%m-%dT%H:%M:%S").to_string(),
        })
        .to_string();

        let _guard = LOCK_GUARD.get_or_init(|| Mutex::new(())).lock().unwrap();
        for _ in 0..3 {
            match OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&self.lock_path)
            {
                Ok(mut f) => {
                    let _ = f.write_all(body.as_bytes());
                    self.acquired = true;
                    return Ok(());
                }
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                    let read_old_pid = |p: &Path| -> u32 {
                        fs::read_to_string(p)
                            .ok()
                            .and_then(|s| serde_json::from_str::<Value>(&s).ok())
                            .and_then(|v| v.get("pid").and_then(Value::as_u64))
                            .unwrap_or(0) as u32
                    };
                    let mut old_pid = read_old_pid(&self.lock_path);
                    if old_pid == 0 {
                        thread::sleep(Duration::from_millis(50));
                        old_pid = read_old_pid(&self.lock_path);
                    }
                    if old_pid > 0 && is_pid_alive(old_pid) {
                        return Err(format!(
                            "账号档案 {} 正在由 PID {} 运行中，已阻止重复双开",
                            self.profile_id, old_pid
                        ));
                    }
                    let _ = fs::remove_file(&self.lock_path);
                }
                Err(e) => return Err(format!("创建账号互斥锁失败: {e}")),
            }
        }
        Err(format!(
            "账号档案 {} 并发争锁失败，请确认无其他终端正在运行该账号",
            self.profile_id
        ))
    }

    pub fn release(&mut self) {
        if !self.acquired {
            return;
        }
        let _guard = LOCK_GUARD.get_or_init(|| Mutex::new(())).lock().unwrap();
        if let Ok(raw) = fs::read_to_string(&self.lock_path) {
            if let Ok(v) = serde_json::from_str::<Value>(&raw) {
                let same_tok = v.get("token").and_then(Value::as_str) == Some(self.token.as_str());
                let same_pid = v.get("pid").and_then(Value::as_u64) == Some(std::process::id() as u64);
                if same_tok || same_pid {
                    let _ = fs::remove_file(&self.lock_path);
                }
            }
        }
        self.acquired = false;
    }
}

impl Drop for AccountProcessLock {
    fn drop(&mut self) {
        self.release();
    }
}

/// Simple cross-process lock guard for `_ip_history.json` and shared bank files.
pub struct FileInterprocessLock {
    lock_file: PathBuf,
    acquired: bool,
}

impl FileInterprocessLock {
    pub fn acquire(target: &Path, timeout: Duration) -> Self {
        let lock_file = PathBuf::from(format!("{}.lock", target.to_string_lossy()));
        if let Some(p) = lock_file.parent() {
            let _ = fs::create_dir_all(p);
        }
        let deadline = Instant::now() + timeout.max(Duration::from_secs(1));
        let mut acquired = false;
        loop {
            match OpenOptions::new()
                .write(true)
                .create_new(true)
                .open(&lock_file)
            {
                Ok(mut f) => {
                    let _ = writeln!(f, "{}", std::process::id());
                    acquired = true;
                    break;
                }
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                    // Age alone does not prove that the lock owner has exited.
                    if Instant::now() >= deadline {
                        break;
                    }
                    thread::sleep(Duration::from_millis(50));
                }
                Err(_) => break,
            }
        }
        Self {
            lock_file,
            acquired,
        }
    }

    pub fn require(self) -> CxResult<Self> {
        if !self.acquired {
            return Err(CxError::ConfigError(format!(
                "未取得文件锁，已中止写入：{}", self.lock_file.display()
            )));
        }
        Ok(self)
    }
}

impl Drop for FileInterprocessLock {
    fn drop(&mut self) {
        if self.acquired {
            let _ = fs::remove_file(&self.lock_file);
        }
    }
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct ExitIpGuardResult {
    pub ip: String,
    pub country: String,
    pub region: String,
    pub isp: String,
    pub warnings: Vec<String>,
}

/// Mirrors `api/device_profile.py::check_exit_ip_guard`.
pub fn check_exit_ip_guard(
    client: &reqwest::blocking::Client,
    use_env_proxy: bool,
    proxy_url: &str,
    direct_net: &DirectNetManager,
    profile_id: &str,
    profiles_dir: Option<&Path>,
    timeout: Duration,
    record: bool,
) -> ExitIpGuardResult {
    let mut res = ExitIpGuardResult::default();
    if !use_env_proxy && proxy_url.trim().is_empty() {
        let (lan_ip, cnt) = direct_net.ensure_ready();
        if let Some(ip) = lan_ip {
            if cnt > 0 {
                res.ip = ip.to_string();
                res.country = "CN".to_string();
                res.region = "物理网卡国内直连".to_string();
                res.isp = "DirectBypass".to_string();
                return res;
            }
        }
    }

    let probes = [
        ("https://ipinfo.io/json", "ipinfo"),
        ("http://ip-api.com/json/?lang=zh-CN", "ipapi"),
    ];
    for (url, kind) in probes {
        if let Ok(resp) = client.get(url).timeout(timeout).send() {
            if resp.status().is_success() {
                if let Ok(val) = resp.json::<Value>() {
                    if kind == "ipinfo" {
                        if let Some(ip) = val.get("ip").and_then(Value::as_str) {
                            res.ip = ip.to_string();
                            res.country = val
                                .get("country")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            res.region = val
                                .get("region")
                                .or_else(|| val.get("city"))
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            res.isp = val
                                .get("org")
                                .and_then(Value::as_str)
                                .unwrap_or("")
                                .to_string();
                            break;
                        }
                    } else if let Some(ip) = val.get("query").and_then(Value::as_str) {
                        res.ip = ip.to_string();
                        res.country = val
                            .get("countryCode")
                            .or_else(|| val.get("country"))
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        res.region = val
                            .get("regionName")
                            .or_else(|| val.get("city"))
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        res.isp = val
                            .get("isp")
                            .and_then(Value::as_str)
                            .unwrap_or("")
                            .to_string();
                        break;
                    }
                }
            }
        }
    }

    evaluate_exit_ip_warnings(&mut res, profile_id, profiles_dir, record);
    res
}

pub fn evaluate_exit_ip_warnings(
    res: &mut ExitIpGuardResult,
    profile_id: &str,
    profiles_dir: Option<&Path>,
    record: bool,
) {
    if res.ip.is_empty() {
        return;
    }
    let up = res.country.to_ascii_uppercase();
    if !up.is_empty() && up != "CN" && up != "CHINA" && res.country != "中国" {
        res.warnings.push(format!(
            "当前出口 IP ({}, {}/{}) 位于非中国大陆，刷国内高校超星课程极易触发异地/机房代理清零，建议改用国内直连 (proxy_mode=direct) 或国内独立出口",
            res.ip, res.country, res.region
        ));
    }

    if let Some(dir) = profiles_dir {
        let hist_path = dir.join("_ip_history.json");
        let today_date = Local::now().date_naive();
        let today = today_date.format("%Y-%m-%d").to_string();
        let cutoff = today_date
            .checked_sub_days(Days::new(7))
            .unwrap_or(today_date)
            .format("%Y-%m-%d")
            .to_string();

        let _lock = FileInterprocessLock::acquire(&hist_path, Duration::from_secs(10));
        if !_lock.acquired {
            return;
        }
        let mut hist: HashMap<String, HashMap<String, Vec<String>>> = fs::read_to_string(&hist_path)
            .ok()
            .and_then(|s| serde_json::from_str(&s).ok())
            .unwrap_or_default();
        hist.retain(|k, _| k.as_str() >= cutoff.as_str());

        let day_map = hist.entry(today).or_default();
        let prev = day_map.entry(res.ip.clone()).or_default();
        let others: Vec<String> = prev
            .iter()
            .filter(|a| a.as_str() != profile_id)
            .cloned()
            .collect();
        if !others.is_empty() {
            let sample = others.iter().take(3).cloned().collect::<Vec<_>>().join(", ");
            res.warnings.push(format!(
                "同出口 IP ({}) 今日已运行过 {} 个其他账号档案 ({})，同校多号挤同一出口易触发批量代刷风控，建议为不同账号绑定不同代理/热点出口",
                res.ip,
                others.len(),
                sample
            ));
        }
        if record && !profile_id.is_empty() && profile_id != "default" && !prev.iter().any(|x| x == profile_id) {
            prev.push(profile_id.to_string());
            let _ = atomic_write_json(&hist_path, &hist);
        }
    }
}
