use std::collections::HashMap;
use std::net::Ipv4Addr;
use std::path::PathBuf;
use std::sync::{
    atomic::{AtomicBool, AtomicUsize, Ordering},
    Arc, Mutex,
};
use std::thread;
use std::time::Duration;

use cx_native::cookies::{use_cookies, SessionManager};
use cx_native::device_profile::{
    account_profile_id, check_exit_ip_guard, evaluate_exit_ip_warnings, mask_account_label,
    AccountProcessLock, DeviceProfile, ExitIpGuardResult, ProfileManager,
};
use cx_native::direct_net::{
    is_fake_ip, parse_alidns_doh_json, DirectNetManager, DirectNetProbe, CHAOXING_DIRECT_HOSTS,
};
use cx_native::logger::{display_width, emit_inline_to_writer, fit_terminal_width};
use serde_json::Value;

fn project_root() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("native/ lives under project root")
        .to_path_buf()
}

fn load_stage2_golden() -> Value {
    let p = project_root()
        .join("parity_fixtures")
        .join("stage2_net_profile_log.json");
    let raw = std::fs::read_to_string(&p)
        .unwrap_or_else(|e| panic!("failed to read {}: {e}", p.display()));
    serde_json::from_str(&raw).expect("valid stage2 golden json")
}

#[test]
fn golden_direct_hosts_and_fake_ip_exact_parity() {
    let g = load_stage2_golden();
    let expected_hosts: Vec<&str> = g["direct_hosts"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap())
        .collect();
    assert_eq!(CHAOXING_DIRECT_HOSTS, expected_hosts.as_slice());

    for item in g["fake_ip_vectors"].as_array().unwrap() {
        let ip = item["ip"].as_str().unwrap();
        let exp = item["expected"].as_bool().unwrap();
        assert_eq!(is_fake_ip(ip), exp, "is_fake_ip mismatch for {ip:?}");
    }
}

#[test]
fn golden_profile_id_and_mask_exact_parity() {
    let g = load_stage2_golden();
    for item in g["profile_id_vectors"].as_array().unwrap() {
        let id = item["identifier"].as_str().unwrap();
        assert_eq!(
            account_profile_id(id),
            item["profile_id"].as_str().unwrap(),
            "account_profile_id mismatch for {id:?}"
        );
        assert_eq!(
            mask_account_label(id),
            item["masked_label"].as_str().unwrap(),
            "mask_account_label mismatch for {id:?}"
        );
    }
}

#[test]
fn golden_logger_width_and_fit_exact_parity_plus_multithread_safety() {
    let g = load_stage2_golden();
    for item in g["display_width_vectors"].as_array().unwrap() {
        let text = item["text"].as_str().unwrap();
        let exp = item["width"].as_u64().unwrap() as usize;
        assert_eq!(display_width(text), exp, "display_width mismatch for {text:?}");
    }
    for item in g["fit_width_vectors"].as_array().unwrap() {
        let text = item["text"].as_str().unwrap();
        let max_cols = item["max_cols"].as_u64().unwrap() as usize;
        let exp = item["expected"].as_str().unwrap();
        let exp_w = item["expected_width"].as_u64().unwrap() as usize;
        let got = fit_terminal_width(text, max_cols);
        assert_eq!(got, exp, "fit_terminal_width mismatch for {text:?}");
        assert_eq!(display_width(&got), exp_w);
    }

    // Wide-ellipsis safety check from test_upstream_alignment_1229.py
    let long_line = format!(
        "[静默后台进度] {} |##########----------| 50.0% (05:00/10:00)",
        "一二三四五六七八九十".repeat(6)
    );
    let fitted = fit_terminal_width(&long_line, 80);
    let wide_ellipsis_len = display_width(&fitted) + fitted.matches('…').count();
    assert!(wide_ellipsis_len <= 80, "fitted={fitted:?} len={wide_ellipsis_len}");

    // 4-thread concurrent inline progress safety
    let sink = Arc::new(Mutex::new(Vec::<u8>::new()));
    let mut handles = Vec::new();
    for idx in 0..4 {
        let sink = Arc::clone(&sink);
        handles.push(thread::spawn(move || {
            for step in 0..20 {
                let mut guard = sink.lock().unwrap();
                emit_inline_to_writer(
                    &mut *guard,
                    &format!("[进度] 任务{idx} |###---| {step}%"),
                    true,
                    true,
                    80,
                );
            }
        }));
    }
    for h in handles {
        h.join().unwrap();
    }
    assert!(!sink.lock().unwrap().is_empty());
}

struct MockProbe {
    fake: AtomicBool,
    lan_sequence: Mutex<Vec<Option<Ipv4Addr>>>,
    batch_calls: AtomicUsize,
    single_calls: AtomicUsize,
}

impl DirectNetProbe for MockProbe {
    fn system_dns_is_fake_ip(&self) -> bool {
        self.fake.load(Ordering::SeqCst)
    }

    fn detect_physical_lan_ipv4(&self) -> Option<Ipv4Addr> {
        let mut seq = self.lan_sequence.lock().unwrap();
        if seq.is_empty() {
            None
        } else {
            seq.remove(0)
        }
    }

    fn batch_resolve(&self, hosts: &[&str], lan_ip: Ipv4Addr) -> HashMap<String, Ipv4Addr> {
        assert_eq!(lan_ip, Ipv4Addr::new(192, 168, 1, 50));
        self.batch_calls.fetch_add(1, Ordering::SeqCst);
        let mut out = HashMap::new();
        for h in hosts {
            if h.ends_with(".chaoxing.com") {
                out.insert((*h).to_string(), Ipv4Addr::new(42, 202, 130, 10));
            }
        }
        out
    }

    fn resolve_one(&self, host: &str, _lan_ip: Ipv4Addr) -> Option<Ipv4Addr> {
        self.single_calls.fetch_add(1, Ordering::SeqCst);
        if host.ends_with(".chaoxing.com") {
            Some(Ipv4Addr::new(42, 202, 130, 99))
        } else {
            None
        }
    }
}

#[test]
fn direct_net_manager_state_machine_and_doh_parser() {
    // 1. AliDNS DoH JSON parser ignores Fake-IP and returns real IPv4
    let sample_json = r#"{"Answer":[{"type":1,"data":"198.18.0.22"},{"type":1,"data":"42.202.130.88"}]}"#;
    assert_eq!(
        parse_alidns_doh_json(sample_json),
        Some(Ipv4Addr::new(42, 202, 130, 88))
    );

    // 2. Normal DNS leaves bypass inactive
    let probe_norm = Arc::new(MockProbe {
        fake: AtomicBool::new(false),
        lan_sequence: Mutex::new(vec![Some(Ipv4Addr::new(192, 168, 1, 50))]),
        batch_calls: AtomicUsize::new(0),
        single_calls: AtomicUsize::new(0),
    });
    let mgr_norm = DirectNetManager::with_probe(probe_norm);
    assert_eq!(mgr_norm.ensure_ready(), (None, 0));
    assert!(!mgr_norm.is_active());
    assert!(mgr_norm.chromium_host_resolver_arg().is_none());

    // 3. First probe failure enters cooldown without permanent lockout; recovers after cooldown
    let probe_recover = Arc::new(MockProbe {
        fake: AtomicBool::new(true),
        lan_sequence: Mutex::new(vec![None, Some(Ipv4Addr::new(192, 168, 1, 50))]),
        batch_calls: AtomicUsize::new(0),
        single_calls: AtomicUsize::new(0),
    });
    let mgr = DirectNetManager::with_probe(Arc::clone(&probe_recover) as Arc<dyn DirectNetProbe>);
    assert_eq!(mgr.ensure_ready(), (None, 0));
    assert!(!mgr.is_active());
    // Still in cooldown -> immediately returns (None, 0) without consuming second LAN probe
    assert_eq!(mgr.ensure_ready(), (None, 0));

    mgr.reset_retry_cooldown();
    let (lan, cnt) = mgr.ensure_ready();
    assert_eq!(lan, Some(Ipv4Addr::new(192, 168, 1, 50)));
    assert_eq!(cnt, CHAOXING_DIRECT_HOSTS.len());
    assert!(mgr.is_active());

    let arg = mgr.chromium_host_resolver_arg().unwrap();
    assert!(arg.starts_with("--host-resolver-rules="));
    for must in [
        "passport2.chaoxing.com",
        "mooc1.chaoxing.com",
        "detect.chaoxing.com",
        "fanyapbl.fy.chaoxing.com",
    ] {
        assert!(arg.contains(&format!("MAP {must} 42.202.130.10")));
    }

    // On-demand cold *.chaoxing.com subdomain resolution + caching, non-chaoxing ignored
    assert_eq!(
        mgr.resolve_chaoxing_host("newsub.chaoxing.com"),
        Some(Ipv4Addr::new(42, 202, 130, 99))
    );
    assert_eq!(probe_recover.single_calls.load(Ordering::SeqCst), 1);
    // Cached on second lookup
    assert_eq!(
        mgr.resolve_chaoxing_host("newsub.chaoxing.com"),
        Some(Ipv4Addr::new(42, 202, 130, 99))
    );
    assert_eq!(probe_recover.single_calls.load(Ordering::SeqCst), 1);
    assert_eq!(mgr.resolve_chaoxing_host("example.com"), None);
}

#[test]
fn device_profile_reads_real_python_json_and_locks_process() {
    // 1. Read-only compatibility check with real Python-generated profile JSON
    let real_profiles = project_root().join("profiles");
    let real_file = real_profiles.join("u_0c9e50715875.json");
    if real_file.is_file() {
        let raw = std::fs::read_to_string(&real_file).unwrap();
        let prof: DeviceProfile = serde_json::from_str(&raw).expect("deserialize real python profile");
        assert_eq!(prof.profile_id, "u_0c9e50715875");
        assert_eq!(prof.browser_channel, "chrome");
        assert_eq!(prof.proxy_mode, "direct");
        assert_eq!(prof.proxy_settings(), (false, String::new()));
    }

    // 2. Isolated ProfileManager + AccountProcessLock + ExitIpGuard
    let tmp = tempfile::tempdir().unwrap();
    let pm = ProfileManager::new(Some(tmp.path()), tmp.path());
    let p1 = pm
        .get_or_create("13800138000", "", "chrome", Some("direct"), Some(""), true)
        .unwrap();
    let p2 = pm
        .get_or_create("13800138000", "", "chrome", None, None, true)
        .unwrap();
    assert_eq!(p1.profile_id, p2.profile_id);
    assert_eq!(p1.user_agent, p2.user_agent);
    assert_eq!(pm.list_profiles().len(), 1);

    // Double-open mutex lock blocks second acquirer with live PID
    let mut lock1 = AccountProcessLock::new(tmp.path(), &p1.profile_id);
    assert!(lock1.acquire().is_ok());
    let mut lock2 = AccountProcessLock::new(tmp.path(), &p1.profile_id);
    let err = lock2.acquire().unwrap_err();
    assert!(err.contains("阻止重复双开"), "unexpected err={err}");
    drop(lock1);
    // Released -> now acquirable
    assert!(lock2.acquire().is_ok());
    drop(lock2);

    // Stale lock with dead PID is automatically recovered
    let stale_path = tmp.path().join(format!(".lock_{}.json", p1.profile_id));
    std::fs::write(&stale_path, r#"{"pid": 99999999, "token": "dead"}"#).unwrap();
    let mut lock3 = AccountProcessLock::new(tmp.path(), &p1.profile_id);
    assert!(lock3.acquire().is_ok());
    drop(lock3);

    // ExitIpGuard short-circuits under direct bypass and never writes _ip_history.json
    let probe = Arc::new(MockProbe {
        fake: AtomicBool::new(true),
        lan_sequence: Mutex::new(vec![Some(Ipv4Addr::new(192, 168, 1, 50))]),
        batch_calls: AtomicUsize::new(0),
        single_calls: AtomicUsize::new(0),
    });
    let mgr = Arc::new(DirectNetManager::with_probe(probe));
    let client = reqwest::blocking::Client::new();
    let guard = check_exit_ip_guard(
        &client,
        false,
        "",
        &mgr,
        "acc1",
        Some(tmp.path()),
        Duration::from_secs(1),
        true,
    );
    assert_eq!(guard.ip, "192.168.1.50");
    assert_eq!(guard.country, "CN");
    assert!(guard.warnings.is_empty());
    assert!(!tmp.path().join("_ip_history.json").exists());

    // Overseas & multi-account IP warnings
    let mut overseas = ExitIpGuardResult {
        ip: "1.2.3.4".into(),
        country: "US".into(),
        region: "California".into(),
        isp: "Cloud".into(),
        warnings: vec![],
    };
    evaluate_exit_ip_warnings(&mut overseas, "acc_a", Some(tmp.path()), true);
    assert_eq!(overseas.warnings.len(), 1);
    assert!(overseas.warnings[0].contains("非中国大陆"));

    let mut shared = ExitIpGuardResult {
        ip: "1.2.3.4".into(),
        country: "CN".into(),
        region: "Shanghai".into(),
        isp: "CT".into(),
        warnings: vec![],
    };
    evaluate_exit_ip_warnings(&mut shared, "acc_b", Some(tmp.path()), true);
    assert_eq!(shared.warnings.len(), 1);
    assert!(shared.warnings[0].contains("acc_a"));
}

#[test]
fn cookies_read_only_and_session_manager_isolation() {
    let tmp = tempfile::tempdir().unwrap();
    let cpath = tmp.path().join("cookies.txt");
    std::fs::write(&cpath, "\u{feff}demo=existing==; _uid=12345; empty=").unwrap();
    let map = use_cookies(Some(&cpath));
    assert_eq!(map.get("demo").map(String::as_str), Some("existing=="));
    assert_eq!(map.get("_uid").map(String::as_str), Some("12345"));
    assert_eq!(map.get("empty").map(String::as_str), Some(""));

    let probe = Arc::new(MockProbe {
        fake: AtomicBool::new(false),
        lan_sequence: Mutex::new(vec![]),
        batch_calls: AtomicUsize::new(0),
        single_calls: AtomicUsize::new(0),
    });
    let sm = SessionManager::new(Arc::new(DirectNetManager::with_probe(probe)));
    assert_eq!(sm.get_proxy_config(), (false, String::new()));

    sm.replace_cookies([("UID", "100"), ("fid", "200")]);
    assert_eq!(sm.cookie_jar().get("UID").as_deref(), Some("100"));

    // Ephemeral client has isolated cookie jar
    let (_client, ephem_jar) = sm.new_ephemeral_client().unwrap();
    assert!(ephem_jar.is_empty());

    // Clear wipes cookies & proxy config
    sm.set_proxy("http://127.0.0.1:7890", false);
    assert_eq!(
        sm.get_proxy_config(),
        (false, "http://127.0.0.1:7890".to_string())
    );
    sm.clear();
    assert!(sm.cookie_jar().is_empty());
    assert_eq!(sm.get_proxy_config(), (false, String::new()));
}
