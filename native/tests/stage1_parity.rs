use std::path::PathBuf;
use std::process::Command;
use std::sync::{
    atomic::{AtomicUsize, Ordering},
    Arc, Mutex,
};
use std::time::{Duration, Instant};

use cx_native::cipher::{aes_encrypt_b64, video_enc};
use cx_native::config::{load_config_file, load_config_from_str};
use cx_native::cred_store::{
    build_target_name, delete_credential, has_credential, is_supported, load_credential,
    mask_username, save_credential,
};
use cx_native::error::CxError;
use cx_native::process::{pending_sign_activities, sec2time, sign_succeeded};
use cx_native::progress::{course_progress, exit_code, parse_progress};
use cx_native::scheduler::{run_tasks, validate_concurrency, CancelToken, ChapterResult, ChapterTask};
use serde_json::Value;

fn project_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("native/ should live under project root")
        .to_path_buf()
}

fn load_stage1_golden() -> Value {
    let p = project_root()
        .join("parity_fixtures")
        .join("stage1_primitives.json");
    let raw = std::fs::read_to_string(&p)
        .unwrap_or_else(|e| panic!("failed to read {}: {e}", p.display()));
    serde_json::from_str(&raw).expect("valid golden json")
}

#[test]
fn golden_aes_and_video_enc_exact_parity() {
    let g = load_stage1_golden();
    let aes_vecs = g["aes_vectors"].as_array().unwrap();
    assert!(!aes_vecs.is_empty());
    for item in aes_vecs {
        let pt = item["plaintext"].as_str().unwrap();
        let expected = item["ciphertext_b64"].as_str().unwrap();
        assert_eq!(
            aes_encrypt_b64(pt),
            expected,
            "AES mismatch for plaintext={pt:?}"
        );
    }

    let enc_vecs = g["video_enc_vectors"].as_array().unwrap();
    assert!(!enc_vecs.is_empty());
    for item in enc_vecs {
        let got = video_enc(
            item["clazzId"].as_str().unwrap(),
            item["jobid"].as_str().unwrap(),
            item["objectId"].as_str().unwrap(),
            item["playingTime"].as_i64().unwrap(),
            item["duration"].as_i64().unwrap(),
            item["userid"].as_str().unwrap(),
        );
        assert_eq!(got, item["enc"].as_str().unwrap(), "video_enc mismatch");
    }
}

#[test]
fn golden_cred_mask_and_target_exact_parity() {
    let g = load_stage1_golden();
    for item in g["cred_mask_vectors"].as_array().unwrap() {
        let inp = item["input"].as_str().unwrap();
        let exp = item["expected"].as_str().unwrap();
        assert_eq!(mask_username(inp), exp, "mask_username mismatch for {inp:?}");
    }
    for item in g["cred_target_vectors"].as_array().unwrap() {
        let prof = item["profile"].as_str().unwrap();
        let exp = item["expected"].as_str().unwrap();
        assert_eq!(
            build_target_name(prof),
            exp,
            "build_target_name mismatch for {prof:?}"
        );
    }
}

#[test]
fn golden_progress_and_exit_code_exact_parity() {
    let g = load_stage1_golden();
    for item in g["progress_vectors"].as_array().unwrap() {
        let rec = &item["record"];
        let rec_opt = if rec.is_null() { None } else { Some(rec) };
        let got = parse_progress(rec_opt);
        assert_eq!(got.status.as_code_name(), item["status"].as_str().unwrap());
        assert_eq!(got.status.as_zh(), item["status_zh"].as_str().unwrap());
        assert_eq!(got.done, item["done"].as_u64().unwrap());
        assert_eq!(got.total, item["total"].as_u64().unwrap());
        assert_eq!(got.describe(), item["describe"].as_str().unwrap());
    }

    for item in g["exit_code_vectors"].as_array().unwrap() {
        let courses = item["courses"].as_array().unwrap();
        let records = item["records"].as_object();
        let rows = course_progress(courses, records);
        assert_eq!(
            exit_code(&rows),
            item["expected_exit_code"].as_i64().unwrap() as i32,
            "exit_code mismatch for case={}",
            item["name"]
        );
    }
}

#[test]
fn golden_process_sec2time_and_sign_exact_parity() {
    let g = load_stage1_golden();
    for item in g["sec2time_vectors"].as_array().unwrap() {
        let sec = item["seconds"].as_i64().unwrap();
        let exp = item["expected"].as_str().unwrap();
        assert_eq!(sec2time(sec), exp, "sec2time mismatch for {sec}");
    }
    for item in g["sign_succeeded_vectors"].as_array().unwrap() {
        let text = item["text"].as_str();
        let exp = item["expected"].as_bool().unwrap();
        assert_eq!(
            sign_succeeded(text),
            exp,
            "sign_succeeded mismatch for {text:?}"
        );
    }
    let sample = &g["pending_sign_sample"];
    let got = pending_sign_activities(sample["input"].as_array().unwrap());
    let got_json = serde_json::to_value(&got).unwrap();
    assert_eq!(got_json, sample["expected"]);
}

#[test]
fn win_cred_roundtrip_and_python_cross_language_interop() {
    if !is_supported() {
        return;
    }
    let isolated_target = "ChaoxingHelper:__stage1_rust_py_interop_test__";
    let _ = delete_credential("", Some(isolated_target));

    // 1. Rust write -> Rust read -> overwrite -> read
    save_credential("13800138000", "Init@Pass!中文123", "", Some(isolated_target)).unwrap();
    assert!(has_credential("", Some(isolated_target)));
    assert_eq!(
        load_credential("", Some(isolated_target)),
        Some(("13800138000".to_string(), "Init@Pass!中文123".to_string()))
    );

    // 2. Python Oracle reads the exact credential written by Rust
    let root = project_root();
    let py = root.join("runtime").join("python.exe");
    let py_read = Command::new(&py)
        .current_dir(&root)
        .args([
            "-B",
            "-X",
            "utf8",
            "-c",
            "import json; from api.cred_store import load_credential; print(json.dumps(load_credential(target='ChaoxingHelper:__stage1_rust_py_interop_test__'), ensure_ascii=False))",
        ])
        .output()
        .expect("invoke python oracle");
    assert!(
        py_read.status.success(),
        "python read stderr: {}",
        String::from_utf8_lossy(&py_read.stderr)
    );
    let parsed: Vec<String> =
        serde_json::from_slice(&py_read.stdout).expect("valid json tuple from python");
    assert_eq!(parsed, vec!["13800138000", "Init@Pass!中文123"]);

    // 3. Python Oracle overwrites credential -> Rust reads it back identically
    let py_write = Command::new(&py)
        .current_dir(&root)
        .args([
            "-B",
            "-X",
            "utf8",
            "-c",
            "from api.cred_store import save_credential; save_credential('13999990000', 'Py->Rust#Pwd%2026', target='ChaoxingHelper:__stage1_rust_py_interop_test__')",
        ])
        .output()
        .expect("invoke python oracle write");
    assert!(
        py_write.status.success(),
        "python write stderr: {}",
        String::from_utf8_lossy(&py_write.stderr)
    );
    assert_eq!(
        load_credential("", Some(isolated_target)),
        Some(("13999990000".to_string(), "Py->Rust#Pwd%2026".to_string()))
    );

    // 4. Cleanup isolated target
    assert!(delete_credential("", Some(isolated_target)));
    assert!(!has_credential("", Some(isolated_target)));
}

#[test]
fn config_loader_matches_real_config_and_strips_plaintext() {
    let real_cfg = project_root().join("config.ini");
    let loaded = load_config_file(&real_cfg).expect("load real config.ini");
    assert_eq!(loaded.common.jobs, 4);
    assert_eq!(loaded.common.speed, 1.0);
    assert_eq!(loaded.common.video_mode, "protocol");
    assert!(!loaded.common.fast_skip_probe);
    assert!(loaded.common.auto_sequential_unlock);
    assert!(!loaded.common.stripped_plaintext_creds);
    assert_eq!(loaded.tiku.bank_dir, r"E:\Project\chaoxing-bank-local");

    // Plaintext credential stripping & percent literal handling
    let synthetic = "\u{feff}[common]\nusername = 13800001111\npassword = secret%100%\ncourse_list = 101，102; 103\njobs = 2\n[tiku]\nprovider = Local\nbank_dir = D:\\Bank%Test\n";
    let parsed = load_config_from_str(synthetic).expect("parse synthetic ini");
    assert!(parsed.common.stripped_plaintext_creds);
    assert_eq!(
        parsed.common.course_list,
        Some(vec!["101".into(), "102".into(), "103".into()])
    );
    assert_eq!(parsed.tiku.bank_dir, r"D:\Bank%Test");
    assert_eq!(parsed.exam.bank_dir, r"D:\Bank%Test");
}

#[test]
fn scheduler_priority_retry_and_peer_cancel_semantics() {
    assert!(validate_concurrency(0, 1.0).is_err());
    assert!(validate_concurrency(1, -0.1).is_err());
    assert!(validate_concurrency(4, 1.0).is_ok());

    // 1. Ascending priority order with 1 worker + retry
    let order = Arc::new(Mutex::new(Vec::new()));
    let order_cl = Arc::clone(&order);
    let tasks = vec![
        ChapterTask {
            index: 2,
            point: "p2",
            course: "c",
            result: ChapterResult::Pending,
            tries: 0,
        },
        ChapterTask {
            index: 0,
            point: "p0",
            course: "c",
            result: ChapterResult::Pending,
            tries: 0,
        },
        ChapterTask {
            index: 1,
            point: "p1",
            course: "c",
            result: ChapterResult::Pending,
            tries: 0,
        },
    ];
    let done = run_tasks(
        tasks,
        1,
        Duration::from_millis(20),
        CancelToken::new(),
        move |task, _cancel| {
            order_cl.lock().unwrap().push((task.index, task.tries));
            task.tries += 1;
            if task.index == 0 && task.tries == 1 {
                task.result = ChapterResult::NotOpen;
                return Ok(true);
            }
            task.result = ChapterResult::Success;
            Ok(false)
        },
    )
    .expect("run_tasks should succeed");
    assert_eq!(done.len(), 3);
    assert_eq!(*order.lock().unwrap(), vec![(0, 0), (0, 1), (1, 0), (2, 0)]);

    // 2. Peer fatal failure interrupts a long wait immediately
    let started = Instant::now();
    let count = Arc::new(AtomicUsize::new(0));
    let count_cl = Arc::clone(&count);
    let tasks2 = vec![
        ChapterTask {
            index: 0,
            point: "slow",
            course: "c",
            result: ChapterResult::Pending,
            tries: 0,
        },
        ChapterTask {
            index: 1,
            point: "fail",
            course: "c",
            result: ChapterResult::Pending,
            tries: 0,
        },
    ];
    let err = run_tasks(
        tasks2,
        2,
        Duration::from_millis(10),
        CancelToken::new(),
        move |task, cancel| {
            count_cl.fetch_add(1, Ordering::SeqCst);
            if task.index == 0 {
                cancel.wait_or_cancel(Duration::from_secs(10))?;
                Ok(false)
            } else {
                std::thread::sleep(Duration::from_millis(30));
                Err(CxError::BrowserStudyStopped("peer stop".into()))
            }
        },
    );
    assert!(err.is_err());
    assert!(
        started.elapsed() < Duration::from_secs(2),
        "peer wait was not interrupted promptly: {:?}",
        started.elapsed()
    );
}
