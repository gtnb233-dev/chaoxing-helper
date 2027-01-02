use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::TcpListener;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;

use cx_native::answer::TikuLocal;
use cx_native::bank_store::BankStore;
use cx_native::base::{Account, Chaoxing, ChaoxingOptions, Endpoints, StudyResult};
use cx_native::captcha::CxCaptcha;
use cx_native::cipher::{aes_encrypt_b64, video_enc};
use cx_native::config::{CommonConfig, TikuConfig};
use cx_native::cookies::SessionManager;
use cx_native::decode::CourseInfo;
use cx_native::direct_net::DirectNetManager;
use cx_native::error::CxError;
use cx_native::live::{Live, LiveProcessor};
use cx_native::progress::exit_code;
use cx_native::runner::{
    course_progress_typed, dedupe_courses, filter_courses, format_status_lines, process_courses,
    run_study_pipeline,
};
use cx_native::scheduler::CancelToken;
use serde_json::{json, Map, Value};
use tempfile::tempdir;

#[derive(Debug, Clone)]
struct RecordedReq {
    _method: String,
    path: String,
    query: String,
    headers: HashMap<String, String>,
    body: String,
}

#[derive(Debug, Clone)]
struct MockResp {
    status: u16,
    content_type: String,
    extra_headers: Vec<(String, String)>,
    body: Vec<u8>,
}

impl MockResp {
    fn ok_json(val: Value) -> Self {
        Self {
            status: 200,
            content_type: "application/json; charset=utf-8".to_string(),
            extra_headers: Vec::new(),
            body: serde_json::to_vec(&val).unwrap(),
        }
    }

    fn ok_text(text: &str) -> Self {
        Self {
            status: 200,
            content_type: "text/html; charset=utf-8".to_string(),
            extra_headers: Vec::new(),
            body: text.as_bytes().to_vec(),
        }
    }

    fn with_header(mut self, k: &str, v: &str) -> Self {
        self.extra_headers.push((k.to_string(), v.to_string()));
        self
    }
}

struct MockServer {
    base_url: String,
    recorded: Arc<Mutex<Vec<RecordedReq>>>,
    stop: Arc<AtomicBool>,
    handle: Option<thread::JoinHandle<()>>,
}

impl MockServer {
    fn start<F>(handler: F) -> Self
    where
        F: Fn(&RecordedReq) -> MockResp + Send + Sync + 'static,
    {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind mock server");
        let addr = listener.local_addr().unwrap();
        let base_url = format!("http://127.0.0.1:{}", addr.port());
        let recorded = Arc::new(Mutex::new(Vec::new()));
        let rec_clone = Arc::clone(&recorded);
        let stop = Arc::new(AtomicBool::new(false));
        let stop_clone = Arc::clone(&stop);
        let handler = Arc::new(handler);

        listener.set_nonblocking(true).unwrap();
        let handle = thread::spawn(move || {
            while !stop_clone.load(Ordering::Relaxed) {
                match listener.accept() {
                    Ok((mut stream, _)) => {
                        let _ = stream.set_nonblocking(false);
                        let _ = stream.set_read_timeout(Some(std::time::Duration::from_secs(3)));
                        let h = Arc::clone(&handler);
                        let rec = Arc::clone(&rec_clone);
                        thread::spawn(move || {
                            let mut reader = BufReader::new(stream.try_clone().unwrap());
                            let mut req_line = String::new();
                            if reader.read_line(&mut req_line).unwrap_or(0) == 0 {
                                return;
                            }
                            let mut parts = req_line.split_whitespace();
                            let method = parts.next().unwrap_or("GET").to_string();
                            let full_target = parts.next().unwrap_or("/");
                            let (path, query) = match full_target.split_once('?') {
                                Some((p, q)) => (p.to_string(), q.to_string()),
                                None => (full_target.to_string(), String::new()),
                            };
                            let mut headers = HashMap::new();
                            let mut content_len = 0usize;
                            loop {
                                let mut line = String::new();
                                if reader.read_line(&mut line).unwrap_or(0) == 0 {
                                    break;
                                }
                                let trimmed = line.trim_end_matches(['\r', '\n']);
                                if trimmed.is_empty() {
                                    break;
                                }
                                if let Some((k, v)) = trimmed.split_once(':') {
                                    let kl = k.trim().to_ascii_lowercase();
                                    let vt = v.trim().to_string();
                                    if kl == "content-length" {
                                        content_len = vt.parse().unwrap_or(0);
                                    }
                                    headers.insert(kl, vt);
                                }
                            }
                            let mut body_buf = vec![0u8; content_len];
                            if content_len > 0 {
                                let _ = reader.read_exact(&mut body_buf);
                            }
                            let req = RecordedReq {
                                _method: method,
                                path,
                                query,
                                headers,
                                body: String::from_utf8_lossy(&body_buf).into_owned(),
                            };
                            rec.lock().unwrap().push(req.clone());
                            let resp = h(&req);
                            let reason = match resp.status {
                                200 => "OK",
                                302 => "Found",
                                403 => "Forbidden",
                                404 => "Not Found",
                                _ => "Error",
                            };
                            let mut raw = format!(
                                "HTTP/1.1 {} {}\r\nContent-Type: {}\r\nContent-Length: {}\r\nConnection: close\r\n",
                                resp.status,
                                reason,
                                resp.content_type,
                                resp.body.len()
                            );
                            for (hk, hv) in resp.extra_headers {
                                raw.push_str(&format!("{hk}: {hv}\r\n"));
                            }
                            raw.push_str("\r\n");
                            let _ = stream.write_all(raw.as_bytes());
                            let _ = stream.write_all(&resp.body);
                            let _ = stream.flush();
                        });
                    }
                    Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        thread::sleep(std::time::Duration::from_millis(2));
                    }
                    Err(_) => break,
                }
            }
        });

        Self {
            base_url,
            recorded,
            stop,
            handle: Some(handle),
        }
    }

    fn requests(&self) -> Vec<RecordedReq> {
        self.recorded.lock().unwrap().clone()
    }
}

impl Drop for MockServer {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        if let Some(h) = self.handle.take() {
            let _ = h.join();
        }
    }
}

fn percent_decode(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'+' {
            out.push(b' ');
            i += 1;
        } else if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(hex_str) = std::str::from_utf8(&bytes[i + 1..i + 3]) {
                if let Ok(val) = u8::from_str_radix(hex_str, 16) {
                    out.push(val);
                    i += 3;
                    continue;
                }
            }
            out.push(bytes[i]);
            i += 1;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn parse_query_map(q: &str) -> HashMap<String, String> {
    let mut map = HashMap::new();
    for pair in q.split('&') {
        if pair.is_empty() {
            continue;
        }
        let (k, v) = pair.split_once('=').unwrap_or((pair, ""));
        map.insert(percent_decode(k), percent_decode(v));
    }
    map
}

fn make_test_session() -> Arc<SessionManager> {
    let sess = Arc::new(SessionManager::new(DirectNetManager::global().clone()));
    sess.set_proxy("", false);
    sess
}

#[test]
fn stage4_login_courses_folders_progress_and_status_format() {
    let srv = MockServer::start(|req| match req.path.as_str() {
        "/fanyalogin" => {
            let form = parse_query_map(&req.body);
            assert_eq!(
                form.get("uname").map(String::as_str),
                Some(aes_encrypt_b64("13800138000").as_str())
            );
            assert_eq!(
                form.get("password").map(String::as_str),
                Some(aes_encrypt_b64("Pass#1234").as_str())
            );
            MockResp::ok_json(json!({"status": true}))
                .with_header("Set-Cookie", "_uid=998877; Path=/")
                .with_header("Set-Cookie", "fid=2048; Path=/")
        }
        "/mooc2-ans/visit/courselistdata" => {
            let form = parse_query_map(&req.body);
            if form.get("courseFolderId").map(String::as_str) == Some("9001") {
                MockResp::ok_text(
                    r#"
                    <div class="course" id="c2" info="i2" roleid="1">
                      <input class="clazzId" value="1002" />
                      <input class="courseId" value="2002" />
                      <a href="https://mooc1.chaoxing.com/x?cpi=3002&vc=1">go</a>
                      <span class="course-name" title="马克思主义原理">马克思主义原理</span>
                      <p class="color3" title="王老师">王老师</p>
                    </div>
                    <div class="course" id="c1_dup" info="i1" roleid="1">
                      <input class="clazzId" value="1001" />
                      <input class="courseId" value="2001" />
                      <a href="https://mooc1.chaoxing.com/x?cpi=3001&vc=1">go</a>
                      <span class="course-name" title="高等数学">高等数学</span>
                    </div>
                    "#,
                )
            } else {
                MockResp::ok_text(
                    r#"
                    <div class="course" id="c1" info="i1" roleid="1">
                      <input class="clazzId" value="1001" />
                      <input class="courseId" value="2001" />
                      <a href="https://mooc1.chaoxing.com/x?cpi=3001&vc=1">go</a>
                      <span class="course-name" title="高等数学">高等数学</span>
                    </div>
                    "#,
                )
            }
        }
        "/mooc2-ans/visit/interaction" => MockResp::ok_text(
            r#"<ul class="file-list"><li fileid="9001"><input class="rename-input" value="2026春" /></li></ul>"#,
        ),
        "/mooc2-ans/mycourse/stu-job-info" => MockResp::ok_json(json!({
            "jobArray": [
                {"clazzId": "1001", "jobCount": 10, "jobFinishCount": 10},
                {"clazzId": "1002", "jobCount": 20, "jobFinishCount": 10}
            ]
        })),
        _ => MockResp {
            status: 404,
            content_type: "text/plain".into(),
            extra_headers: Vec::new(),
            body: b"not found".to_vec(),
        },
    });

    let opts = ChaoxingOptions {
        timing_scale: 0.0,
        ..ChaoxingOptions::default()
    };
    let cx = Chaoxing::new(
        Account {
            username: "13800138000".into(),
            password: "Pass#1234".into(),
        },
        None,
        opts,
        Endpoints::all_to(&srv.base_url),
        Some(make_test_session()),
        CancelToken::new(),
    );

    let st = cx.login(false);
    assert!(st.status, "login failed: {}", st.msg);
    assert_eq!(cx.get_uid().unwrap(), "998877");
    assert_eq!(cx.get_fid(), "2048");

    let raw_courses = cx.get_course_list().unwrap();
    assert_eq!(raw_courses.len(), 3);
    let courses = dedupe_courses(raw_courses);
    assert_eq!(courses.len(), 2);

    // Filter rules parity
    assert_eq!(
        filter_courses(courses.clone(), Some(&["all".to_string()]))
            .unwrap()
            .len(),
        2
    );
    assert!(filter_courses(courses.clone(), Some(&["all".into(), "2001".into()])).is_err());
    assert!(filter_courses(courses.clone(), Some(&["9999".into()])).is_err());

    let records = cx.get_platform_job_progress(&courses).unwrap();
    let rows = course_progress_typed(&courses, &records);
    assert_eq!(exit_code(&rows), 1);
    let lines = format_status_lines(&rows);
    assert!(lines[0].starts_with("OK      [####################] 2001 高等数学: 10/10 (100.0%) 已完成"));
    assert!(lines[1].starts_with("PENDING [##########----------] 2002 马克思主义原理: 10/20 (50.0%) 学习中"));
    assert_eq!(lines[2], "TOTAL 20/30");
}

#[test]
fn stage4_video_heartbeat_403_recovery_speed_lock_quiz_and_face_guard() {
    let dir = tempdir().unwrap();
    let log_calls = Arc::new(AtomicUsize::new(0));
    let log_calls_c = Arc::clone(&log_calls);
    let status_calls = Arc::new(AtomicUsize::new(0));
    let status_calls_c = Arc::clone(&status_calls);

    let srv = MockServer::start(move |req| match req.path.as_str() {
        "/ananas/status/obj_vid_1" => {
            let n = status_calls_c.fetch_add(1, Ordering::SeqCst);
            if n == 0 {
                MockResp::ok_json(json!({
                    "status": "success",
                    "dtoken": "dt_initial",
                    "duration": 120,
                    "crc": "crc1",
                    "key": "key1"
                }))
            } else {
                MockResp::ok_json(json!({
                    "status": "success",
                    "dtoken": "dt_refreshed",
                    "duration": 120,
                    "playTime": 65000,
                    "crc": "crc2",
                    "key": "key2"
                }))
            }
        }
        "/mooc-ans/richvideo/initdatawithviewerV2" => MockResp::ok_json(json!([
            {
                "style": "QUIZ",
                "datas": [{
                    "resourceId": "qz_40",
                    "startTime": 40,
                    "description": "视频第40秒弹题测试",
                    "questionType": "单选题",
                    "memberinfo": "mem1",
                    "options": [
                        {"name": "A", "description": "干扰项"},
                        {"name": "B", "description": "正确答案文本"}
                    ]
                }]
            }
        ])),
        "/mooc-ans/question/quiz-validation" => {
            let q = parse_query_map(&req.query);
            let right = q.get("answerContent").map(String::as_str) == Some("B");
            MockResp::ok_json(json!({"isRight": right}))
        }
        p if p.starts_with("/mooc-ans/multimedia/log/a/cpi_1/") => {
            let n = log_calls_c.fetch_add(1, Ordering::SeqCst);
            let q = parse_query_map(&req.query);
            // Verify MD5 enc parity on every heartbeat
            let pt: i64 = q["playingTime"].parse().unwrap();
            let dur: i64 = q["duration"].parse().unwrap();
            let expected_enc = video_enc("clazz_1", "job_v1", "obj_vid_1", pt, dur, "u123");
            assert_eq!(q["enc"], expected_enc, "MD5 enc mismatch at call {n}");

            // Trigger 403 on call #1 (first isdrag=3) when using dt_initial
            if p.ends_with("/dt_initial") && q.get("isdrag").map(String::as_str) == Some("3") {
                return MockResp {
                    status: 403,
                    content_type: "text/plain".into(),
                    extra_headers: Vec::new(),
                    body: b"forbidden".to_vec(),
                };
            }
            let is_passed = q.get("isdrag").map(String::as_str) == Some("4");
            MockResp::ok_json(json!({"isPassed": is_passed}))
        }
        _ => MockResp::ok_text("ok"),
    });

    let sess = make_test_session();
    sess.cookie_jar().set("127.0.0.1", "_uid", "u123");
    sess.cookie_jar().set("127.0.0.1", "fid", "1024");

    let opts = ChaoxingOptions {
        bank_dir: dir.path().to_string_lossy().into_owned(),
        project_root: dir.path().to_path_buf(),
        auto_harvest_bank: true,
        timing_scale: 0.0,
        test_video_step_sec: 10.0,
        ..ChaoxingOptions::default()
    };
    let cx = Chaoxing::new(
        Account::default(),
        None,
        opts,
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        CancelToken::new(),
    );
    let course = CourseInfo {
        id: "c1".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "clazz_1".into(),
        course_id: "course_1".into(),
        cpi: "cpi_1".into(),
        title: "测试课".into(),
        desc: String::new(),
        teacher: String::new(),
    };
    let mut job = json!({
        "type": "video",
        "jobid": "job_v1",
        "name": "测试视频.mp4",
        "otherinfo": "nodeId_1-cpi_1",
        "mid": "mid_1",
        "objectid": "obj_vid_1",
        "playTime": 0,
        "rt": "0.9"
    });
    let mut info = Map::new();
    info.insert("reportTimeInterval".into(), json!(60));
    info.insert("schooldoublespeed".into(), json!(0));
    info.insert("knowledgeid".into(), json!("kn_1"));

    let res = cx
        .study_video(&course, &mut job, &info, 2.0, "Video")
        .unwrap();
    assert_eq!(res, StudyResult::Success);

    let reqs = srv.requests();
    let log_reqs: Vec<&RecordedReq> = reqs
        .iter()
        .filter(|r| r.path.starts_with("/mooc-ans/multimedia/log/a/"))
        .collect();
    // Must start with isdrag=0 (not 4), hit 403 on isdrag=3 with dt_initial, recover to dt_refreshed, finish with isdrag=4
    let first_q = parse_query_map(&log_reqs[0].query);
    assert_eq!(first_q["isdrag"], "0");
    assert_eq!(first_q["playingTime"], "0");
    assert!(log_reqs.iter().any(|r| r.path.ends_with("/dt_refreshed")));
    let last_q = parse_query_map(&log_reqs.last().unwrap().query);
    assert_eq!(last_q["isdrag"], "4");
    assert_eq!(last_q["playingTime"], "120");

    // Quiz must have been validated AND auto-harvested to local bank + promoted to exam bank
    let store = BankStore::new(dir.path().to_path_buf(), None);
    let st = store.stats();
    assert_eq!(st.video_count, 1);
    assert_eq!(st.exam_count, 1);

    // Verify Stage 4 face/browser boundary: video_mode=auto + startCapture=1 MUST error (never silent downgrade)
    let mut face_opts = cx.opts.clone();
    face_opts.video_mode = "auto".to_string();
    let cx_face = Chaoxing::new(
        Account::default(),
        None,
        face_opts,
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        CancelToken::new(),
    );
    let mut face_info = info.clone();
    face_info.insert("startCapture".into(), json!(1));
    let before_count = srv.requests().len();
    let err = cx_face
        .study_video(&course, &mut job, &face_info, 1.0, "Video")
        .unwrap_err();
    assert!(matches!(err, CxError::BrowserStudyStopped(_)));
    let after_logs = srv.requests()[before_count..]
        .iter()
        .filter(|r| r.path.starts_with("/mooc-ans/multimedia/log/a/"))
        .count();
    assert_eq!(after_logs, 0, "face-capture video must NOT emit protocol logs");
}

#[test]
fn stage4_document_read_work_submit_save_redo_and_harvest() {
    let dir = tempdir().unwrap();
    // Seed local quiz bank for qid 901
    std::fs::write(
        dir.path().join("quiz_answers.json"),
        serde_json::to_string(&json!({
            "by_id": {"901": "A"},
            "by_title": {}
        }))
        .unwrap(),
    )
    .unwrap();

    let submit_count = Arc::new(AtomicUsize::new(0));
    let submit_count_c = Arc::clone(&submit_count);

    let srv = MockServer::start(move |req| match req.path.as_str() {
        "/ananas/job/document" => MockResp::ok_json(json!({"status": true})),
        "/ananas/job/readv2" => MockResp::ok_json(json!({"status": true, "msg": "已完成"})),
        "/mooc-ans/api/work" => MockResp::ok_text(
            r#"
            <form>
              <input type="hidden" name="courseId" value="2001" />
              <input type="hidden" name="workId" value="w1" />
              <input type="hidden" name="workAnswerId" value="wa1" />
              <div class="singleQuesId" data="901">
                <div class="TiMu" data="0">
                  <div class="Zy_TItle">1. 章节测验测试题</div>
                  <ul><li>A 正确选项</li><li>B 错误选项</li></ul>
                </div>
              </div>
            </form>
            "#,
        ),
        "/mooc-ans/work/addStudentWorkNew" => {
            submit_count_c.fetch_add(1, Ordering::SeqCst);
            assert_eq!(
                req.headers.get("x-requested-with").map(String::as_str),
                Some("XMLHttpRequest")
            );
            MockResp::ok_json(json!({"status": true, "msg": "提交成功"}))
        }
        "/mooc-ans/work/record-list" => {
            let n = submit_count_c.load(Ordering::SeqCst);
            let score = if n <= 1 { "0" } else { "100" };
            MockResp::ok_text(&format!(
                r#"<span class="viewNum">第{n}次</span><span class="viewScore">{score}分</span>"#
            ))
        }
        "/mooc-ans/work/record-detail" => {
            let n = submit_count_c.load(Ordering::SeqCst);
            let my = if n <= 1 { "B" } else { "A" };
            MockResp::ok_text(&format!(
                r#"
                <div class="TiMu singleQuesId" data="901">
                  <div class="Zy_TItle"><span class="newZy_TItle">【单选题】</span>章节测验测试题</div>
                  <span>我的答案：</span><div class="fl answerCon">{my}</div>
                  <span>正确答案：</span><div class="fl answerCon">A</div>
                </div>
                "#
            ))
        }
        _ => MockResp::ok_text("ok"),
    });

    let sess = make_test_session();
    let course = CourseInfo {
        id: "c1".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "1001".into(),
        course_id: "2001".into(),
        cpi: "3001".into(),
        title: "测试课".into(),
        desc: String::new(),
        teacher: String::new(),
    };

    // 1) Disabled tiku must return Error for study_work
    let cx_notiku = Chaoxing::new(
        Account::default(),
        None,
        ChaoxingOptions {
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        CancelToken::new(),
    );
    let doc_job = json!({"type": "document", "jobid": "d1", "otherinfo": "nodeId_555-cpi_1", "jtoken": "jt1"});
    assert_eq!(
        cx_notiku.study_document(&course, &doc_job).unwrap(),
        StudyResult::Success
    );
    let read_job = json!({"type": "read", "jobid": "r1", "jtoken": "rjt1", "special": false});
    let mut jinfo = Map::new();
    jinfo.insert("knowledgeid".into(), json!("555"));
    jinfo.insert("ktoken".into(), json!("kt1"));
    jinfo.insert("cpi".into(), json!("3001"));
    assert_eq!(
        cx_notiku.study_read(&course, &read_job, &jinfo).unwrap(),
        StudyResult::Success
    );
    let special_read = json!({"type": "read", "jobid": "rs1", "title": "专题", "special": true});
    assert_eq!(
        cx_notiku.study_read(&course, &special_read, &jinfo).unwrap(),
        StudyResult::Error
    );

    let work_job = json!({"type": "workid", "jobid": "work-w1", "enc": "e1"});
    assert_eq!(
        cx_notiku.study_work(&course, &work_job, &jinfo).unwrap(),
        StudyResult::Error
    );

    // 2) Enabled TikuLocal with submit=true + work_redo_enabled=true -> triggers round 1 (0 score) -> round 2 (100 score)
    let mut tcfg = TikuConfig::default();
    tcfg.provider = "Local".into();
    tcfg.submit = true;
    tcfg.cover_rate = 0.8;
    tcfg.bank_dir = dir.path().to_string_lossy().into_owned();
    let tiku = TikuLocal::from_config(&tcfg, dir.path());

    let cx_work = Chaoxing::new(
        Account::default(),
        Some(tiku),
        ChaoxingOptions {
            work_redo_enabled: true,
            work_max_retries: 2,
            auto_harvest_bank: true,
            bank_dir: dir.path().to_string_lossy().into_owned(),
            project_root: dir.path().to_path_buf(),
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        CancelToken::new(),
    );
    assert_eq!(
        cx_work.study_work(&course, &work_job, &jinfo).unwrap(),
        StudyResult::Success
    );
    assert_eq!(submit_count.load(Ordering::SeqCst), 2, "must redo once after 0 score");
}

#[test]
fn stage4_live_sign_in_and_captcha_gateway() {
    let live_done_calls = Arc::new(AtomicUsize::new(0));
    let live_done_c = Arc::clone(&live_done_calls);

    let srv = MockServer::start(move |req| match req.path.as_str() {
        "/ananas/live/liveinfo" => {
            let n = live_done_c.load(Ordering::SeqCst);
            let pct = if n >= 1 { 100 } else { 0 };
            MockResp::ok_json(json!({
                "temp": {"data": {"duration": 60, "timeLong": pct * 600, "percentValue": pct}}
            }))
        }
        "/saveTimePc" => {
            live_done_c.fetch_add(1, Ordering::SeqCst);
            MockResp::ok_text("@success")
        }
        "/v2/apis/active/student/activelist" => MockResp::ok_json(json!({
            "result": 1,
            "data": {
                "activeList": [
                    {"activeType": 2, "status": 1, "activeId": 8801, "name": "课堂普通签到"},
                    {"activeType": 2, "status": 2, "activeId": 8802, "name": "已结束签到"}
                ]
            }
        })),
        "/newsign/preSign" => MockResp::ok_text("ok"),
        "/pptSign/stuSignajax" => MockResp::ok_text("签到成功"),
        "/api/login" => MockResp {
            status: 404,
            content_type: "text/plain".into(),
            extra_headers: Vec::new(),
            body: b"no auth".to_vec(),
        },
        "/api/ocr" => MockResp::ok_json(json!({"result": "7x9a"})),
        "/processVerifyPng.ac" => MockResp {
            status: 200,
            content_type: "image/png".into(),
            extra_headers: Vec::new(),
            body: vec![0x89, b'P', b'N', b'G', 1, 2, 3, 4],
        },
        "/html/processVerify.ac" => {
            let q = parse_query_map(&req.query);
            assert_eq!(q.get("ucode").map(String::as_str), Some("7x9a"));
            MockResp {
                status: 302,
                content_type: "text/plain".into(),
                extra_headers: vec![
                    ("Location".into(), "/mooc-ans/ok".into()),
                    ("Set-Cookie".into(), "cx_cap=passed; Path=/".into()),
                ],
                body: Vec::new(),
            }
        }
        _ => MockResp::ok_text("ok"),
    });

    let sess = make_test_session();
    sess.cookie_jar().set("127.0.0.1", "_uid", "u1");
    sess.cookie_jar().set("127.0.0.1", "fid", "100");
    let cancel = CancelToken::new();

    // LiveProcessor test
    let live = Live::new(
        &sess,
        &srv.base_url,
        &srv.base_url,
        json!({"property": {"title": "直播测试", "liveId": 99, "streamName": "s1", "vdoid": "v1", "_jobid": "lj1"}}),
        "u1".into(),
        "clazz1".into(),
        "kn1".into(),
        "course1".into(),
    );
    assert!(LiveProcessor::run_live(&live, 1.0, 0.0, &cancel));
    assert_eq!(live_done_calls.load(Ordering::SeqCst), 1);

    // Sign-in test
    let cx = Chaoxing::new(
        Account::default(),
        None,
        ChaoxingOptions {
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        cancel,
    );
    let course = CourseInfo {
        id: "c1".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "clazz1".into(),
        course_id: "course1".into(),
        cpi: "cpi1".into(),
        title: "签到测试课".into(),
        desc: String::new(),
        teacher: String::new(),
    };
    assert_eq!(cx.sign_in_course(&course), 1);

    // Captcha + AntiCAP gateway test
    let mut cap = CxCaptcha::new(&sess, &srv.base_url, "TestUA", "_uid=u1", &srv.base_url).unwrap();
    assert!(cap.try_pass());
    assert_eq!(cap.jar.get("cx_cap").as_deref(), Some("passed"));
}

#[test]
fn stage4_sequential_unlock_remedy_stagnation_and_safety_gate() {
    let ch1_done = Arc::new(AtomicBool::new(false));
    let ch1_done_c = Arc::clone(&ch1_done);
    let ch2_done = Arc::new(AtomicBool::new(false));
    let ch2_done_c = Arc::clone(&ch2_done);
    let order = Arc::new(Mutex::new(Vec::<String>::new()));
    let order_c = Arc::clone(&order);

    let srv = MockServer::start(move |req| match req.path.as_str() {
        "/mooc2-ans/mycourse/studentcourse" => MockResp::ok_text(
            r#"
            <input id="enc" value="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" />
            <div class="chapter_unit"><ul>
              <li><div id="cur101"><a class="clicktitle">1.1 第一节</a></div></li>
              <li><div id="cur102"><a class="clicktitle">1.2 第二节</a><span class="icon_lock"></span></div></li>
            </ul></div>
            "#,
        ),
        "/mooc-ans/mycourse/studentstudyAjax" => MockResp::ok_text("<div>ok</div>"),
        "/api/monitor" => MockResp::ok_text("jsonp()"),
        "/mooc-ans/knowledge/cards" => {
            let q = parse_query_map(&req.query);
            let kid = q.get("knowledgeid").map(String::as_str).unwrap_or("");
            let num = q.get("num").map(String::as_str).unwrap_or("0");
            if num != "0" {
                return MockResp::ok_text("<div>empty</div>");
            }
            if kid == "101" {
                if ch1_done_c.load(Ordering::SeqCst) {
                    MockResp::ok_text(r#"<script>mArg = {"defaults": {"knowledgeid": "101"}, "attachments": []};</script>"#)
                } else {
                    MockResp::ok_text(
                        r#"<script>mArg = {"defaults": {"knowledgeid": "101"}, "attachments": [{"type": "document", "job": true, "jobid": "doc101", "jtoken": "jt1", "otherInfo": "nodeId_101-cpi_1"}]};</script>"#,
                    )
                }
            } else if kid == "102" {
                if !ch1_done_c.load(Ordering::SeqCst) {
                    MockResp::ok_text("<div>章节未开放</div>")
                } else if ch2_done_c.load(Ordering::SeqCst) {
                    MockResp::ok_text(r#"<script>mArg = {"defaults": {"knowledgeid": "102"}, "attachments": []};</script>"#)
                } else {
                    MockResp::ok_text(
                        r#"<script>mArg = {"defaults": {"knowledgeid": "102"}, "attachments": [{"type": "document", "job": true, "jobid": "doc102", "jtoken": "jt2", "otherInfo": "nodeId_102-cpi_1"}]};</script>"#,
                    )
                }
            } else {
                MockResp::ok_text("<div>empty</div>")
            }
        }
        "/ananas/job/document" => {
            let q = parse_query_map(&req.query);
            let jid = q.get("jobid").cloned().unwrap_or_default();
            order_c.lock().unwrap().push(jid.clone());
            if jid == "doc101" {
                ch1_done_c.store(true, Ordering::SeqCst);
            } else if jid == "doc102" {
                ch2_done_c.store(true, Ordering::SeqCst);
            }
            MockResp::ok_json(json!({"status": true}))
        }
        "/mooc2-ans/mycourse/stu-job-info" => {
            let done = if ch2_done_c.load(Ordering::SeqCst) { 2 } else { 0 };
            MockResp::ok_json(json!({
                "jobArray": [
                    {"clazzId": "1001", "jobCount": 2, "jobFinishCount": done},
                    {"clazzId": "1002", "jobCount": 5, "jobFinishCount": 5}
                ]
            }))
        }
        _ => MockResp::ok_text("ok"),
    });

    let sess = make_test_session();
    let cx = Arc::new(Chaoxing::new(
        Account::default(),
        None,
        ChaoxingOptions {
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        CancelToken::new(),
    ));
    let c1 = CourseInfo {
        id: "c1".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "1001".into(),
        course_id: "2001".into(),
        cpi: "3001".into(),
        title: "顺序解锁课程".into(),
        desc: String::new(),
        teacher: String::new(),
    };
    let c2 = CourseInfo {
        id: "c2".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "1002".into(),
        course_id: "2002".into(),
        cpi: "3002".into(),
        title: "已完成课程".into(),
        desc: String::new(),
        teacher: String::new(),
    };

    let mut cfg = CommonConfig::default();
    cfg.jobs = 4; // Must auto-switch to serial jobs=1 due to hasLocked=true
    cfg.auto_sequential_unlock = true;
    cfg.skip_completed_courses = true;
    cfg.course_switch_delay = 0.0;
    cfg.retry_interval = 0.0;

    let code = run_study_pipeline(Arc::clone(&cx), &[c1.clone(), c2], &cfg).unwrap();
    assert_eq!(code, 0);
    assert_eq!(*order.lock().unwrap(), vec!["doc101".to_string(), "doc102".to_string()]);

    // Safety gate check: if platform reports incomplete, add_learning_count MUST NOT run and exit code == 1
    let srv_incomplete = MockServer::start(|req| match req.path.as_str() {
        "/mooc2-ans/mycourse/stu-job-info" => MockResp::ok_json(json!({
            "jobArray": [{"clazzId": "1001", "jobCount": 5, "jobFinishCount": 3}]
        })),
        "/mooc2-ans/mycourse/studentcourse" => MockResp::ok_text(r#"<div class="chapter_unit"></div>"#),
        _ => MockResp::ok_text("ok"),
    });
    let cx_inc = Arc::new(Chaoxing::new(
        Account::default(),
        None,
        ChaoxingOptions {
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv_incomplete.base_url),
        Some(make_test_session()),
        CancelToken::new(),
    ));
    let mut cfg2 = cfg.clone();
    cfg2.add_learning_count = true;
    cfg2.target_count = 3;
    cfg2.remedy_rounds = 2;
    let code_inc = run_study_pipeline(Arc::clone(&cx_inc), &[c1], &cfg2).unwrap();
    assert_eq!(code_inc, 1, "incomplete course must exit 1");
    let ajax_calls = srv_incomplete
        .requests()
        .iter()
        .filter(|r| r.path.contains("studentstudyAjax"))
        .count();
    assert_eq!(
        ajax_calls, 0,
        "safety gate violated: add_learning_count ran despite progress_code != 0"
    );

    // Ensure process_courses is also exercised directly
    assert!(process_courses(cx_inc, &[], &cfg2).unwrap());
}

#[test]
fn stage4_1_integer_marg_defaults_rt_persistence_and_judgement_unknown() {
    let dir = tempdir().unwrap();
    // Seed a judgement question whose bank answer is unrecognized ("不确定")
    std::fs::write(
        dir.path().join("quiz_answers.json"),
        serde_json::to_string(&json!({
            "by_id": {"950": "不确定"},
            "by_title": {}
        }))
        .unwrap(),
    )
    .unwrap();

    let srv = MockServer::start(|req| match req.path.as_str() {
        "/mooc-ans/mycourse/studentstudyAjax" => MockResp::ok_text("<div>ok</div>"),
        "/api/monitor" => MockResp::ok_text("jsonp()"),
        "/mooc-ans/knowledge/cards" => {
            let q = parse_query_map(&req.query);
            if q.get("num").map(String::as_str) != Some("0") {
                return MockResp::ok_text("<div>empty</div>");
            }
            // Integer JSON fields for knowledgeid, cpi, cardid
            MockResp::ok_text(
                r#"<script>mArg = {"defaults": {"knowledgeid": 8888, "cpi": 7777, "cardid": 6666, "ktoken": "kt_int"}, "attachments": [{"type": "read", "job": true, "jobid": "rd_int", "jtoken": "rjt_int"}]};</script>"#,
            )
        }
        "/ananas/job/readv2" => {
            let q = parse_query_map(&req.query);
            assert_eq!(q.get("knowledgeid").map(String::as_str), Some("8888"));
            MockResp::ok_json(json!({"status": true, "msg": "已完成"}))
        }
        "/ananas/status/obj_int_vid" => MockResp::ok_json(json!({
            "status": "success",
            "dtoken": "dt_int",
            "duration": 90,
            "crc": "c",
            "key": "k"
        })),
        "/mooc-ans/richvideo/initdatawithviewerV2" => MockResp::ok_json(json!([])),
        p if p.starts_with("/mooc-ans/multimedia/log/a/") => {
            let q = parse_query_map(&req.query);
            if q.get("rt").map(String::as_str) == Some("0.9") {
                return MockResp {
                    status: 403,
                    content_type: "text/plain".into(),
                    extra_headers: Vec::new(),
                    body: b"bad rt".to_vec(),
                };
            }
            let passed = q.get("isdrag").map(String::as_str) == Some("4");
            MockResp::ok_json(json!({"isPassed": passed}))
        }
        "/mooc-ans/api/work" => {
            let q = parse_query_map(&req.query);
            assert_eq!(q.get("cpi").map(String::as_str), Some("7777"));
            assert_eq!(q.get("knowledgeid").map(String::as_str), Some("8888"));
            MockResp::ok_text(
                r#"
                <form>
                  <input type="hidden" name="courseId" value="2001" />
                  <input type="hidden" name="workId" value="w_int" />
                  <input type="hidden" name="workAnswerId" value="wa_int" />
                  <div class="singleQuesId" data="950">
                    <div class="TiMu" data="3">
                      <div class="Zy_TItle">1. 判断题未知文本测试</div>
                    </div>
                  </div>
                </form>
                "#,
            )
        }
        "/mooc-ans/work/addStudentWorkNew" => {
            let form = parse_query_map(&req.body);
            // Unknown judgement answer must NOT count as covered -> cover_rate=0% < 80% -> pyFlag="1"
            assert_eq!(form.get("pyFlag").map(String::as_str), Some("1"));
            MockResp::ok_json(json!({"status": true, "msg": "保存成功"}))
        }
        _ => MockResp::ok_text("ok"),
    });

    let sess = make_test_session();
    sess.cookie_jar().set("127.0.0.1", "_uid", "u888");
    sess.cookie_jar().set("127.0.0.1", "fid", "1024");
    let mut tcfg = TikuConfig::default();
    tcfg.provider = "Local".into();
    tcfg.submit = true;
    tcfg.cover_rate = 0.8;
    tcfg.bank_dir = dir.path().to_string_lossy().into_owned();
    let tiku = TikuLocal::from_config(&tcfg, dir.path());

    let cx = Chaoxing::new(
        Account::default(),
        Some(tiku),
        ChaoxingOptions {
            timing_scale: 0.0,
            test_video_step_sec: 15.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        CancelToken::new(),
    );
    let course = CourseInfo {
        id: "c1".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "1001".into(),
        course_id: "2001".into(),
        cpi: "3001".into(),
        title: "整型字段测试课".into(),
        desc: String::new(),
        teacher: String::new(),
    };
    let pt = cx_native::decode::CoursePointItem {
        id: "8888".into(),
        title: "第一节".into(),
        job_count: json!(1),
        has_finished: false,
        need_unlock: false,
    };

    // 1) get_job_list extracts integer cardid=6666 and knowledgeid=8888, cpi=7777
    let (jobs, jinfo) = cx.get_job_list(&course, &pt).unwrap();
    assert_eq!(jobs.len(), 1);
    assert_eq!(jobs[0].get("_card_id").and_then(Value::as_str), Some("6666"));
    // 2) study_read forwards integer knowledgeid=8888
    assert_eq!(cx.study_read(&course, &jobs[0], &jinfo).unwrap(), StudyResult::Success);
    // 3) study_work forwards integer cpi=7777 & knowledgeid=8888, and treats judgement==-1 as uncovered
    let wjob = json!({"type": "workid", "jobid": "work-w_int", "enc": "e_int"});
    assert_eq!(cx.study_work(&course, &wjob, &jinfo).unwrap(), StudyResult::Success);
    // 4) study_video with integer knowledgeid=8888 fires /api/monitor AND persists winning rt="1"
    let mut vjob = json!({
        "type": "video",
        "jobid": "v_int",
        "name": "整型监控测试.mp4",
        "otherinfo": "nodeId_8888-cpi_7777",
        "objectid": "obj_int_vid",
        "playTime": 0,
        "rt": ""
    });
    assert_eq!(
        cx.study_video(&course, &mut vjob, &jinfo, 1.0, "Video").unwrap(),
        StudyResult::Success
    );
    assert_eq!(vjob.get("rt").and_then(Value::as_str), Some("1"));
    let reqs = srv.requests();
    let rt09_calls = reqs
        .iter()
        .filter(|r| r.path.starts_with("/mooc-ans/multimedia/log/a/") && parse_query_map(&r.query).get("rt").map(String::as_str) == Some("0.9"))
        .count();
    assert_eq!(rt09_calls, 1, "winning rt=1 must be persisted so rt=0.9 is only probed once");
    let monitor_hits = reqs
        .iter()
        .filter(|r| {
            r.path == "/api/monitor"
                && r.headers
                    .get("referer")
                    .map(|h| h.contains("chapterId=8888"))
                    .unwrap_or(false)
        })
        .count();
    assert!(monitor_hits >= 2, "expected /api/monitor with chapterId=8888 during study_video");
}

#[test]
fn stage4_1_captcha_cookie_continuity_and_domain_isolation() {
    let srv = MockServer::start(|req| match req.path.as_str() {
        "/api/login" => MockResp {
            status: 404,
            content_type: "text/plain".into(),
            extra_headers: Vec::new(),
            body: b"no auth".to_vec(),
        },
        "/api/ocr" => MockResp::ok_json(json!({"result": "ab12"})),
        "/processVerifyPng.ac" => {
            let ck = req.headers.get("cookie").cloned().unwrap_or_default();
            assert!(ck.contains("JSESSIONID=mooc_good"), "expected target host cookie, got: {ck}");
            assert!(!ck.contains("passport_bad"), "leaked cross-domain passport2 cookie: {ck}");
            MockResp {
                status: 200,
                content_type: "image/png".into(),
                extra_headers: vec![("Set-Cookie".into(), "cap_bind=png_token_77; Path=/".into())],
                body: vec![0x89, b'P', b'N', b'G', 9, 8, 7, 6],
            }
        }
        "/html/processVerify.ac" => {
            let ck = req.headers.get("cookie").cloned().unwrap_or_default();
            assert!(
                ck.contains("cap_bind=png_token_77"),
                "Set-Cookie from /processVerifyPng.ac was NOT sent back: {ck}"
            );
            assert!(ck.contains("JSESSIONID=mooc_good"), "missing host cookie: {ck}");
            assert!(!ck.contains("passport_bad"), "cross-domain cookie collision: {ck}");
            MockResp {
                status: 302,
                content_type: "text/plain".into(),
                extra_headers: vec![
                    ("Location".into(), "/mooc-ans/ok".into()),
                    ("Set-Cookie".into(), "verified=1; Path=/".into()),
                ],
                body: Vec::new(),
            }
        }
        _ => MockResp::ok_text("ok"),
    });

    let sess = make_test_session();
    sess.cookie_jar()
        .set("passport2.chaoxing.com", "JSESSIONID", "passport_bad");
    sess.cookie_jar()
        .set("127.0.0.1", "JSESSIONID", "mooc_good");

    let mut cap = CxCaptcha::new(&sess, &srv.base_url, "TestUA", "", &srv.base_url).unwrap();
    assert!(cap.try_pass(), "captcha flow must inherit Set-Cookie and pass");
    assert_eq!(cap.jar.get("cap_bind").as_deref(), Some("png_token_77"));
    assert_eq!(cap.jar.get("verified").as_deref(), Some("1"));
}

#[test]
fn stage4_1_direct_net_doh_cooldown_self_healing() {
    use cx_native::direct_net::DirectNetProbe;
    use std::net::Ipv4Addr;

    struct FlakyDohProbe {
        calls: AtomicUsize,
    }
    impl DirectNetProbe for FlakyDohProbe {
        fn system_dns_is_fake_ip(&self) -> bool {
            true
        }
        fn detect_physical_lan_ipv4(&self) -> Option<Ipv4Addr> {
            Some(Ipv4Addr::new(10, 20, 2, 247))
        }
        fn batch_resolve(&self, _hosts: &[&str], _lan_ip: Ipv4Addr) -> HashMap<String, Ipv4Addr> {
            let n = self.calls.fetch_add(1, Ordering::SeqCst);
            if n == 0 {
                // First attempt simulates AliDNS transient timeout -> empty map
                HashMap::new()
            } else {
                let mut m = HashMap::new();
                m.insert("mooc1.chaoxing.com".to_string(), Ipv4Addr::new(111, 13, 100, 91));
                m
            }
        }
        fn resolve_one(&self, _host: &str, _lan_ip: Ipv4Addr) -> Option<Ipv4Addr> {
            None
        }
    }

    let mgr = Arc::new(DirectNetManager::with_probe(Arc::new(FlakyDohProbe {
        calls: AtomicUsize::new(0),
    })));
    let sess = SessionManager::new(Arc::clone(&mgr));
    sess.set_proxy("", false);

    // 1st call: DoH fails -> must NOT cache plain client permanently as initialized
    let _c1 = sess.get_client_for_url("https://mooc1.chaoxing.com").unwrap();
    assert!(!mgr.is_initialized());
    assert!(!mgr.is_active());

    // Simulate cooldown expiry -> 2nd call MUST re-run ensure_ready and self-heal direct mode
    mgr.reset_retry_cooldown();
    let _c2 = sess.get_client_for_url("https://mooc1.chaoxing.com").unwrap();
    assert!(mgr.is_initialized());
    assert!(mgr.is_active());
    assert_eq!(
        mgr.resolve_chaoxing_host("mooc1.chaoxing.com"),
        Some(Ipv4Addr::new(111, 13, 100, 91))
    );
}

#[test]
fn stage4_1_concurrent_work_rollback_isolation_and_mixed_error_notopen_gate() {
    let dir = tempdir().unwrap();
    std::fs::write(
        dir.path().join("quiz_answers.json"),
        serde_json::to_string(&json!({
            "by_id": {"961": "A"},
            "by_title": {}
        }))
        .unwrap(),
    )
    .unwrap();

    let redo_submits = Arc::new(AtomicUsize::new(0));
    let redo_submits_c = Arc::clone(&redo_submits);
    let low_py_flag = Arc::new(Mutex::new(String::new()));
    let low_py_flag_c = Arc::clone(&low_py_flag);

    let srv_work = MockServer::start(move |req| match req.path.as_str() {
        "/mooc-ans/api/work" => {
            let q = parse_query_map(&req.query);
            let wid = q.get("workId").map(String::as_str).unwrap_or("");
            if wid == "w_redo" {
                MockResp::ok_text(
                    r#"<form><input type="hidden" name="workId" value="w_redo"/><input type="hidden" name="workAnswerId" value="wa_r"/>
                    <div class="singleQuesId" data="961"><div class="TiMu" data="0"><div class="Zy_TItle">1. 重做题</div><ul><li>A 正确</li><li>B 错</li></ul></div></div></form>"#,
                )
            } else {
                // Slight delay so w_redo advances into attempt 1 first
                thread::sleep(std::time::Duration::from_millis(40));
                MockResp::ok_text(
                    r#"<form><input type="hidden" name="workId" value="w_low"/><input type="hidden" name="workAnswerId" value="wa_l"/>
                    <div class="singleQuesId" data="962"><div class="TiMu" data="0"><div class="Zy_TItle">1. 无题库低覆盖题</div><ul><li>A 选1</li><li>B 选2</li></ul></div></div></form>"#,
                )
            }
        }
        "/mooc-ans/work/addStudentWorkNew" => {
            let form = parse_query_map(&req.body);
            if form.get("workId").map(String::as_str) == Some("w_redo") {
                redo_submits_c.fetch_add(1, Ordering::SeqCst);
            } else if form.get("workId").map(String::as_str) == Some("w_low") {
                *low_py_flag_c.lock().unwrap() = form.get("pyFlag").cloned().unwrap_or_default();
            }
            MockResp::ok_json(json!({"status": true, "msg": "ok"}))
        }
        "/mooc-ans/work/record-list" => {
            let n = redo_submits_c.load(Ordering::SeqCst);
            let score = if n <= 1 { "0" } else { "100" };
            MockResp::ok_text(&format!(r#"<span class="viewNum">第{n}次</span><span class="viewScore">{score}分</span>"#))
        }
        "/mooc-ans/work/record-detail" => {
            let n = redo_submits_c.load(Ordering::SeqCst);
            let my = if n <= 1 { "B" } else { "A" };
            MockResp::ok_text(&format!(
                r#"<div class="TiMu singleQuesId" data="961"><div class="Zy_TItle"><span class="newZy_TItle">【单选题】</span>重做题</div><span>我的答案：</span><div class="fl answerCon">{my}</div><span>正确答案：</span><div class="fl answerCon">A</div></div>"#
            ))
        }
        _ => MockResp::ok_text("ok"),
    });

    let mut tcfg = TikuConfig::default();
    tcfg.provider = "Local".into();
    tcfg.submit = true;
    tcfg.cover_rate = 0.8;
    tcfg.submit_low_cover = false;
    tcfg.bank_dir = dir.path().to_string_lossy().into_owned();
    let tiku = TikuLocal::from_config(&tcfg, dir.path());

    let cx = Arc::new(Chaoxing::new(
        Account::default(),
        Some(tiku),
        ChaoxingOptions {
            work_redo_enabled: true,
            work_max_retries: 2,
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv_work.base_url),
        Some(make_test_session()),
        CancelToken::new(),
    ));
    let course = CourseInfo {
        id: "c1".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "1001".into(),
        course_id: "2001".into(),
        cpi: "3001".into(),
        title: "并发测验课".into(),
        desc: String::new(),
        teacher: String::new(),
    };
    let jinfo = Map::new();
    let cx1 = Arc::clone(&cx);
    let c1 = course.clone();
    let ji1 = jinfo.clone();
    let h1 = thread::spawn(move || {
        let j = json!({"type": "workid", "jobid": "work-w_redo", "enc": "e1"});
        cx1.study_work(&c1, &j, &ji1).unwrap()
    });
    let cx2 = Arc::clone(&cx);
    let c2 = course.clone();
    let ji2 = jinfo.clone();
    let h2 = thread::spawn(move || {
        let j = json!({"type": "workid", "jobid": "work-w_low", "enc": "e2"});
        cx2.study_work(&c2, &j, &ji2).unwrap()
    });
    assert_eq!(h1.join().unwrap(), StudyResult::Success);
    assert_eq!(h2.join().unwrap(), StudyResult::Success);
    assert_eq!(redo_submits.load(Ordering::SeqCst), 2);
    assert_eq!(
        low_py_flag.lock().unwrap().as_str(),
        "1",
        "concurrent redo in sibling chapter must NOT bypass low-cover pyFlag=1 draft guard"
    );

    // Part B: Mixed Success + Error + NotOpen (then unlocked) must return Ok(false)
    let p1_done = Arc::new(AtomicBool::new(false));
    let p1_done_c = Arc::clone(&p1_done);
    let srv_mix = MockServer::start(move |req| match req.path.as_str() {
        "/mooc2-ans/mycourse/studentcourse" => MockResp::ok_text(
            r#"<div class="chapter_unit"><ul>
              <li><div id="cur201"><a class="clicktitle">2.1 正常成功</a></div></li>
              <li><div id="cur202"><a class="clicktitle">2.2 持久失败</a></div></li>
              <li><div id="cur203"><a class="clicktitle">2.3 运行时解锁</a></div></li>
            </ul></div>"#,
        ),
        "/mooc-ans/mycourse/studentstudyAjax" => MockResp::ok_text("<div>ok</div>"),
        "/api/monitor" => MockResp::ok_text("jsonp()"),
        "/mooc-ans/knowledge/cards" => {
            let q = parse_query_map(&req.query);
            if q.get("num").map(String::as_str) != Some("0") {
                return MockResp::ok_text("<div>empty</div>");
            }
            match q.get("knowledgeid").map(String::as_str).unwrap_or("") {
                "201" => MockResp::ok_text(
                    r#"<script>mArg = {"defaults": {"knowledgeid": 201}, "attachments": [{"type": "document", "job": true, "jobid": "d201", "jtoken": "j1", "otherInfo": "nodeId_201-x"}]};</script>"#,
                ),
                "202" => MockResp::ok_text(
                    r#"<script>mArg = {"defaults": {"knowledgeid": 202}, "attachments": [{"type": "document", "job": true, "jobid": "d202", "jtoken": "j2", "otherInfo": "nodeId_202-x"}]};</script>"#,
                ),
                "203" => {
                    if !p1_done_c.load(Ordering::SeqCst) {
                        MockResp::ok_text("<div>章节未开放</div>")
                    } else {
                        MockResp::ok_text(
                            r#"<script>mArg = {"defaults": {"knowledgeid": 203}, "attachments": [{"type": "document", "job": true, "jobid": "d203", "jtoken": "j3", "otherInfo": "nodeId_203-x"}]};</script>"#,
                        )
                    }
                }
                _ => MockResp::ok_text("<div>empty</div>"),
            }
        }
        "/ananas/job/document" => {
            let q = parse_query_map(&req.query);
            match q.get("jobid").map(String::as_str).unwrap_or("") {
                "d201" => {
                    // Delay slightly so chapter 203 observes NOT_OPEN during parallel phase
                    thread::sleep(std::time::Duration::from_millis(30));
                    p1_done_c.store(true, Ordering::SeqCst);
                    MockResp::ok_json(json!({"status": true}))
                }
                "d202" => MockResp {
                    status: 500,
                    content_type: "text/plain".into(),
                    extra_headers: Vec::new(),
                    body: b"fail".to_vec(),
                },
                _ => MockResp::ok_json(json!({"status": true})),
            }
        }
        _ => MockResp::ok_text("ok"),
    });

    let cx_mix = Arc::new(Chaoxing::new(
        Account::default(),
        None,
        ChaoxingOptions {
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv_mix.base_url),
        Some(make_test_session()),
        CancelToken::new(),
    ));
    let mut cfg = CommonConfig::default();
    cfg.jobs = 4;
    cfg.auto_sequential_unlock = true;
    cfg.notopen_action = "continue".into();
    cfg.retry_interval = 0.0;
    cfg.course_switch_delay = 0.0;
    let ok = process_courses(cx_mix, &[course], &cfg).unwrap();
    assert!(!ok, "Chapter 202 Error MUST NOT be swallowed when Chapter 203 unlocks");
}

#[test]
fn stage4_1_live_string_numbers_custom_bank_dir_and_local_job_retry() {
    let dir = tempdir().unwrap();
    let custom_bank = dir.path().join("brand_new_custom_bank");
    assert!(!custom_bank.exists());

    let save_calls = Arc::new(AtomicUsize::new(0));
    let save_calls_c = Arc::clone(&save_calls);
    let doc1_tries = Arc::new(AtomicUsize::new(0));
    let doc1_tries_c = Arc::clone(&doc1_tries);

    let srv = MockServer::start(move |req| match req.path.as_str() {
        "/ananas/live/liveinfo" => MockResp::ok_json(json!({
            "temp": {"data": {"duration": "60", "timeLong": "60000", "percentValue": "100"}}
        })),
        "/saveTimePc" => {
            save_calls_c.fetch_add(1, Ordering::SeqCst);
            MockResp::ok_text("@success")
        }
        "/mooc-ans/richvideo/initdatawithviewerV2" => MockResp::ok_json(json!([{
            "style": "QUIZ",
            "datas": [{
                "resourceId": "qz_custom",
                "startTime": 0,
                "description": "自定义目录回写弹题",
                "questionType": "单选题",
                "memberinfo": "m",
                "options": [{"name": "A", "description": "对"}]
            }]
        }])),
        "/mooc-ans/question/quiz-validation" => MockResp::ok_json(json!({"isRight": true})),
        "/mooc2-ans/mycourse/studentcourse" => MockResp::ok_text(
            r#"<div class="chapter_unit"><ul>
              <li><div id="cur301"><a class="clicktitle">3.1 瞬断重试</a></div></li>
              <li><div id="cur302"><a class="clicktitle">3.2 正常并发</a></div></li>
            </ul></div>"#,
        ),
        "/mooc-ans/mycourse/studentstudyAjax" => MockResp::ok_text("<div>ok</div>"),
        "/api/monitor" => MockResp::ok_text("jsonp()"),
        "/mooc-ans/knowledge/cards" => {
            let q = parse_query_map(&req.query);
            if q.get("num").map(String::as_str) != Some("0") {
                return MockResp::ok_text("<div>empty</div>");
            }
            let kid = q.get("knowledgeid").map(String::as_str).unwrap_or("");
            MockResp::ok_text(&format!(
                r#"<script>mArg = {{"defaults": {{"knowledgeid": {kid}}}, "attachments": [{{"type": "document", "job": true, "jobid": "d{kid}", "jtoken": "jt", "otherInfo": "nodeId_{kid}-x"}}]}};</script>"#
            ))
        }
        "/ananas/job/document" => {
            let q = parse_query_map(&req.query);
            if q.get("jobid").map(String::as_str) == Some("d301")
                && doc1_tries_c.fetch_add(1, Ordering::SeqCst) == 0
            {
                return MockResp {
                    status: 500,
                    content_type: "text/plain".into(),
                    extra_headers: Vec::new(),
                    body: b"transient error".to_vec(),
                };
            }
            MockResp::ok_json(json!({"status": true}))
        }
        _ => MockResp::ok_text("ok"),
    });

    let sess = make_test_session();
    let cancel = CancelToken::new();

    // Part A: Live string numbers -> immediately finished, 0 /saveTimePc calls
    let live = Live::new(
        &sess,
        &srv.base_url,
        &srv.base_url,
        json!({"property": {"title": "字符串数值直播", "liveId": 1, "streamName": "s", "vdoid": "v", "_jobid": "j"}}),
        "u1".into(),
        "1001".into(),
        "301".into(),
        "2001".into(),
    );
    assert!(LiveProcessor::run_live(&live, 1.0, 0.0, &cancel));
    assert_eq!(save_calls.load(Ordering::SeqCst), 0);

    // Part B: VideoQuizSolver creates & writes to non-existent custom bank_dir instead of default bank
    let course = CourseInfo {
        id: "c1".into(),
        info: String::new(),
        roleid: String::new(),
        clazz_id: "1001".into(),
        course_id: "2001".into(),
        cpi: "3001".into(),
        title: "自定义目录课".into(),
        desc: String::new(),
        teacher: String::new(),
    };
    let mut solver = cx_native::video_quiz::VideoQuizSolver::new(
        &sess,
        &srv.base_url,
        &course,
        json!({"mid": "mid_custom", "objectid": "o1", "name": "v1"}),
        None,
        &custom_bank.to_string_lossy(),
        dir.path(),
        true,
        0.0,
        &cancel,
    );
    solver.prepare(false);
    assert!(
        custom_bank.join("answers.json").is_file(),
        "VideoQuizSolver must write into newly created custom bank_dir"
    );

    // Part C: Local retry without cancelling sibling chapter or misreporting BrowserStudyStopped
    let cx = Arc::new(Chaoxing::new(
        Account::default(),
        None,
        ChaoxingOptions {
            timing_scale: 0.0,
            ..ChaoxingOptions::default()
        },
        Endpoints::all_to(&srv.base_url),
        Some(Arc::clone(&sess)),
        CancelToken::new(),
    ));
    let mut cfg = CommonConfig::default();
    cfg.jobs = 2;
    cfg.retry_interval = 0.0;
    cfg.course_switch_delay = 0.0;
    assert!(process_courses(cx, &[course], &cfg).unwrap());
    assert_eq!(doc1_tries.load(Ordering::SeqCst), 2);
}
