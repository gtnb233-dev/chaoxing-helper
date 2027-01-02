use std::collections::HashSet;
use std::env;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, ExitCode};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::{Duration, Instant};

use clap::{Parser, Subcommand};
use cx_native::answer::TikuLocal;
use cx_native::bank_store::{resolve_bank_dir, BankStore};
use cx_native::base::{Account, Chaoxing, ChaoxingOptions, Endpoints};
use cx_native::cli_menu::run_menu;
use cx_native::config::{load_config_file, split_course_list, LoadedConfig};
use cx_native::cookies::SessionManager;
use cx_native::cred_store::{
    build_target_name, delete_credential, is_supported, load_credential, mask_username,
    save_credential,
};
use cx_native::device_profile::{
    account_profile_id, check_exit_ip_guard, AccountProcessLock, ProfileManager,
};
use cx_native::direct_net::{
    detect_physical_lan_ipv4, system_dns_is_fake_ip, DirectNetManager, CHAOXING_DIRECT_HOSTS,
};
use cx_native::logger::{configure_logging, logger};
use cx_native::progress::exit_code;
use cx_native::runner::{
    course_progress_typed, dedupe_courses, filter_courses, format_status_lines, run_study_pipeline,
};
use cx_native::scheduler::CancelToken;

#[derive(Parser, Debug)]
#[command(
    name = "cx-native",
    version,
    about = "Chaoxing Helper Rust 原生核心（Stage 4.1 协议全栈 + Plan A 浏览器双轨桥接）"
)]
struct Cli {
    /// 配置文件路径（默认 config.ini）
    #[arg(short = 'c', long = "config", global = true)]
    config: Option<PathBuf>,

    /// 指定凭据/档案别名
    #[arg(long = "profile", global = true)]
    profile: Option<String>,

    /// 临时手机号账号（不落盘，须与 -p 同用）
    #[arg(short = 'u', long = "username", global = true)]
    username: Option<String>,

    /// 临时登录密码（不落盘，须与 -u 同用）
    #[arg(short = 'p', long = "password", global = true)]
    password: Option<String>,

    /// 专属代理 URL（本次内存覆盖）
    #[arg(long = "proxy", global = true)]
    proxy: Option<String>,

    /// 开启 DEBUG 日志
    #[arg(short = 'v', long = "verbose", global = true)]
    verbose: bool,

    /// 禁用 Plan A 自动桥接便携 Python 浏览器层（强制纯原生独立模式）
    #[arg(long = "no-bridge", global = true)]
    no_bridge: bool,

    #[command(subcommand)]
    command: Option<Commands>,
}

#[derive(Subcommand, Debug)]
enum Commands {
    /// 查询平台真实任务点进度与进度条
    Status {
        /// 课程 ID 列表（逗号分隔或 all）
        #[arg(short = 'l', long = "list")]
        list: Option<String>,
    },
    /// 单课串行自动学习（顺序解锁 + 403 自动恢复 + 章节作业 + 弹题 + 直播）
    Study {
        #[arg(short = 'l', long = "list")]
        list: Option<String>,
        #[arg(short = 's', long = "speed")]
        speed: Option<f64>,
        #[arg(short = 'j', long = "jobs")]
        jobs: Option<usize>,
        #[arg(long = "mode")]
        mode: Option<String>,
        #[arg(long = "video-mode")]
        video_mode: Option<String>,
        #[arg(short = 'a', long = "notopen-action")]
        notopen_action: Option<String>,
        #[arg(long = "retry-interval")]
        retry_interval: Option<f64>,
        #[arg(long = "auto-sign")]
        auto_sign: bool,
        #[arg(long = "no-exam")]
        no_exam: bool,
        #[arg(long = "add-learning-count")]
        add_learning_count: bool,
        #[arg(long = "target-count")]
        target_count: Option<i64>,
    },
    /// 在线考试（Plan A 自动桥接便携 Python 浏览器层；--no-bridge 时退出码 2）
    Exam {
        #[arg(trailing_var_arg = true, allow_hyphen_values = true)]
        args: Vec<String>,
    },
    /// 本地题库中心（stats / search / merge / export / harvest）
    Bank {
        #[arg(default_value = "stats")]
        action: String,
        #[arg(trailing_var_arg = true)]
        args: Vec<String>,
    },
    /// 管理 Windows 凭据管理器加密账密
    Auth {
        #[arg(default_value = "status")]
        action: String,
    },
    /// 启动极简交互式控制台菜单
    Menu,
    /// 校验配置文件解析结果
    CheckConfig,
    /// 检测 FlClash TUN Fake-IP、物理网卡绑定与 AliDNS DoH 并发解析耗时
    NetCheck,
}

fn default_config_path(cli_cfg: Option<&PathBuf>) -> PathBuf {
    if let Some(p) = cli_cfg {
        return p.clone();
    }
    let cwd_cfg = PathBuf::from("config.ini");
    // 与 cx.cmd（便携 Python 的 DEFAULT_CONFIG=脚本目录\config.ini）保持一致：
    // 先按可执行文件位置向上定位程序目录里的 config.ini（native\target\release 下需向上 4 层），
    // 再回退当前工作目录的 config.ini，避免 cx-fast.cmd 在别的目录被调用时读不到配置。
    if let Ok(exe) = env::current_exe() {
        for anc in exe.ancestors().skip(1).take(6) {
            let cand = anc.join("config.ini");
            if cand.is_file() {
                return cand;
            }
        }
    }
    if cwd_cfg.is_file() {
        return cwd_cfg;
    }
    cwd_cfg
}

fn resolve_account(cli: &Cli, profile: &str, use_cookies: bool) -> Result<Account, String> {
    let cli_u = cli.username.as_deref().unwrap_or("").trim().to_string();
    let cli_p = cli.password.as_deref().unwrap_or("").to_string();
    if cli_u.is_empty() != cli_p.is_empty() {
        return Err(
            "命令行指定临时账号时必须同时提供 -u 与 -p，已拒绝静默回退已存凭据。".to_string(),
        );
    }
    // Always pop one-shot env credentials so child processes never inherit them
    let env_u = env::var("CX_RUN_USER").unwrap_or_default().trim().to_string();
    let env_p = env::var("CX_RUN_PASS").unwrap_or_default();
    env::remove_var("CX_RUN_USER");
    env::remove_var("CX_RUN_PASS");

    if cli_u.is_empty() && (env_u.is_empty() != env_p.is_empty()) {
        return Err(
            "一次性环境变量 CX_RUN_USER 与 CX_RUN_PASS 必须同时设置，已拒绝静默回退已存凭据。"
                .to_string(),
        );
    }
    if !cli_u.is_empty() {
        return Ok(Account {
            username: cli_u,
            password: cli_p,
        });
    }
    if !env_u.is_empty() {
        return Ok(Account {
            username: env_u,
            password: env_p,
        });
    }
    if !use_cookies {
        if let Some((u, p)) = load_credential(profile, None) {
            logger().info(&format!(
                "已从 Windows 凭据管理器读取账号: {}",
                mask_username(&u)
            ));
            return Ok(Account {
                username: u,
                password: p,
            });
        }
        return Err("未找到已保存凭据，请先运行 cx-native auth set -u <账号> -p <密码> 或使用 -u/-p。".to_string());
    }
    Ok(Account::default())
}

struct SessionSetup {
    session: Arc<SessionManager>,
    lock: Option<AccountProcessLock>,
    profile_id: String,
    profiles_dir: Option<PathBuf>,
}

fn setup_session_and_profile(
    cfg: &LoadedConfig,
    account: &Account,
    project_root: &Path,
    cli_proxy: Option<&str>,
    query_only: bool,
) -> Result<SessionSetup, String> {
    let sess = Arc::new(SessionManager::new(DirectNetManager::global().clone()));
    let effective_proxy = cli_proxy
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(cfg.common.proxy_url.as_str());
    let use_env = if cli_proxy.is_some() {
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
        let use_cfg_default = cli_proxy.is_none() && !has_existing && !query_only;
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
            if let Some(cp) = cli_proxy.map(str::trim).filter(|s| !s.is_empty()) {
                prof.proxy_mode = "custom".to_string();
                prof.proxy_url = cp.to_string();
            }
            profile_id = prof.profile_id.clone();
            profiles_dir = Some(pm.profiles_dir.clone());
            if !query_only {
                let mut lk = AccountProcessLock::new(&pm.profiles_dir, &prof.profile_id);
                if let Err(msg) = lk.acquire() {
                    return Err(msg);
                }
                lock_opt = Some(lk);
            }
            sess.set_active_profile(Some(prof));
        }
    }
    Ok(SessionSetup {
        session: sess,
        lock: lock_opt,
        profile_id,
        profiles_dir,
    })
}

fn prompt_line(prompt: &str) -> Option<String> {
    print!("{prompt}");
    let _ = io::stdout().flush();
    let mut s = String::new();
    let n = io::stdin().read_line(&mut s).ok()?;
    if n == 0 && s.is_empty() {
        return None;
    }
    Some(s.trim().to_string())
}

#[cfg(windows)]
fn prompt_password(prompt: &str) -> Option<String> {
    const STD_INPUT_HANDLE: u32 = (-10i32) as u32;
    const ENABLE_ECHO_INPUT: u32 = 0x0004;
    extern "system" {
        fn GetStdHandle(nStdHandle: u32) -> isize;
        fn GetConsoleMode(hConsoleHandle: isize, lpMode: *mut u32) -> i32;
        fn SetConsoleMode(hConsoleHandle: isize, dwMode: u32) -> i32;
    }
    struct EchoGuard {
        handle: isize,
        orig_mode: u32,
    }
    impl Drop for EchoGuard {
        fn drop(&mut self) {
            unsafe {
                SetConsoleMode(self.handle, self.orig_mode);
            }
        }
    }

    print!("{prompt}");
    let _ = io::stdout().flush();
    let handle = unsafe { GetStdHandle(STD_INPUT_HANDLE) };
    let mut orig_mode: u32 = 0;
    let is_console = handle != 0
        && handle != -1
        && unsafe { GetConsoleMode(handle, &mut orig_mode) != 0 };
    let _guard = if is_console {
        unsafe {
            SetConsoleMode(handle, orig_mode & !ENABLE_ECHO_INPUT);
        }
        Some(EchoGuard { handle, orig_mode })
    } else {
        None
    };

    let mut s = String::new();
    let n = io::stdin().read_line(&mut s).ok()?;
    if is_console {
        println!();
    }
    if n == 0 && s.is_empty() {
        return None;
    }
    // Preserve leading/trailing spaces inside passwords; strip only line endings.
    Some(s.trim_end_matches(['\r', '\n']).to_string())
}

#[cfg(not(windows))]
fn prompt_password(prompt: &str) -> Option<String> {
    print!("{prompt}");
    let _ = io::stdout().flush();
    let mut s = String::new();
    let n = io::stdin().read_line(&mut s).ok()?;
    if n == 0 && s.is_empty() {
        return None;
    }
    Some(s.trim_end_matches(['\r', '\n']).to_string())
}

static ACTIVE_CANCEL: OnceLock<Mutex<Option<CancelToken>>> = OnceLock::new();

#[cfg(windows)]
fn install_ctrl_c_handler(cancel: CancelToken) {
    extern "system" {
        fn SetConsoleCtrlHandler(
            handler: Option<unsafe extern "system" fn(u32) -> i32>,
            add: i32,
        ) -> i32;
    }
    unsafe extern "system" fn ctrl_handler(ctrl_type: u32) -> i32 {
        if matches!(ctrl_type, 0 | 1 | 2) {
            if let Some(slot) = ACTIVE_CANCEL.get() {
                if let Ok(guard) = slot.lock() {
                    if let Some(ref tok) = *guard {
                        tok.cancel();
                        return 1;
                    }
                }
            }
        }
        0
    }
    static REGISTERED: OnceLock<()> = OnceLock::new();
    let slot = ACTIVE_CANCEL.get_or_init(|| Mutex::new(None));
    *slot.lock().unwrap() = Some(cancel);
    REGISTERED.get_or_init(|| unsafe {
        let _ = SetConsoleCtrlHandler(Some(ctrl_handler), 1);
    });
}

#[cfg(not(windows))]
fn install_ctrl_c_handler(_cancel: CancelToken) {}

/// Plan A dual-track bridge: delegates browser/exam/harvest tasks to the untouched
/// portable Python Oracle (`runtime\python.exe main.py`) when available and not disabled.
fn try_bridge_python(
    project_root: &Path,
    cfg_path: &Path,
    cli: &Cli,
    sub_args: &[String],
    one_shot_creds: Option<(&str, &str)>,
) -> Option<i32> {
    if cli.no_bridge {
        return None;
    }
    let mut bridge_root: Option<PathBuf> = None;
    let mut candidates: Vec<PathBuf> = vec![project_root.to_path_buf()];
    if let Ok(cwd) = std::env::current_dir() {
        candidates.push(cwd);
    }
    if let Ok(exe) = std::env::current_exe() {
        for anc in exe.ancestors().take(6) {
            candidates.push(anc.to_path_buf());
        }
    }
    for cand in candidates {
        if cand.join("runtime").join("python.exe").is_file() && cand.join("main.py").is_file() {
            bridge_root = Some(cand);
            break;
        }
    }
    let root = bridge_root?;
    let py_bin = root.join("runtime").join("python.exe");
    let main_py = root.join("main.py");

    let mut cmd = Command::new(&py_bin);
    cmd.current_dir(&root)
        .env_remove("PYTHONHOME")
        .env_remove("PYTHONPATH")
        .env("PYTHONNOUSERSITE", "1")
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8")
        .arg("-u")
        .arg("-B")
        .arg(&main_py)
        .arg("-c")
        .arg(cfg_path);

    if let Some(ref prof) = cli.profile {
        if !prof.trim().is_empty() {
            cmd.arg("--profile").arg(prof.trim());
        }
    }
    if let Some(ref px) = cli.proxy {
        if !px.trim().is_empty() {
            cmd.arg("--proxy").arg(px.trim());
        }
    }
    if cli.verbose {
        cmd.arg("-v");
    }
    if let Some((u, p)) = one_shot_creds {
        if !u.is_empty() && !p.is_empty() {
            cmd.env("CX_RUN_USER", u).env("CX_RUN_PASS", p);
        }
    }
    for a in sub_args {
        cmd.arg(a);
    }

    match cmd.status() {
        Ok(st) => Some(st.code().unwrap_or(1)),
        Err(e) => {
            eprintln!("[Plan A 双轨桥接] 启动便携 Python 浏览器层失败: {e}");
            Some(2)
        }
    }
}

fn validate_cli_creds_pair(cli: &Cli) -> Result<Option<(String, String)>, String> {
    let u = cli.username.as_deref().unwrap_or("").trim().to_string();
    let p = cli.password.as_deref().unwrap_or("").to_string();
    if u.is_empty() != p.is_empty() {
        return Err(
            "命令行指定临时账号时必须同时提供 -u 与 -p，已拒绝静默回退已存凭据。".to_string(),
        );
    }
    if !u.is_empty() {
        Ok(Some((u, p)))
    } else {
        Ok(None)
    }
}

fn main() -> ExitCode {
    let cli = Cli::parse();
    let cfg_path = default_config_path(cli.config.as_ref());
    let project_root = cfg_path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| env::current_dir().unwrap_or_else(|_| PathBuf::from(".")));

    let mut cfg = if cfg_path.is_file() {
        match load_config_file(&cfg_path) {
            Ok(c) => c,
            Err(e) => {
                eprintln!("读取配置失败: {e}");
                return ExitCode::from(2);
            }
        }
    } else {
        LoadedConfig::default()
    };

    if let Some(ref p) = cli.profile {
        if !p.trim().is_empty() {
            cfg.common.profile = p.trim().to_string();
            cfg.common.device_isolation = true;
        }
    }
    if cfg.common.stripped_plaintext_creds {
        logger().warning(
            "检测到配置文件存在明文账密，已自动忽略。请使用 cx-native auth set 保存到 Windows 凭据管理器。",
        );
    }

    match cli.command {
        Some(Commands::Auth { ref action }) => {
            if !is_supported() {
                eprintln!("当前平台不支持 Windows 凭据管理器。");
                return ExitCode::from(2);
            }
            let profile = cfg.common.profile.as_str();
            let target = build_target_name(profile);
            match action.trim().to_ascii_lowercase().as_str() {
                "status" => {
                    match load_credential(profile, None) {
                        Some((u, _)) => println!(
                            "已保存 Windows 加密凭据 [{}] -> 账号: {}",
                            target,
                            mask_username(&u)
                        ),
                        None => println!(
                            "未保存 Windows 凭据 [{}]（运行 cx-native auth set 进行加密保存）",
                            target
                        ),
                    }
                    ExitCode::SUCCESS
                }
                "set" => {
                    let u = cli
                        .username
                        .clone()
                        .or_else(|| prompt_line("学习通账号: "))
                        .unwrap_or_default();
                    let p = cli
                        .password
                        .clone()
                        .or_else(|| prompt_password("登录密码（隐藏输入）: "))
                        .unwrap_or_default();
                    if u.trim().is_empty() || p.is_empty() {
                        eprintln!("账号和密码不能为空。");
                        return ExitCode::from(2);
                    }
                    match save_credential(u.trim(), &p, profile, None) {
                        Ok(_) => {
                            println!(
                                "已加密保存到 Windows 凭据管理器 [{}] -> 账号: {}（项目目录零明文）",
                                target,
                                mask_username(u.trim())
                            );
                            ExitCode::SUCCESS
                        }
                        Err(e) => {
                            eprintln!("保存失败: {e}");
                            ExitCode::from(1)
                        }
                    }
                }
                "clear" => {
                    let removed = delete_credential(profile, None);
                    if removed {
                        println!("已清除 Windows 凭据 [{target}]。");
                    } else {
                        println!("未找到可清除的凭据 [{target}]。");
                    }
                    ExitCode::SUCCESS
                }
                other => {
                    println!("未知 auth 子动作: {other}（支持 status / set / clear）");
                    ExitCode::from(2)
                }
            }
        }
        Some(Commands::CheckConfig) => {
            println!(
                "Config OK | jobs={} speed={} video_mode={} bank_dir={} exam_enabled={}",
                cfg.common.jobs,
                cfg.common.speed,
                cfg.common.video_mode,
                cfg.tiku.bank_dir,
                cfg.exam.enabled
            );
            ExitCode::SUCCESS
        }
        Some(Commands::NetCheck) => {
            let t0 = Instant::now();
            let fake = system_dns_is_fake_ip();
            let t_nic0 = Instant::now();
            let nic = detect_physical_lan_ipv4();
            let nic_ms = t_nic0.elapsed().as_millis();
            let mgr = DirectNetManager::global();
            let (lan, cnt) = mgr.ensure_ready();
            let total_ms = t0.elapsed().as_millis();
            println!(
                "NetCheck | fake_ip={} nic={:?} (nic_ms={}ms) bypass_lan={:?} resolved={}/{} total_ms={}ms",
                fake,
                nic,
                nic_ms,
                lan,
                cnt,
                CHAOXING_DIRECT_HOSTS.len(),
                total_ms
            );
            ExitCode::SUCCESS
        }
        Some(Commands::Bank { ref action, ref args }) => {
            let bank_dir = resolve_bank_dir(&cfg.tiku.bank_dir, &project_root, false);
            let store = BankStore::new(bank_dir.clone(), None);
            match action.trim().to_ascii_lowercase().as_str() {
                "stats" => {
                    let st = store.stats();
                    println!("唯一本地主库目录: {}", st.bank_dir);
                    println!(
                        "考试题库: {} 题 | 章节题库: ID={} / 题干={} | 视频弹题: {} 题 | 待补缺题: {} 题",
                        st.exam_count, st.quiz_by_id, st.quiz_by_title, st.video_count, st.missing_count
                    );
                    ExitCode::SUCCESS
                }
                "search" => {
                    let q = args.join(" ").trim().to_string();
                    if q.is_empty() {
                        println!("请提供搜索关键词，例如: cx-native bank search 思考帽");
                        return ExitCode::from(2);
                    }
                    let hits = store.search_all(&q);
                    println!("检索 \"{}\" 命中 {} 条（展示前 20 条）：", q, hits.len());
                    for (idx, hit) in hits.iter().take(20).enumerate() {
                        let preview: String = hit.key.chars().take(70).collect();
                        println!("  {:02}. [{}] {}", idx + 1, hit.source, preview);
                        println!("      答案 => {}", hit.answer);
                    }
                    ExitCode::SUCCESS
                }
                "export" => match store.export_index_files() {
                    Ok(meta) => {
                        println!("已刷新导出 CSV 与 Merged JSON: {meta}");
                        ExitCode::SUCCESS
                    }
                    Err(e) => {
                        eprintln!("导出失败: {e}");
                        ExitCode::from(1)
                    }
                },
                "merge" => {
                    let src = args
                        .first()
                        .map(|s| s.trim().trim_matches('"'))
                        .unwrap_or("");
                    if src.is_empty() || !Path::new(src).exists() {
                        println!("请提供有效的外部题库目录或 JSON 路径，例如: cx-native bank merge D:\\other_bank");
                        return ExitCode::from(2);
                    }
                    match store.merge_external_bank(Path::new(src), false) {
                        Ok(counts) => {
                            println!(
                                "合并完成 ({}): 考试+{} 章节+{} 视频弹题+{}",
                                bank_dir.display(),
                                counts.get("exam").copied().unwrap_or(0),
                                counts.get("quiz").copied().unwrap_or(0),
                                counts.get("video").copied().unwrap_or(0),
                            );
                            ExitCode::SUCCESS
                        }
                        Err(e) => {
                            eprintln!("合并失败: {e}");
                            ExitCode::from(1)
                        }
                    }
                }
                "harvest" => {
                    let creds = match validate_cli_creds_pair(&cli) {
                        Ok(c) => c,
                        Err(msg) => {
                            eprintln!("{msg}");
                            return ExitCode::from(2);
                        }
                    };
                    let mut fwd = vec!["bank".to_string(), "harvest".to_string()];
                    fwd.extend(args.iter().cloned());
                    if let Some(code) = try_bridge_python(
                        &project_root,
                        &cfg_path,
                        &cli,
                        &fwd,
                        creds.as_ref().map(|(u, p)| (u.as_str(), p.as_str())),
                    ) {
                        return ExitCode::from(code as u8);
                    }
                    eprintln!(
                        "bank harvest 包含在线考卷浏览器查卷（Plan A 浏览器层）；未检测到便携 Python 运行时或已传入 --no-bridge，请使用 cx.cmd bank harvest。"
                    );
                    ExitCode::from(2)
                }
                other => {
                    println!(
                        "未知 bank 子动作: {other}（支持 stats / search / harvest / merge / export）"
                    );
                    ExitCode::from(2)
                }
            }
        }
        Some(Commands::Exam { ref args }) => {
            let creds = match validate_cli_creds_pair(&cli) {
                Ok(c) => c,
                Err(msg) => {
                    eprintln!("{msg}");
                    return ExitCode::from(2);
                }
            };
            let mut fwd = vec!["exam".to_string()];
            fwd.extend(args.iter().cloned());
            if let Some(code) = try_bridge_python(
                &project_root,
                &cfg_path,
                &cli,
                &fwd,
                creds.as_ref().map(|(u, p)| (u.as_str(), p.as_str())),
            ) {
                return ExitCode::from(code as u8);
            }
            let act_desc = args.first().map(String::as_str).unwrap_or("pending");
            eprintln!(
                "exam {} 属于浏览器/自动交卷层（Plan A 浏览器层）；未检测到便携 Python 运行时或已传入 --no-bridge，绝不静默跳过考试，请使用 cx.cmd exam {}。",
                act_desc, act_desc
            );
            ExitCode::from(2)
        }
        Some(Commands::Status { ref list }) => {
            if cli.verbose || cfg.common.file_log {
                let log_dir = cfg.common.file_log.then(|| project_root.join("logs"));
                configure_logging(cli.verbose, log_dir.as_deref(), &cfg.common.profile);
            }
            let account = match resolve_account(&cli, &cfg.common.profile, cfg.common.use_cookies) {
                Ok(a) => a,
                Err(msg) => {
                    logger().warning(&msg);
                    return ExitCode::from(2);
                }
            };
            let setup = match setup_session_and_profile(
                &cfg,
                &account,
                &project_root,
                cli.proxy.as_deref(),
                true,
            ) {
                Ok(s) => s,
                Err(msg) => {
                    logger().warning(&msg);
                    return ExitCode::from(2);
                }
            };
            let sess = setup.session;
            let cancel = CancelToken::new();
            install_ctrl_c_handler(cancel.clone());
            let cx = Chaoxing::new(
                account,
                None,
                ChaoxingOptions {
                    project_root: project_root.clone(),
                    ..ChaoxingOptions::default()
                },
                Endpoints::default(),
                Some(Arc::clone(&sess)),
                cancel,
            );
            let st = cx.login(cfg.common.use_cookies);
            if !st.status {
                logger().warning(&st.msg);
                sess.clear();
                return ExitCode::from(2);
            }
            let mut courses = match cx.get_course_list() {
                Ok(c) => dedupe_courses(c),
                Err(e) => {
                    logger().warning(&format!("进度查询失败: {e}"));
                    sess.clear();
                    return ExitCode::from(2);
                }
            };
            if let Some(ref raw_l) = list {
                let want = split_course_list(raw_l);
                if !want.is_empty()
                    && !(want.len() == 1 && matches!(want[0].to_ascii_lowercase().as_str(), "all" | "*"))
                {
                    let set: HashSet<&str> = want.iter().map(String::as_str).collect();
                    courses.retain(|c| set.contains(c.course_id.as_str()));
                }
            }
            let records = match cx.get_platform_job_progress(&courses) {
                Ok(r) => r,
                Err(e) => {
                    logger().warning(&format!("进度查询失败: {e}"));
                    sess.clear();
                    return ExitCode::from(2);
                }
            };
            let rows = course_progress_typed(&courses, &records);
            for line in format_status_lines(&rows) {
                println!("{line}");
            }
            let code = exit_code(&rows);
            sess.clear();
            ExitCode::from(code as u8)
        }
        Some(Commands::Study {
            ref list,
            speed,
            jobs,
            ref mode,
            ref video_mode,
            ref notopen_action,
            retry_interval,
            auto_sign,
            no_exam,
            add_learning_count,
            target_count,
        }) => {
            if let Some(ref l) = list {
                cfg.common.course_list = Some(split_course_list(l));
            }
            if let Some(s) = speed {
                cfg.common.speed = s;
            }
            if let Some(j) = jobs {
                cfg.common.jobs = j.max(1);
            }
            if let Some(ref vm) = video_mode {
                cfg.common.video_mode = vm.trim().to_ascii_lowercase();
            }
            if let Some(ref na) = notopen_action {
                cfg.common.notopen_action = na.trim().to_string();
            }
            if let Some(ri) = retry_interval {
                cfg.common.retry_interval = ri;
            }
            if auto_sign {
                cfg.common.auto_sign = true;
            }
            if no_exam {
                cfg.exam.enabled = false;
            }
            if add_learning_count {
                cfg.common.add_learning_count = true;
            }
            if let Some(tc) = target_count {
                cfg.common.target_count = tc;
            }
            if let Some(ref m) = mode {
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
                        logger().warning(
                            "已手动切换到极速兼容档（protocol + 多并发），学校严管或人脸抓拍课程存在清零风险",
                        );
                    }
                    _ => {}
                }
            }
            cfg.common.speed = cfg.common.speed.clamp(1.0, 2.0);

            if cli.verbose || cfg.common.file_log {
                let log_dir = cfg.common.file_log.then(|| project_root.join("logs"));
                configure_logging(cli.verbose, log_dir.as_deref(), &cfg.common.profile);
            }

            let account = match resolve_account(&cli, &cfg.common.profile, cfg.common.use_cookies) {
                Ok(a) => a,
                Err(msg) => {
                    logger().error(&msg);
                    return ExitCode::from(2);
                }
            };
            let setup = match setup_session_and_profile(
                &cfg,
                &account,
                &project_root,
                cli.proxy.as_deref(),
                false,
            ) {
                Ok(s) => s,
                Err(msg) => {
                    logger().error(&msg);
                    return ExitCode::from(2);
                }
            };
            let sess = setup.session;
            let profile_lock = setup.lock;
            let profile_id = setup.profile_id;
            let profiles_dir = setup.profiles_dir;

            // Optional pre-study exit IP & multi-account aggregation guard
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
            let cancel = CancelToken::new();
            install_ctrl_c_handler(cancel.clone());
            let one_shot_creds = if cli.username.is_some() && cli.password.is_some() {
                Some((account.username.clone(), account.password.clone()))
            } else {
                None
            };
            let cx = Arc::new(Chaoxing::new(
                account,
                Some(tiku),
                opts,
                Endpoints::default(),
                Some(Arc::clone(&sess)),
                cancel,
            ));

            let st = cx.login(cfg.common.use_cookies);
            if !st.status {
                logger().error(&st.msg);
                sess.clear();
                drop(profile_lock);
                return ExitCode::from(2);
            }
            let all_courses = match cx.get_course_list() {
                Ok(c) => dedupe_courses(c),
                Err(e) => {
                    logger().error(&format!("读取课程列表失败: {e}"));
                    sess.clear();
                    drop(profile_lock);
                    return ExitCode::from(2);
                }
            };
            if all_courses.is_empty() {
                logger().warning("未获取到课程，无法核实进度。");
                sess.clear();
                drop(profile_lock);
                return ExitCode::from(2);
            }
            let course_task = match filter_courses(all_courses, cfg.common.course_list.as_deref()) {
                Ok(c) => c,
                Err(e) => {
                    logger().error(&format!("{e}"));
                    sess.clear();
                    drop(profile_lock);
                    return ExitCode::from(2);
                }
            };
            let code = match run_study_pipeline(Arc::clone(&cx), &course_task, &cfg.common) {
                Ok(c) => c,
                Err(cx_native::error::CxError::TaskCancelled) => {
                    logger().info("已取消。");
                    130
                }
                Err(e) => {
                    logger().error(&format!("{e}"));
                    2
                }
            };
            sess.clear();
            // Release per-account process lock BEFORE handing off to Python exam bridge!
            drop(profile_lock);
            if code == 0 && cfg.exam.enabled {
                let mut fwd = vec!["exam".to_string()];
                if let Some(ref l) = list {
                    if !l.trim().is_empty() {
                        fwd.push("-l".to_string());
                        fwd.push(l.trim().to_string());
                    }
                }
                if let Some(exam_code) = try_bridge_python(
                    &project_root,
                    &cfg_path,
                    &cli,
                    &fwd,
                    one_shot_creds.as_ref().map(|(u, p)| (u.as_str(), p.as_str())),
                ) {
                    return ExitCode::from(exam_code as u8);
                }
                logger().warning(
                    "全部课程刷课已完成；[exam] enabled=true 属于 Plan A 浏览器自动考试层，未检测到便携 Python 运行时或已禁用桥接，请手动运行 cx.cmd exam。",
                );
            }
            ExitCode::from(code as u8)
        }
        Some(Commands::Menu) | None => {
            let code = run_menu(&cfg_path);
            ExitCode::from(code as u8)
        }
    }
}
