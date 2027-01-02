use std::io::{self, Write};
use std::path::Path;
use std::process::Command;

use crate::bank_store::{resolve_bank_dir, BankStore};
use crate::config::load_config_file;
use crate::cred_store::{has_credential, is_supported, load_credential, mask_username};

fn header(title: &str) {
    println!("\n{}", "=".repeat(60));
    println!("  {title}");
    println!("{}", "=".repeat(60));
}

fn read_line(prompt: &str) -> Option<String> {
    print!("{prompt}");
    let _ = io::stdout().flush();
    let mut buf = String::new();
    match io::stdin().read_line(&mut buf) {
        Ok(0) => None,
        Ok(_) => Some(buf.trim().to_string()),
        Err(_) => None,
    }
}

fn run_self_cli(args: &[&str], config_path: &Path) -> i32 {
    let Ok(exe) = std::env::current_exe() else {
        return 2;
    };
    let cfg_s = config_path.to_string_lossy();
    let mut cmd = Command::new(exe);
    cmd.arg("-c").arg(cfg_s.as_ref());
    for a in args {
        cmd.arg(a);
    }
    match cmd.status() {
        Ok(st) => st.code().unwrap_or(1),
        Err(e) => {
            eprintln!("执行子命令失败: {e}");
            1
        }
    }
}

fn cred_badge(config_path: &Path) -> String {
    let (profile, use_cookies) = load_config_file(config_path)
        .map(|c| (c.common.profile, c.common.use_cookies))
        .unwrap_or_default();
    if use_cookies {
        return "Cookie 模式 (use_cookies=true)".to_string();
    }
    if !is_supported() {
        return "不可用".to_string();
    }
    match load_credential(&profile, None) {
        Some((u, _)) => format!("已保存 {}", mask_username(&u)),
        None => "未保存（选 4 加密保存）".to_string(),
    }
}

fn bank_badge(config_path: &Path) -> String {
    let raw_dir = load_config_file(config_path)
        .map(|c| c.tiku.bank_dir)
        .unwrap_or_default();
    let root = config_path.parent().unwrap_or_else(|| Path::new("."));
    let st = BankStore::new(resolve_bank_dir(&raw_dir, root, false), None).stats();
    format!(
        "考试 {} / 章节 {} / 弹题 {}",
        st.exam_count, st.quiz_by_id, st.video_count
    )
}

fn ensure_saved_credential(config_path: &Path) -> bool {
    let (profile, use_cookies) = load_config_file(config_path)
        .map(|c| (c.common.profile, c.common.use_cookies))
        .unwrap_or_default();
    if use_cookies || !is_supported() || has_credential(&profile, None) {
        return true;
    }
    println!("\n尚未在 Windows 凭据管理器保存学习通账号密码。");
    let Some(ans) =
        read_line("是否现在加密保存一次（项目目录零明文，以后免重复输入）？[Y/n]: ")
    else {
        return false;
    };
    if matches!(ans.to_ascii_lowercase().as_str(), "" | "y" | "yes") {
        return run_self_cli(&["auth", "set"], config_path) == 0;
    }
    true
}

fn menu_study_and_exam(config_path: &Path) {
    loop {
        header("一键全自动学习与在线考试");
        let exam_enabled = load_config_file(config_path)
            .map(|c| c.exam.enabled)
            .unwrap_or(false);
        let opt1_desc = if exam_enabled {
            "单课多线程极速刷完课程 + 完成后自动桥接在线考试"
        } else {
            "单课多线程刷完课程（config.ini 当前未开启自动考试）"
        };
        println!("  1. 一键全自动（{opt1_desc}）[默认回车]");
        println!("  2. 仅执行全部待做在线考试 (exam，低覆盖率保草稿，Plan A 桥接)");
        println!("  3. 单科安全重考 (exam retake，自动校验剩余重考与取最高分)");
        println!("  4. 单科续考交卷 (exam resume，不重置进行中试卷)");
        println!("  5. 查卷收割正确答案回主库 (exam harvest)");
        println!("  0. 返回主菜单");
        let Some(sel) = read_line("请选择 [0-5, 直接回车=1]: ") else {
            return;
        };
        if sel == "0" {
            return;
        }
        if sel.is_empty() || sel == "1" {
            if !ensure_saved_credential(config_path) {
                continue;
            }
            let Some(cid) = read_line("课程 ID（直接回车处理 config.ini 全部课程）: ") else {
                continue;
            };
            if cid.is_empty() {
                run_self_cli(&["study"], config_path);
            } else {
                run_self_cli(&["study", "-l", &cid], config_path);
            }
            continue;
        }
        let act = match sel.as_str() {
            "2" => "all",
            "3" => "retake",
            "4" => "resume",
            "5" => "harvest",
            _ => {
                println!("无效选项，请输入 0-5。");
                continue;
            }
        };
        if !ensure_saved_credential(config_path) {
            continue;
        }
        if act == "all" {
            run_self_cli(&["exam", "--pause-on-low-cover"], config_path);
            continue;
        }
        let Some(cid) = read_line("输入课程 ID（留空则依次处理全部课程）: ") else {
            continue;
        };
        let mut owned_args: Vec<String> = vec!["exam".to_string(), act.to_string()];
        if !cid.is_empty() {
            owned_args.push(cid);
        }
        if matches!(act, "retake" | "resume") {
            let Some(force) = read_line("题库覆盖不足时是否强制补全交卷？[y/N]: ") else {
                continue;
            };
            if matches!(force.to_ascii_lowercase().as_str(), "y" | "yes") {
                owned_args.push("--force-submit".to_string());
            }
        }
        let refs: Vec<&str> = owned_args.iter().map(String::as_str).collect();
        run_self_cli(&refs, config_path);
    }
}

fn menu_bank(config_path: &Path) {
    loop {
        header("本地持久化题库中心");
        run_self_cli(&["bank", "stats"], config_path);
        println!("\n  1. 离线关键词搜题");
        println!("  2. 登录收割已交考卷与已批阅测验回主库（Plan A 桥接）");
        println!("  3. 合并外部题库目录或 JSON 文件回主库");
        println!("  4. 刷新导出 CSV 与 Merged JSON");
        println!("  0. 返回主菜单");
        let Some(ch) = read_line("请选择 [0-4]: ") else {
            return;
        };
        if ch.is_empty() || ch == "0" {
            return;
        }
        match ch.as_str() {
            "1" => {
                if let Some(kw) = read_line("请输入题目关键词: ") {
                    if !kw.is_empty() {
                        run_self_cli(&["bank", "search", &kw], config_path);
                    }
                }
            }
            "2" => {
                if ensure_saved_credential(config_path) {
                    run_self_cli(&["bank", "harvest"], config_path);
                }
            }
            "3" => {
                if let Some(src) = read_line("请输入外部题库目录或 JSON 路径: ") {
                    let clean = src.trim_matches('"');
                    if !clean.is_empty() {
                        run_self_cli(&["bank", "merge", clean], config_path);
                    }
                }
            }
            "4" => {
                run_self_cli(&["bank", "export"], config_path);
            }
            _ => println!("无效选项，请输入 0-4。"),
        }
    }
}

fn menu_auth(config_path: &Path) {
    loop {
        header("账号凭据管理（Windows 凭据管理器加密存储）");
        run_self_cli(&["auth", "status"], config_path);
        println!("\n  1. 保存 / 更新学习通账号密码（隐藏输入，零明文落盘）");
        println!("  2. 清除已保存凭据");
        println!("  0. 返回主菜单");
        let Some(ch) = read_line("请选择 [0-2]: ") else {
            return;
        };
        match ch.as_str() {
            "" | "0" => return,
            "1" => {
                run_self_cli(&["auth", "set"], config_path);
            }
            "2" => {
                run_self_cli(&["auth", "clear"], config_path);
            }
            _ => println!("无效选项，请输入 0-2。"),
        }
    }
}

pub fn run_menu(config_path: &Path) -> i32 {
    loop {
        header("超星学习助手 · Plan A 原生双轨控制台");
        println!("  账号凭据: {}", cred_badge(config_path));
        println!("  本地题库: {}", bank_badge(config_path));
        println!("{}", "-".repeat(60));
        println!("  1. 查看全部课程任务点进度");
        println!("  2. 一键全自动学习与在线考试");
        println!("  3. 本地题库中心（统计 / 搜题 / 合并 / 导出）");
        println!("  4. 账号凭据管理（Windows 加密保存 / 清除）");
        println!("  0. 退出");
        let Some(choice) = read_line("\n请选择 [0-4]: ") else {
            println!("\n已退出。");
            return 0;
        };
        match choice.as_str() {
            "0" => return 0,
            "1" => {
                if ensure_saved_credential(config_path) {
                    run_self_cli(&["status"], config_path);
                }
            }
            "2" => menu_study_and_exam(config_path),
            "3" => menu_bank(config_path),
            "4" => menu_auth(config_path),
            _ => println!("无效选项，请输入 0-4。"),
        }
    }
}
