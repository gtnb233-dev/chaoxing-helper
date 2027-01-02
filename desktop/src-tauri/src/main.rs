#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use std::collections::{HashSet, VecDeque};
use std::env;
use std::io::{BufRead, BufReader};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use cx_native::answer::TikuLocal;
use cx_native::bank_store::{resolve_bank_dir, BankSearchHit, BankStats, BankStore};
use cx_native::base::{Account, Chaoxing, ChaoxingOptions, Endpoints};
use cx_native::config::{load_config_file, split_course_list, LoadedConfig};
use cx_native::cookies::SessionManager;
use cx_native::cred_store::{
    build_target_name, delete_credential_checked, is_supported, load_credential, mask_username,
    save_credential,
};
use cx_native::device_profile::{
    account_profile_id, check_exit_ip_guard, AccountProcessLock, ProfileManager,
};
use cx_native::direct_net::{
    detect_physical_lan_ipv4, system_dns_is_fake_ip, DirectNetManager, CHAOXING_DIRECT_HOSTS,
};
use cx_native::error::CxError;
use cx_native::logger::{configure_logging, logger, set_log_listener, LogLevel};
use cx_native::progress::{exit_code, Status};
use cx_native::runner::{course_progress_typed, dedupe_courses, filter_courses, run_study_pipeline};
use cx_native::scheduler::CancelToken;
use serde::{Deserialize, Serialize};
use tauri::{AppHandle, Emitter, Manager, State};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

const MAX_LOG_RING: usize = 400;

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct LogEntry {
    ts: String,
    level: String,
    message: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct TaskStatePayload {
    running: bool,
    kind: String,
    message: String,
    exit_code: Option<i32>,
}

struct ActiveTask {
    kind: String,
    cancel: CancelToken,
    child_pid: Arc<Mutex<Option<u32>>>,
}

struct AppState {
    project_root: PathBuf,
    config_path: PathBuf,
    logs: Arc<Mutex<VecDeque<LogEntry>>>,
    active_task: Arc<Mutex<Option<ActiveTask>>>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct AuthStatusDto {
    supported: bool,
    saved: bool,
    use_cookies: bool,
    target_name: String,
    masked_username: String,
    profile: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct ConfigSummaryDto {
    jobs: usize,
    speed: f64,
    video_mode: String,
    notopen_action: String,
    retry_interval: f64,
    auto_sequential_unlock: bool,
    skip_completed_courses: bool,
    auto_sign: bool,
    check_exit_ip: bool,
    add_learning_count: bool,
    target_count: i64,
    exam_enabled: bool,
    bank_dir: String,
    profile: String,
    proxy_url: String,
    use_env_proxy: bool,
    use_cookies: bool,
    course_list: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct DashboardSnapshotDto {
    project_root: String,
    config_path: String,
    has_python_bridge: bool,
    auth: AuthStatusDto,
    bank: BankStats,
    config: ConfigSummaryDto,
    task: TaskStatePayload,
    logs: Vec<LogEntry>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct NetCheckDto {
    fake_ip: bool,
    nic: Option<String>,
    nic_ms: u128,
    bypass_lan: Option<String>,
    resolved: usize,
    total_hosts: usize,
    total_ms: u128,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct CourseStatusRowDto {
    course_id: String,
    clazz_id: String,
    cpi: String,
    title: String,
    teacher: String,
    done: u64,
    total: u64,
    percent: f64,
    status_code: String,
    status_zh: String,
    description: String,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct CourseStatusResultDto {
    courses: Vec<CourseStatusRowDto>,
    sum_done: u64,
    sum_total: u64,
    exit_code: i32,
    elapsed_ms: u128,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct BankSearchResultDto {
    total_hits: usize,
    hits: Vec<BankSearchHit>,
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct BankMergeResultDto {
    added_exam: usize,
    added_quiz: usize,
    added_video: usize,
    stats: BankStats,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
struct StudyParams {
    course_list: Option<String>,
    speed: Option<f64>,
    jobs: Option<usize>,
    video_mode: Option<String>,
    mode: Option<String>,
    notopen_action: Option<String>,
    auto_sign: Option<bool>,
    run_exam_after: Option<bool>,
    add_learning_count: Option<bool>,
    target_count: Option<i64>,
    proxy: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
struct BridgeParams {
    action: String,
    args: Vec<String>,
}

fn resolve_project_root_from(
    exe_path: Option<&Path>,
    cwd_path: Option<&Path>,
) -> (PathBuf, PathBuf) {
    if let Some(exe) = exe_path {
        if let Some(exe_dir) = exe.parent() {
            let direct_cfg = exe_dir.join("config.ini");
            if direct_cfg.is_file() {
                return (exe_dir.to_path_buf(), direct_cfg);
            }
            if exe_dir.join("runtime").join("python.exe").is_file()
                && exe_dir.join("main.py").is_file()
            {
                return (exe_dir.to_path_buf(), direct_cfg);
            }
            for anc in exe_dir.ancestors().skip(1).take(5) {
                let cand = anc.join("config.ini");
                if cand.is_file() {
                    return (anc.to_path_buf(), cand);
                }
            }
        }
    }
    if let Some(cwd) = cwd_path {
        for anc in cwd.ancestors().take(4) {
            let cand = anc.join("config.ini");
            if cand.is_file() {
                return (anc.to_path_buf(), cand);
            }
        }
    }
    if let Some(exe_dir) = exe_path.and_then(Path::parent) {
        return (exe_dir.to_path_buf(), exe_dir.join("config.ini"));
    }
    let fallback = cwd_path
        .map(Path::to_path_buf)
        .unwrap_or_else(|| PathBuf::from("."));
    (fallback.clone(), fallback.join("config.ini"))
}

fn resolve_project_root() -> (PathBuf, PathBuf) {
    let exe = env::current_exe().ok();
    let cwd = env::current_dir().ok();
    resolve_project_root_from(exe.as_deref(), cwd.as_deref())
}

fn build_python_study_args(cfg: &LoadedConfig, params: &StudyParams) -> Vec<String> {
    let mut args = vec!["study".to_string()];
    if let Some(ref l) = params.course_list {
        let lt = l.trim();
        if !lt.is_empty() {
            args.push("-l".to_string());
            args.push(lt.to_string());
        }
    } else if let Some(ref cl) = cfg.common.course_list {
        if !cl.is_empty() {
            args.push("-l".to_string());
            args.push(cl.join(","));
        }
    }
    args.push("-s".to_string());
    args.push(format!("{:.2}", cfg.common.speed));
    args.push("-j".to_string());
    args.push(cfg.common.jobs.max(1).to_string());
    args.push("--video-mode".to_string());
    args.push(cfg.common.video_mode.clone());
    args.push("-a".to_string());
    args.push(cfg.common.notopen_action.clone());
    if let Some(ref m) = params.mode {
        let mt = m.trim().to_ascii_lowercase();
        if mt == "safe" && cfg.common.video_mode == "auto" {
            args.push("--mode".to_string());
            args.push(mt);
        }
    }
    if cfg.common.auto_sign {
        args.push("--auto-sign".to_string());
    }
    if !cfg.exam.enabled {
        args.push("--no-exam".to_string());
    }
    if cfg.common.add_learning_count {
        args.push("--add-learning-count".to_string());
        args.push("--target-count".to_string());
        args.push(cfg.common.target_count.max(1).to_string());
    }
    if let Some(ref px) = params.proxy {
        let pxt = px.trim();
        if !pxt.is_empty() {
            args.push("--proxy".to_string());
            args.push(pxt.to_string());
        }
    }
    args
}

fn read_loaded_config(cfg_path: &Path) -> LoadedConfig {
    if cfg_path.is_file() {
        load_config_file(cfg_path).unwrap_or_default()
    } else {
        LoadedConfig::default()
    }
}

fn build_auth_dto(cfg: &LoadedConfig) -> AuthStatusDto {
    let profile = cfg.common.profile.clone();
    let target_name = build_target_name(&profile);
    let supported = is_supported();
    let (saved, masked_username) = if supported {
        match load_credential(&profile, None) {
            Some((u, _)) => (true, mask_username(&u)),
            None => (false, String::new()),
        }
    } else {
        (false, String::new())
    };
    AuthStatusDto {
        supported,
        saved,
        use_cookies: cfg.common.use_cookies,
        target_name,
        masked_username,
        profile,
    }
}

fn build_config_summary(cfg: &LoadedConfig) -> ConfigSummaryDto {
    ConfigSummaryDto {
        jobs: cfg.common.jobs,
        speed: cfg.common.speed,
        video_mode: cfg.common.video_mode.clone(),
        notopen_action: cfg.common.notopen_action.clone(),
        retry_interval: cfg.common.retry_interval,
        auto_sequential_unlock: cfg.common.auto_sequential_unlock,
        skip_completed_courses: cfg.common.skip_completed_courses,
        auto_sign: cfg.common.auto_sign,
        check_exit_ip: cfg.common.check_exit_ip,
        add_learning_count: cfg.common.add_learning_count,
        target_count: cfg.common.target_count,
        exam_enabled: cfg.exam.enabled,
        bank_dir: cfg.tiku.bank_dir.clone(),
        profile: cfg.common.profile.clone(),
        proxy_url: cfg.common.proxy_url.clone(),
        use_env_proxy: cfg.common.use_env_proxy,
        use_cookies: cfg.common.use_cookies,
        course_list: cfg
            .common
            .course_list
            .as_ref()
            .map(|v| v.join(", "))
            .unwrap_or_else(|| "all".to_string()),
    }
}

fn push_ui_log(
    app: &AppHandle,
    logs: &Arc<Mutex<VecDeque<LogEntry>>>,
    level: &str,
    ts: &str,
    message: &str,
) {
    let entry = LogEntry {
        ts: ts.to_string(),
        level: level.to_string(),
        message: message.to_string(),
    };
    {
        let mut ring = logs.lock().unwrap();
        if ring.len() >= MAX_LOG_RING {
            ring.pop_front();
        }
        ring.push_back(entry.clone());
    }
    let _ = app.emit("cx-log", entry);
}

fn emit_task_state(
    app: &AppHandle,
    running: bool,
    kind: &str,
    message: &str,
    exit_code: Option<i32>,
) {
    let _ = app.emit(
        "cx-task-state",
        TaskStatePayload {
            running,
            kind: kind.to_string(),
            message: message.to_string(),
            exit_code,
        },
    );
}

fn setup_session(
    cfg: &LoadedConfig,
    account: &Account,
    project_root: &Path,
    proxy_override: Option<&str>,
    query_only: bool,
) -> Result<(Arc<SessionManager>, Option<AccountProcessLock>, String, Option<PathBuf>), String> {
    let sess = Arc::new(SessionManager::new(DirectNetManager::global().clone()));
    let effective_proxy = proxy_override
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(cfg.common.proxy_url.as_str());
    let use_env = if proxy_override.is_some() {
        false
    } else {
        cfg.common.use_env_proxy
    };
    sess.set_proxy(effective_proxy, use_env);

    let mut lock_opt = None;
    let mut profile_id = String::new();
    let mut profiles_dir = None;

    if cfg.common.device_isolation || !cfg.common.profile.is_empty() {
        let pm = ProfileManager::new(None, project_root);
        let ident = if !cfg.common.profile.is_empty() {
            cfg.common.profile.as_str()
        } else if !account.username.is_empty() {
            account.username.as_str()
        } else {
            "default"
        };
        let has_existing = pm.profile_path(&account_profile_id(ident)).is_file();
        let use_cfg_default = proxy_override.is_none() && !has_existing && !query_only;
        let proxy_mode = if use_cfg_default {
            if !effective_proxy.is_empty() {
                Some("custom")
            } else if use_env {
                Some("env")
            } else {
                None
            }
        } else {
            None
        };
        let proxy_url_arg = if use_cfg_default && !effective_proxy.is_empty() {
            Some(effective_proxy)
        } else {
            None
        };
        if let Ok(mut prof) = pm.get_or_create(
            ident,
            "",
            &cfg.common.browser_channel,
            proxy_mode,
            proxy_url_arg,
            !query_only,
        ) {
            if let Some(cp) = proxy_override.map(str::trim).filter(|s| !s.is_empty()) {
                prof.proxy_mode = "custom".to_string();
                prof.proxy_url = cp.to_string();
            }
            profile_id = prof.profile_id.clone();
            profiles_dir = Some(pm.profiles_dir.clone());
            if !query_only {
                let mut lk = AccountProcessLock::new(&pm.profiles_dir, &prof.profile_id);
                lk.acquire()?;
                lock_opt = Some(lk);
            }
            sess.set_active_profile(Some(prof));
        }
    }

    Ok((sess, lock_opt, profile_id, profiles_dir))
}

fn spawn_python_bridge_streamed(
    project_root: &Path,
    cfg_path: &Path,
    sub_args: &[String],
    child_pid_slot: &Arc<Mutex<Option<u32>>>,
) -> Result<i32, String> {
    let py_bin = project_root.join("runtime").join("python.exe");
    let main_py = project_root.join("main.py");
    if !py_bin.is_file() || !main_py.is_file() {
        return Err("未检测到便携 Python 浏览器层（runtime\\python.exe 或 main.py），请确认完整目录部署。".to_string());
    }

    let mut cmd = Command::new(&py_bin);
    cmd.current_dir(project_root)
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONPATH")
        .env("PYTHONNOUSERSITE", "1")
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .arg("-u")
        .arg("-B")
        .arg(&main_py)
        .arg("-c")
        .arg(cfg_path)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);

    for a in sub_args {
        cmd.arg(a);
    }

    logger().info(&format!(
        "[Plan A 双轨桥接] 启动浏览器层任务: {}",
        sub_args.join(" ")
    ));
    let mut child = cmd
        .spawn()
        .map_err(|e| format!("启动便携 Python 浏览器层失败: {e}"))?;
    *child_pid_slot.lock().unwrap() = Some(child.id());

    let stdout_pipe = child.stdout.take();
    let stderr_pipe = child.stderr.take();

    let h_out = stdout_pipe.map(|out| {
        thread::spawn(move || {
            let reader = BufReader::new(out);
            for line in reader.lines().map_while(Result::ok) {
                let t = line.trim();
                if !t.is_empty() {
                    logger().info(t);
                }
            }
        })
    });
    let h_err = stderr_pipe.map(|err| {
        thread::spawn(move || {
            let reader = BufReader::new(err);
            for line in reader.lines().map_while(Result::ok) {
                let t = line.trim();
                if !t.is_empty() {
                    if t.contains("ERROR") || t.contains("Traceback") {
                        logger().error(t);
                    } else if t.contains("WARNING") || t.contains("WARN") {
                        logger().warning(t);
                    } else {
                        logger().info(t);
                    }
                }
            }
        })
    });

    let status = child
        .wait()
        .map_err(|e| format!("等待浏览器层子进程失败: {e}"))?;
    *child_pid_slot.lock().unwrap() = None;
    if let Some(h) = h_out {
        let _ = h.join();
    }
    if let Some(h) = h_err {
        let _ = h.join();
    }
    Ok(status.code().unwrap_or(1))
}

#[tauri::command]
fn get_app_state(state: State<'_, AppState>) -> DashboardSnapshotDto {
    let cfg = read_loaded_config(&state.config_path);
    let bank_dir = resolve_bank_dir(&cfg.tiku.bank_dir, &state.project_root, false);
    let store = BankStore::new(bank_dir, None);
    let bank = store.checked_stats().unwrap_or_else(|err| {
        logger().warning(&format!("题库读取失败，统计不完整：{err}"));
        store.stats()
    });
    let has_python_bridge = state.project_root.join("runtime").join("python.exe").is_file()
        && state.project_root.join("main.py").is_file();

    let task = {
        let guard = state.active_task.lock().unwrap();
        if let Some(ref active) = *guard {
            TaskStatePayload {
                running: true,
                kind: active.kind.clone(),
                message: format!("正在执行 {}", active.kind),
                exit_code: None,
            }
        } else {
            TaskStatePayload {
                running: false,
                kind: "idle".to_string(),
                message: "空闲就绪".to_string(),
                exit_code: None,
            }
        }
    };

    let logs: Vec<LogEntry> = state.logs.lock().unwrap().iter().cloned().collect();

    DashboardSnapshotDto {
        project_root: state.project_root.to_string_lossy().into_owned(),
        config_path: state.config_path.to_string_lossy().into_owned(),
        has_python_bridge,
        auth: build_auth_dto(&cfg),
        bank,
        config: build_config_summary(&cfg),
        task,
        logs,
    }
}

#[tauri::command]
async fn run_net_check() -> Result<NetCheckDto, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let t0 = Instant::now();
        let fake_ip = system_dns_is_fake_ip();
        let t_nic = Instant::now();
        let nic = detect_physical_lan_ipv4().map(|ip| ip.to_string());
        let nic_ms = t_nic.elapsed().as_millis();
        let (lan, resolved) = DirectNetManager::global().ensure_ready();
        let total_ms = t0.elapsed().as_millis();
        Ok(NetCheckDto {
            fake_ip,
            nic,
            nic_ms,
            bypass_lan: lan.map(|ip| ip.to_string()),
            resolved,
            total_hosts: CHAOXING_DIRECT_HOSTS.len(),
            total_ms,
        })
    })
    .await
    .map_err(|e| format!("直连检测线程异常: {e}"))?
}

#[tauri::command]
async fn fetch_course_status(
    state: State<'_, AppState>,
    list_filter: Option<String>,
) -> Result<CourseStatusResultDto, String> {
    let project_root = state.project_root.clone();
    let cfg_path = state.config_path.clone();

    tauri::async_runtime::spawn_blocking(move || {
        let t0 = Instant::now();
        let cfg = read_loaded_config(&cfg_path);
        let account = if cfg.common.use_cookies {
            Account::default()
        } else {
            let (u, p) = load_credential(&cfg.common.profile, None).ok_or_else(|| {
                "尚未在 Windows 凭据管理器保存学习通账号密码，请先前往“凭据与直连”加密保存。"
                    .to_string()
            })?;
            logger().info(&format!(
                "已从 Windows 凭据管理器读取账号: {}",
                mask_username(&u)
            ));
            Account {
                username: u,
                password: p,
            }
        };

        let (sess, _lock, _, _) = setup_session(&cfg, &account, &project_root, None, true)?;
        let cx = Chaoxing::new(
            account,
            None,
            ChaoxingOptions {
                project_root: project_root.clone(),
                ..ChaoxingOptions::default()
            },
            Endpoints::default(),
            Some(Arc::clone(&sess)),
            CancelToken::new(),
        );
        let st = cx.login(cfg.common.use_cookies);
        if !st.status {
            sess.clear();
            return Err(st.msg);
        }
        let mut courses = cx
            .get_course_list()
            .map(dedupe_courses)
            .map_err(|e| format!("读取课程列表失败: {e}"))?;

        if let Some(ref raw_l) = list_filter {
            let want = split_course_list(raw_l);
            if !want.is_empty()
                && !(want.len() == 1
                    && matches!(want[0].to_ascii_lowercase().as_str(), "all" | "*"))
            {
                let set: HashSet<&str> = want.iter().map(String::as_str).collect();
                courses.retain(|c| set.contains(c.course_id.as_str()));
            }
        }

        let records = cx
            .get_platform_job_progress(&courses)
            .map_err(|e| format!("查询平台进度失败: {e}"))?;
        let rows = course_progress_typed(&courses, &records);
        let code = exit_code(&rows);

        let mut out_rows = Vec::with_capacity(rows.len());
        let mut sum_done = 0u64;
        let mut sum_total = 0u64;
        for (c, p) in &rows {
            sum_done += p.done;
            sum_total += p.total;
            let percent = if p.total > 0 && p.status != Status::Unknown {
                let tenths = (1000u128 * (p.done as u128)) / (p.total as u128);
                (tenths as f64) / 10.0
            } else {
                0.0
            };
            out_rows.push(CourseStatusRowDto {
                course_id: c.course_id.clone(),
                clazz_id: c.clazz_id.clone(),
                cpi: c.cpi.clone(),
                title: c.title.clone(),
                teacher: c.teacher.clone(),
                done: p.done,
                total: p.total,
                percent,
                status_code: p.status.as_code_name().to_string(),
                status_zh: p.status.as_zh().to_string(),
                description: p.describe(),
            });
        }
        sess.clear();
        Ok(CourseStatusResultDto {
            courses: out_rows,
            sum_done,
            sum_total,
            exit_code: code,
            elapsed_ms: t0.elapsed().as_millis(),
        })
    })
    .await
    .map_err(|e| format!("查询进度线程异常: {e}"))?
}

#[tauri::command]
fn start_study(
    app: AppHandle,
    state: State<'_, AppState>,
    params: StudyParams,
) -> Result<(), String> {
    let cancel = CancelToken::new();
    let child_pid = Arc::new(Mutex::new(None));
    {
        let mut slot = state.active_task.lock().unwrap();
        if slot.is_some() {
            return Err("当前已有运行中的学习或考试任务，请等待完成或先点击停止。".to_string());
        }
        *slot = Some(ActiveTask {
            kind: "study".to_string(),
            cancel: cancel.clone(),
            child_pid: Arc::clone(&child_pid),
        });
    }

    let project_root = state.project_root.clone();
    let cfg_path = state.config_path.clone();
    let active_task = Arc::clone(&state.active_task);

    emit_task_state(&app, true, "study", "正在启动单课串行学习引擎...", None);

    thread::spawn(move || {
        let mut cfg = read_loaded_config(&cfg_path);
        if let Some(ref l) = params.course_list {
            let trimmed = l.trim();
            if !trimmed.is_empty() {
                cfg.common.course_list = Some(split_course_list(trimmed));
            }
        }
        if let Some(s) = params.speed {
            cfg.common.speed = s;
        }
        if let Some(j) = params.jobs {
            cfg.common.jobs = j.max(1);
        }
        if let Some(ref vm) = params.video_mode {
            if !vm.trim().is_empty() {
                cfg.common.video_mode = vm.trim().to_ascii_lowercase();
            }
        }
        if let Some(ref na) = params.notopen_action {
            if !na.trim().is_empty() {
                cfg.common.notopen_action = na.trim().to_string();
            }
        }
        if let Some(v) = params.auto_sign {
            cfg.common.auto_sign = v;
        }
        if let Some(v) = params.add_learning_count {
            cfg.common.add_learning_count = v;
        }
        if let Some(tc) = params.target_count {
            cfg.common.target_count = tc.max(1);
        }
        if let Some(ref m) = params.mode {
            match m.trim().to_ascii_lowercase().as_str() {
                "safe" => {
                    cfg.common.speed = 1.0;
                    cfg.common.jobs = 1;
                    cfg.common.video_mode = "auto".to_string();
                    cfg.common.fast_skip_probe = false;
                    cfg.common.doc_read_delay = cfg.common.doc_read_delay.max(15.0);
                }
                "fast" => {
                    cfg.common.video_mode = "protocol".to_string();
                    if cfg.common.jobs < 4 {
                        cfg.common.jobs = 4;
                    }
                }
                _ => {}
            }
        }
        cfg.common.speed = cfg.common.speed.clamp(1.0, 2.0);
        if let Some(run_exam) = params.run_exam_after {
            cfg.exam.enabled = run_exam;
        }

        if matches!(
            cfg.common.video_mode.as_str(),
            "browser" | "browser_silent"
        ) {
            logger().info(&format!(
                "[Plan A 双轨桥接] 当前为浏览器播放模式 ({})，直接移交便携 Python 浏览器层执行...",
                cfg.common.video_mode
            ));
            let fwd = build_python_study_args(&cfg, &params);
            let final_code = match spawn_python_bridge_streamed(
                &project_root,
                &cfg_path,
                &fwd,
                &child_pid,
            ) {
                Ok(c) => c,
                Err(msg) => {
                    logger().error(&msg);
                    2
                }
            };
            let summary = if cancel.is_cancelled() {
                "任务已中止"
            } else {
                match final_code {
                    0 => "全部学习任务已完成（浏览器层执行通过）",
                    1 => "存在未完成课程，请检查日志详情",
                    130 => "任务已中止",
                    _ => "任务异常结束，请查看日志",
                }
            };
            *active_task.lock().unwrap() = None;
            emit_task_state(&app, false, "study", summary, Some(final_code));
            return;
        }

        let account = if cfg.common.use_cookies {
            Account::default()
        } else {
            match load_credential(&cfg.common.profile, None) {
                Some((u, p)) => {
                    logger().info(&format!(
                        "已从 Windows 凭据管理器读取账号: {}",
                        mask_username(&u)
                    ));
                    Account {
                        username: u,
                        password: p,
                    }
                }
                None => {
                    logger().error("未找到已保存的 Windows 凭据，请先保存学习通账密。");
                    *active_task.lock().unwrap() = None;
                    emit_task_state(&app, false, "study", "缺少凭据，已终止", Some(2));
                    return;
                }
            }
        };

        let (sess, profile_lock, profile_id, profiles_dir) =
            match setup_session(&cfg, &account, &project_root, params.proxy.as_deref(), false) {
                Ok(tuple) => tuple,
                Err(msg) => {
                    logger().error(&msg);
                    *active_task.lock().unwrap() = None;
                    emit_task_state(&app, false, "study", &msg, Some(2));
                    return;
                }
            };

        if cfg.common.check_exit_ip && !profile_id.is_empty() {
            let (use_env, proxy_url) = sess.get_proxy_config();
            if let Ok(ip_client) = sess.get_client_for_url("https://ipinfo.io/json") {
                let guard = check_exit_ip_guard(
                    &ip_client,
                    use_env,
                    &proxy_url,
                    sess.direct_net(),
                    &profile_id,
                    profiles_dir.as_deref(),
                    Duration::from_secs(4),
                    true,
                );
                if !guard.ip.is_empty() {
                    logger().info(&format!(
                        "出口 IP 检测: {} ({} {})",
                        guard.ip, guard.country, guard.region
                    ));
                }
                for w in &guard.warnings {
                    logger().warning(&format!("[网络防清零预警] {w}"));
                }
            }
        }

        let tiku = TikuLocal::from_config(&cfg.tiku, &project_root);
        let opts = ChaoxingOptions {
            query_delay: cfg.tiku.delay,
            work_max_retries: cfg.common.work_max_retries,
            work_redo_enabled: cfg.common.work_redo_enabled,
            video_mode: cfg.common.video_mode.clone(),
            browser_headless: cfg.common.browser_headless,
            face_auto_capture: cfg.common.face_auto_capture,
            fast_skip_probe: cfg.common.fast_skip_probe,
            work_delay_per_question: cfg.common.work_delay_per_question,
            doc_read_delay: cfg.common.doc_read_delay,
            special_read_seconds: cfg.common.special_read_seconds,
            auto_harvest_bank: cfg.tiku.auto_harvest_bank,
            bank_dir: cfg.tiku.bank_dir.clone(),
            browser_channel: cfg.common.browser_channel.clone(),
            captcha_api_url: cfg.exam.captcha_api_url.clone(),
            project_root: project_root.clone(),
            timing_scale: 1.0,
            test_video_step_sec: 1.0,
        };
        let cx = Arc::new(Chaoxing::new(
            account,
            Some(tiku),
            opts,
            Endpoints::default(),
            Some(Arc::clone(&sess)),
            cancel.clone(),
        ));

        let login_st = cx.login(cfg.common.use_cookies);
        if !login_st.status {
            logger().error(&login_st.msg);
            sess.clear();
            drop(profile_lock);
            *active_task.lock().unwrap() = None;
            emit_task_state(&app, false, "study", &login_st.msg, Some(2));
            return;
        }

        let all_courses = match cx.get_course_list() {
            Ok(c) => dedupe_courses(c),
            Err(e) => {
                let msg = format!("读取课程列表失败: {e}");
                logger().error(&msg);
                sess.clear();
                drop(profile_lock);
                *active_task.lock().unwrap() = None;
                emit_task_state(&app, false, "study", &msg, Some(2));
                return;
            }
        };

        let course_task = match filter_courses(all_courses, cfg.common.course_list.as_deref()) {
            Ok(c) => c,
            Err(e) => {
                let msg = format!("{e}");
                logger().error(&msg);
                sess.clear();
                drop(profile_lock);
                *active_task.lock().unwrap() = None;
                emit_task_state(&app, false, "study", &msg, Some(2));
                return;
            }
        };

        let mut browser_handoff_reason: Option<String> = None;
        let mut final_code = match run_study_pipeline(Arc::clone(&cx), &course_task, &cfg.common) {
            Ok(c) => c,
            Err(CxError::TaskCancelled) => {
                logger().info("学习任务已按用户请求中止。");
                130
            }
            Err(CxError::BrowserStudyStopped(reason)) => {
                browser_handoff_reason = Some(reason);
                2
            }
            Err(e) => {
                logger().error(&format!("{e}"));
                2
            }
        };

        sess.clear();
        drop(profile_lock);

        let mut handed_off_to_python = false;
        if let Some(reason) = browser_handoff_reason {
            if !cancel.is_cancelled() {
                logger().warning(&format!(
                    "[Plan A 双轨桥接] {reason}；自动移交便携 Python 浏览器层接续..."
                ));
                let fwd = build_python_study_args(&cfg, &params);
                match spawn_python_bridge_streamed(&project_root, &cfg_path, &fwd, &child_pid) {
                    Ok(c) => {
                        final_code = c;
                        handed_off_to_python = true;
                    }
                    Err(msg) => {
                        logger().error(&msg);
                        final_code = 2;
                    }
                }
            } else {
                final_code = 130;
            }
        }

        if final_code == 0 && cfg.exam.enabled && !cancel.is_cancelled() && !handed_off_to_python {
            let mut fwd = vec!["exam".to_string()];
            if let Some(ref l) = params.course_list {
                let lt = l.trim();
                if !lt.is_empty() {
                    fwd.push("-l".to_string());
                    fwd.push(lt.to_string());
                }
            }
            match spawn_python_bridge_streamed(&project_root, &cfg_path, &fwd, &child_pid) {
                Ok(c) => final_code = c,
                Err(msg) => {
                    logger().warning(&msg);
                    final_code = 2;
                }
            }
        }

        let summary = match final_code {
            0 => "全部学习任务已完成（平台 100% 核对）",
            1 => "存在未完成课程，请检查日志详情",
            130 => "任务已中止",
            _ => "任务异常结束，请查看日志",
        };
        *active_task.lock().unwrap() = None;
        emit_task_state(&app, false, "study", summary, Some(final_code));
    });

    Ok(())
}

#[tauri::command]
fn run_plan_a_bridge(
    app: AppHandle,
    state: State<'_, AppState>,
    params: BridgeParams,
) -> Result<(), String> {
    let cancel = CancelToken::new();
    let child_pid = Arc::new(Mutex::new(None));
    let kind = params.action.clone();
    {
        let mut slot = state.active_task.lock().unwrap();
        if slot.is_some() {
            return Err("当前已有运行中的学习或考试任务，请等待完成或先点击停止。".to_string());
        }
        *slot = Some(ActiveTask {
            kind: kind.clone(),
            cancel,
            child_pid: Arc::clone(&child_pid),
        });
    }

    let project_root = state.project_root.clone();
    let cfg_path = state.config_path.clone();
    let active_task = Arc::clone(&state.active_task);
    let mut sub_args = vec![params.action];
    sub_args.extend(params.args);

    emit_task_state(&app, true, &kind, "正在启动 Plan A 浏览器桥接任务...", None);

    thread::spawn(move || {
        let res = spawn_python_bridge_streamed(&project_root, &cfg_path, &sub_args, &child_pid);
        *active_task.lock().unwrap() = None;
        match res {
            Ok(code) => {
                let msg = if code == 0 {
                    "Plan A 浏览器任务执行完成"
                } else {
                    "Plan A 浏览器任务返回非零状态，请检查日志"
                };
                emit_task_state(&app, false, &kind, msg, Some(code));
            }
            Err(e) => {
                logger().error(&e);
                emit_task_state(&app, false, &kind, &e, Some(2));
            }
        }
    });

    Ok(())
}

#[tauri::command]
fn cancel_active_task(state: State<'_, AppState>) -> Result<bool, String> {
    let guard = state.active_task.lock().unwrap();
    let Some(ref active) = *guard else {
        return Ok(false);
    };
    active.cancel.cancel();
    if let Some(pid) = *active.child_pid.lock().unwrap() {
        #[cfg(windows)]
        {
            let _ = Command::new("taskkill")
                .args(["/PID", &pid.to_string(), "/T", "/F"])
                .creation_flags(CREATE_NO_WINDOW)
                .status();
        }
    }
    logger().warning("已发送停止信号，正在安全中止当前任务...");
    Ok(true)
}

#[tauri::command]
fn bank_get_stats(state: State<'_, AppState>) -> Result<BankStats, String> {
    let cfg = read_loaded_config(&state.config_path);
    let dir = resolve_bank_dir(&cfg.tiku.bank_dir, &state.project_root, false);
    BankStore::new(dir, None).checked_stats().map_err(|e| e.to_string())
}

#[tauri::command]
fn bank_search(
    state: State<'_, AppState>,
    keyword: String,
    limit: Option<usize>,
) -> BankSearchResultDto {
    let cfg = read_loaded_config(&state.config_path);
    let dir = resolve_bank_dir(&cfg.tiku.bank_dir, &state.project_root, false);
    let store = BankStore::new(dir, None);
    let all_hits = store.search_all(&keyword);
    let total_hits = all_hits.len();
    let max_n = limit.unwrap_or(80).clamp(1, 300);
    BankSearchResultDto {
        total_hits,
        hits: all_hits.into_iter().take(max_n).collect(),
    }
}

#[tauri::command]
async fn bank_merge(
    state: State<'_, AppState>,
    source_path: String,
    overwrite: bool,
) -> Result<BankMergeResultDto, String> {
    let root = state.project_root.clone();
    let config = state.config_path.clone();
    tauri::async_runtime::spawn_blocking(move || merge_bank_files(&root, &config, &source_path, overwrite))
        .await
        .map_err(|e| format!("题库合并线程异常: {e}"))?
}

fn merge_bank_files(root: &Path, config: &Path, source_path: &str, overwrite: bool)
    -> Result<BankMergeResultDto, String>
{
    let clean = source_path.trim().trim_matches('"');
    let src = Path::new(clean);
    if clean.is_empty() || !src.exists() {
        return Err("外部题库目录或 JSON 文件路径不存在。".to_string());
    }
    let cfg = read_loaded_config(config);
    let dir = resolve_bank_dir(&cfg.tiku.bank_dir, root, false);
    let store = BankStore::new(dir, None);
    let report = store
        .merge_with_report(src, overwrite)
        .map_err(|e| format!("合并外部题库失败: {e}"))?;
    logger().info(&format!("合并题库：新增 {} / 更新 {} / 跳过 {}（按索引条目）",
        report.inserted, report.updated, report.skipped));
    let counts = report.counts;
    let stats = store.checked_stats().map_err(|e| e.to_string())?;
    Ok(BankMergeResultDto {
        added_exam: counts.get("exam").copied().unwrap_or(0),
        added_quiz: counts.get("quiz").copied().unwrap_or(0),
        added_video: counts.get("video").copied().unwrap_or(0),
        stats,
    })
}

#[tauri::command]
fn bank_export(state: State<'_, AppState>) -> Result<BankStats, String> {
    let cfg = read_loaded_config(&state.config_path);
    let dir = resolve_bank_dir(&cfg.tiku.bank_dir, &state.project_root, false);
    let store = BankStore::new(dir, None);
    store
        .export_index_files()
        .map_err(|e| format!("导出题库索引失败: {e}"))?;
    logger().info(&format!(
        "已刷新导出 CSV 与 Merged JSON 至 {}",
        store.bank_dir.display()
    ));
    Ok(store.stats())
}

#[tauri::command]
fn auth_get_status(state: State<'_, AppState>) -> AuthStatusDto {
    let cfg = read_loaded_config(&state.config_path);
    build_auth_dto(&cfg)
}

#[tauri::command]
fn auth_save(
    state: State<'_, AppState>,
    username: String,
    password: String,
) -> Result<AuthStatusDto, String> {
    if !is_supported() {
        return Err("当前系统不支持 Windows 凭据管理器。".to_string());
    }
    let u = username.trim();
    if u.is_empty() || password.is_empty() {
        return Err("账号与密码均不能为空。".to_string());
    }
    let cfg = read_loaded_config(&state.config_path);
    save_credential(u, &password, &cfg.common.profile, None)
        .map_err(|e| format!("保存 Windows 凭据失败: {e}"))?;
    logger().info(&format!(
        "已将账号 {} 加密保存至 Windows 凭据管理器（项目目录零明文）",
        mask_username(u)
    ));
    Ok(build_auth_dto(&cfg))
}

#[tauri::command]
fn auth_clear(state: State<'_, AppState>) -> Result<AuthStatusDto, String> {
    let cfg = read_loaded_config(&state.config_path);
    let deleted = delete_credential_checked(&cfg.common.profile, None)
        .map_err(|e| e.to_string())?;
    let status = build_auth_dto(&cfg);
    if status.saved {
        return Err("清除后检测到凭据仍然存在，请重试。".to_string());
    }
    logger().info(if deleted { "已清除当前档案对应的 Windows 加密凭据。" }
                  else { "当前档案没有已保存的凭据。" });
    Ok(status)
}

#[tauri::command]
fn clear_logs(state: State<'_, AppState>) {
    state.logs.lock().unwrap().clear();
}

fn main() {
    let (project_root, config_path) = resolve_project_root();
    let cfg = read_loaded_config(&config_path);
    if cfg.common.file_log {
        let log_dir = project_root.join("logs");
        configure_logging(false, Some(&log_dir), &cfg.common.profile);
    }

    let logs = Arc::new(Mutex::new(VecDeque::<LogEntry>::with_capacity(MAX_LOG_RING)));
    let logs_for_sink = Arc::clone(&logs);

    let app_state = AppState {
        project_root,
        config_path,
        logs,
        active_task: Arc::new(Mutex::new(None)),
    };

    tauri::Builder::default()
        .manage(app_state)
        .setup(move |app| {
            let handle = app.handle().clone();
            let ring = Arc::clone(&logs_for_sink);
            set_log_listener(Some(Box::new(move |level, ts, msg| {
                let lvl = match level {
                    LogLevel::Debug => "DEBUG",
                    LogLevel::Info => "INFO",
                    LogLevel::Warn => "WARN",
                    LogLevel::Error => "ERROR",
                };
                push_ui_log(&handle, &ring, lvl, ts, msg);
            })));
            // Keep main window focused and ready
            if let Some(win) = app.get_webview_window("main") {
                let _ = win.set_title("超星学习控制台");
            }
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            get_app_state,
            run_net_check,
            fetch_course_status,
            start_study,
            run_plan_a_bridge,
            cancel_active_task,
            bank_get_stats,
            bank_search,
            bank_merge,
            bank_export,
            auth_get_status,
            auth_save,
            auth_clear,
            clear_logs,
        ])
        .run(tauri::generate_context!())
        .expect("error while running ChaoxingDesktop Tauri application");
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(tag: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let dir = env::temp_dir().join(format!("cx_desktop_test_{tag}_{nanos}"));
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn resolve_root_prefers_exe_dir_config() {
        let outer = make_temp_dir("outer");
        let inner = outer.join("portable (v1.0.3)");
        fs::create_dir_all(&inner).unwrap();
        fs::write(outer.join("config.ini"), "[common]\n").unwrap();
        fs::write(inner.join("config.ini"), "[common]\n").unwrap();
        let fake_exe = inner.join("ChaoxingDesktop-Graphite-Full.exe");
        let (root, cfg) = resolve_project_root_from(Some(&fake_exe), Some(&outer));
        assert_eq!(root, inner);
        assert_eq!(cfg, inner.join("config.ini"));
        let _ = fs::remove_dir_all(&outer);
    }

    #[test]
    fn resolve_root_locks_to_standalone_runtime_without_config() {
        let outer = make_temp_dir("standalone");
        let inner = outer.join("installed");
        fs::create_dir_all(inner.join("runtime")).unwrap();
        fs::write(outer.join("config.ini"), "[common]\n").unwrap();
        fs::write(inner.join("runtime").join("python.exe"), b"").unwrap();
        fs::write(inner.join("main.py"), b"").unwrap();
        let fake_exe = inner.join("ChaoxingDesktop-Graphite-Full.exe");
        let (root, cfg) = resolve_project_root_from(Some(&fake_exe), Some(&outer));
        assert_eq!(root, inner);
        assert_eq!(cfg, inner.join("config.ini"));
        let _ = fs::remove_dir_all(&outer);
    }

    #[test]
    fn resolve_root_falls_back_to_exe_dir_on_clean_machine() {
        let dir = make_temp_dir("clean_pc");
        let fake_exe = dir.join("ChaoxingDesktop.exe");
        let (root, cfg) = resolve_project_root_from(Some(&fake_exe), None);
        assert_eq!(root, dir);
        assert_eq!(cfg, dir.join("config.ini"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn build_python_study_args_preserves_browser_and_flags() {
        let mut cfg = LoadedConfig::default();
        cfg.common.speed = 1.0;
        cfg.common.jobs = 1;
        cfg.common.video_mode = "browser_silent".to_string();
        cfg.common.notopen_action = "continue".to_string();
        cfg.common.auto_sign = true;
        cfg.common.add_learning_count = true;
        cfg.common.target_count = 45;
        cfg.exam.enabled = false;
        let params = StudyParams {
            course_list: Some("255753034".to_string()),
            speed: Some(1.0),
            jobs: Some(1),
            video_mode: Some("browser_silent".to_string()),
            mode: Some("safe".to_string()),
            notopen_action: Some("continue".to_string()),
            auto_sign: Some(true),
            run_exam_after: Some(false),
            add_learning_count: Some(true),
            target_count: Some(45),
            proxy: Some("http://127.0.0.1:7890".to_string()),
        };
        let args = build_python_study_args(&cfg, &params);
        assert_eq!(args[0], "study");
        assert!(args.windows(2).any(|w| w == ["-l", "255753034"]));
        assert!(args.windows(2).any(|w| w == ["--video-mode", "browser_silent"]));
        assert!(!args.iter().any(|a| a == "--mode"));
        assert!(args.iter().any(|a| a == "--auto-sign"));
        assert!(args.iter().any(|a| a == "--no-exam"));
        assert!(args.windows(2).any(|w| w == ["--target-count", "45"]));
        assert!(args.windows(2).any(|w| w == ["--proxy", "http://127.0.0.1:7890"]));
    }
}
