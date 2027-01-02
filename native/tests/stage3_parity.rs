use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

use cx_native::answer::{
    check_completion, check_judgement, check_multiple, check_single, cut, sequence_matcher_ratio,
    strip_question_number, QuestionQuery, TikuLocal,
};
use cx_native::bank_store::{
    extract_exam_detail_url, normalize_question_key, parse_exam_look_answers,
    parse_work_yipiyue_answers, BankStore,
};
use cx_native::config::TikuConfig;
use cx_native::decode::{
    decode_course_card, decode_course_folder, decode_course_list, decode_course_point,
    decode_questions_info, extract_course_enc, normalize_answer_text, parse_work_record_detail,
};
use cx_native::font_decoder::{
    decrypt_with_dao, font2map_from_data_url, global_font_dao, translate_kx_radicals, FontDecoder,
    FontHashDao,
};
use serde_json::{json, Value};
use tempfile::tempdir;

fn fixture_path() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .expect("workspace parent")
        .join("parity_fixtures")
        .join("stage3_bank_decode_font.json")
}

fn load_fixture() -> Value {
    let raw = fs::read_to_string(fixture_path()).expect("read stage3 fixture");
    serde_json::from_str(&raw).expect("parse stage3 fixture")
}

#[test]
fn stage3_norm_cut_format_and_seq_matcher_parity() {
    let fx = load_fixture();

    for case in fx["norm_vectors"].as_array().unwrap() {
        let inp = case["input"].as_str().unwrap();
        let exp_norm = case["normalize_question_key"].as_str().unwrap();
        let exp_strip = case["strip_question_number"].as_str().unwrap();
        assert_eq!(
            normalize_question_key(inp),
            exp_norm,
            "normalize_question_key mismatch for {inp:?}"
        );
        assert_eq!(
            strip_question_number(inp),
            exp_strip,
            "strip_question_number mismatch for {inp:?}"
        );
    }

    for case in fx["cut_vectors"].as_array().unwrap() {
        let inp = case["input"].as_str();
        let actual = cut(inp);
        let expected: Option<Vec<String>> = case["expected"].as_array().map(|arr| {
            arr.iter()
                .map(|v| v.as_str().unwrap().to_string())
                .collect()
        });
        assert_eq!(actual, expected, "cut mismatch for {inp:?}");
    }

    for case in fx["format_answer_vectors"].as_array().unwrap() {
        let ans = case["answer"].as_str();
        let qtype = case["qtype"].as_str().unwrap();
        let expected = case["expected"].as_str().map(ToOwned::to_owned);
        assert_eq!(
            TikuLocal::format_answer(ans, qtype),
            expected,
            "format_answer mismatch for ({ans:?}, {qtype})"
        );
    }

    for case in fx["seq_matcher_vectors"].as_array().unwrap() {
        let a = case["a"].as_str().unwrap();
        let b = case["b"].as_str().unwrap();
        let exp = case["ratio"].as_f64().unwrap();
        let got = sequence_matcher_ratio(a, b);
        assert!(
            (got - exp).abs() < 1e-11,
            "SequenceMatcher ratio mismatch for ({a:?}, {b:?}): got={got}, exp={exp}"
        );
    }

    // Extra unit checks on answer checkers
    assert!(check_single(Some("A")));
    assert!(!check_single(Some("A|B")));
    assert!(!check_single(None));
    assert!(check_multiple(Some("A,B")));
    assert!(!check_multiple(Some("")));
    assert_eq!(check_judgement("对", &[], &[]), 1);
    assert_eq!(check_judgement("错误", &[], &[]), 0);
    assert_eq!(check_judgement("不确定", &[], &[]), -1);
    assert!(check_completion(Some("答案")));
    assert!(!check_completion(Some("")));
}

#[test]
fn stage3_real_production_bank_readonly_parity() {
    let fx = load_fixture();
    let bank_dir = PathBuf::from(fx["real_bank_dir"].as_str().unwrap());
    assert!(
        bank_dir.is_dir(),
        "production bank_dir missing: {}",
        bank_dir.display()
    );

    let project_root = Path::new(env!("CARGO_MANIFEST_DIR")).parent().unwrap();
    let py_exe = project_root.join("runtime").join("python.exe");
    let store = BankStore::new(bank_dir.clone(), None);
    let st = store.stats();

    // Live differential comparison against Python Oracle so real bank growth stays 100% parity-checked
    let exp_st: Value = if py_exe.is_file() {
        let out = std::process::Command::new(&py_exe)
            .args([
                "-B",
                "-X",
                "utf8",
                "-c",
                "import json, sys; from api.bank_store import BankStore; print(json.dumps(BankStore(sys.argv[1]).stats(), ensure_ascii=False))",
                bank_dir.to_string_lossy().as_ref(),
            ])
            .current_dir(project_root)
            .output()
            .expect("invoke python oracle for live bank stats");
        assert!(
            out.status.success(),
            "python bank stats failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        serde_json::from_slice(&out.stdout).expect("parse python bank stats json")
    } else {
        fx["real_bank_stats"].clone()
    };

    assert_eq!(st.bank_dir, exp_st["bank_dir"].as_str().unwrap());
    assert_eq!(st.exam_count, exp_st["exam_count"].as_u64().unwrap() as usize);
    assert_eq!(st.quiz_by_id, exp_st["quiz_by_id"].as_u64().unwrap() as usize);
    assert_eq!(
        st.quiz_by_title,
        exp_st["quiz_by_title"].as_u64().unwrap() as usize
    );
    assert_eq!(st.video_count, exp_st["video_count"].as_u64().unwrap() as usize);
    assert_eq!(
        st.missing_count,
        exp_st["missing_count"].as_u64().unwrap() as usize
    );

    let mut cfg = TikuConfig::default();
    cfg.provider = "Local".to_string();
    cfg.bank_dir = bank_dir.to_string_lossy().into_owned();
    let tiku = TikuLocal::from_config(&cfg, project_root);
    assert!(!tiku.disabled);

    for case in fx["real_bank_queries"].as_array().unwrap() {
        let qobj = &case["query"];
        let q = QuestionQuery {
            id: qobj["id"].as_str().unwrap_or(""),
            title: qobj["title"].as_str().unwrap_or(""),
            qtype: qobj["type"].as_str().unwrap_or("single"),
            exam_mode: qobj["exam_mode"].as_bool().unwrap_or(false),
        };
        let expected = case["expected"].as_str().map(ToOwned::to_owned);
        let actual = tiku.query(&q);
        assert_eq!(actual, expected, "TikuLocal::query mismatch for {qobj}");
    }
}

#[test]
fn stage3_decode_html_and_work_record_parity() {
    let fx = load_fixture();
    let df = &fx["decode_fixtures"];

    let cl_div = decode_course_list(df["course_list_div"]["html"].as_str().unwrap());
    assert_eq!(
        serde_json::to_value(&cl_div).unwrap(),
        df["course_list_div"]["expected"]
    );

    let cl_li = decode_course_list(df["course_list_li"]["html"].as_str().unwrap());
    assert_eq!(
        serde_json::to_value(&cl_li).unwrap(),
        df["course_list_li"]["expected"]
    );

    let cf = decode_course_folder(df["course_folder"]["html"].as_str().unwrap());
    assert_eq!(
        serde_json::to_value(&cf).unwrap(),
        df["course_folder"]["expected"]
    );

    let cp = decode_course_point(df["course_point"]["html"].as_str().unwrap());
    assert_eq!(
        serde_json::to_value(&cp).unwrap(),
        df["course_point"]["expected"]
    );

    let cp_fb = decode_course_point(df["course_point_fallback"]["html"].as_str().unwrap());
    assert_eq!(
        serde_json::to_value(&cp_fb).unwrap(),
        df["course_point_fallback"]["expected"]
    );

    for sample in df["extract_enc_samples"].as_array().unwrap() {
        assert_eq!(
            extract_course_enc(sample["html"].as_str().unwrap()),
            sample["expected"].as_str().unwrap()
        );
    }

    let (jobs, info) = decode_course_card(df["course_card"]["html"].as_str().unwrap());
    assert_eq!(Value::Array(jobs), df["course_card"]["expected_jobs"]);
    assert_eq!(Value::Object(info), df["course_card"]["expected_info"]);

    let (jobs_no, info_no) =
        decode_course_card(df["course_card_not_open"]["html"].as_str().unwrap());
    assert_eq!(
        Value::Array(jobs_no),
        df["course_card_not_open"]["expected_jobs"]
    );
    assert_eq!(
        Value::Object(info_no),
        df["course_card_not_open"]["expected_info"]
    );

    let qi = decode_questions_info(df["questions_info"]["html"].as_str().unwrap());
    assert_eq!(qi, df["questions_info"]["expected"]);

    let exam_html = df["exam_look"]["html"].as_str().unwrap();
    assert_eq!(
        extract_exam_detail_url(exam_html, ""),
        df["exam_look"]["expected_detail_url"].as_str().unwrap()
    );
    let exam_ans = parse_exam_look_answers(exam_html);
    assert_eq!(
        serde_json::to_value(&exam_ans).unwrap(),
        df["exam_look"]["expected_answers"]
    );

    for vec_case in fx["work_record_vectors"].as_array().unwrap() {
        let parsed = parse_work_record_detail(vec_case["html"].as_str().unwrap());
        assert_eq!(
            serde_json::to_value(&parsed).unwrap(),
            vec_case["expected"],
            "work_record mismatch for {}",
            vec_case["name"]
        );
    }

    for nat in fx["normalize_answer_text_vectors"].as_array().unwrap() {
        let inp = nat["input"].as_str();
        let exp = nat["expected"].as_str().unwrap();
        assert_eq!(
            normalize_answer_text(inp),
            exp,
            "normalize_answer_text mismatch for {inp:?}"
        );
    }
}

#[test]
fn stage3_pure_rust_ttf_font_decoder_parity() {
    let fx = load_fixture();
    let ff = &fx["font_fixtures"];

    let b64 = ff["synthetic_ttf_b64"].as_str().unwrap();
    let parsed_map = font2map_from_data_url(b64).expect("parse synthetic TTF");
    let expected_obj = ff["synthetic_fontmap"].as_object().unwrap();
    assert_eq!(parsed_map.len(), expected_obj.len());
    for (glyph_name, exp_md5) in expected_obj {
        assert_eq!(
            parsed_map.get(glyph_name).map(String::as_str),
            exp_md5.as_str(),
            "glyph hash mismatch for {glyph_name}"
        );
    }

    for case in ff["kx_radical_vectors"].as_array().unwrap() {
        let inp = case["input"].as_str().unwrap();
        let exp = case["expected"].as_str().unwrap();
        assert_eq!(translate_kx_radicals(inp), exp);
    }

    // Verify real resource/font_map_table.json loads cleanly
    let dao = global_font_dao();
    assert!(
        dao.char_map.len() > 1000 && dao.hash_map.len() > 1000,
        "font_map_table.json failed to load: len={}",
        dao.char_map.len()
    );

    // End-to-end custom DAO decrypt + HTML style#cxSecretStyle extraction test
    let mut custom_char_map = HashMap::new();
    custom_char_map.insert(
        "uni5B66".to_string(),
        expected_obj["uni4E00"].as_str().unwrap().to_string(),
    );
    custom_char_map.insert(
        "uni4E60".to_string(),
        expected_obj["uni4E8C"].as_str().unwrap().to_string(),
    );
    let custom_hash_map: HashMap<String, String> = custom_char_map
        .iter()
        .map(|(k, v)| (v.clone(), k.clone()))
        .collect();
    let custom_dao = FontHashDao {
        char_map: custom_char_map,
        hash_map: custom_hash_map,
    };
    assert_eq!(decrypt_with_dao(&parsed_map, "一二⼀", &custom_dao), "学习一");

    let html_with_font = format!(
        r#"<style id="cxSecretStyle">@font-face{{src:url('data:application/font-ttf;charset=utf-8;base64,{b64}')}}</style>"#
    );
    let fd = FontDecoder::from_html(&html_with_font);
    assert!(fd.is_ready(), "FontDecoder::from_html should parse embedded TTF");
}

#[test]
fn stage3_bank_store_crud_harvest_merge_export_and_exam_guard() {
    let dir = tempdir().unwrap();
    let store = BankStore::new(dir.path().to_path_buf(), None);

    // A corrupt file can be inspected but must never be silently reinitialized.
    fs::write(store.exam_path(), "{corrupt json").unwrap();
    assert_eq!(store.stats().exam_count, 0);

    // Seed exam_missing.json with one resolvable item and one unresolved item
    fs::write(
        store.missing_path(),
        serde_json::to_string(&json!({
            "items": [
                {"stem": "1. (单选题, 2.0 分) 显式正确答案测试题"},
                {"stem": "尚未收割的缺失题干"}
            ]
        }))
        .unwrap(),
    )
    .unwrap();
    assert_eq!(store.stats().missing_count, 2);

    // Harvest exam look HTML (must skip partial score question #3 and prune resolved missing #1)
    let fx = load_fixture();
    let exam_html = fx["decode_fixtures"]["exam_look"]["html"].as_str().unwrap();
    let err = store.harvest_exam_look_html(exam_html).unwrap_err();
    assert!(err.to_string().contains("exam_answers.json"));
    assert_eq!(fs::read_to_string(store.exam_path()).unwrap(), "{corrupt json");
    assert_eq!(store.stats().missing_count, 2);
    // Explicitly repair the disposable fixture; run the original success path as well.
    fs::write(store.exam_path(), "{}").unwrap();
    let added_exam = store.harvest_exam_look_html(exam_html).unwrap();
    assert_eq!(added_exam, 3);
    assert_eq!(store.stats().exam_count, 3);
    assert_eq!(store.stats().missing_count, 1);

    // Harvest work yipiyue HTML: full score harvested, wrong/bandui skipped, font-cxsecret scoped
    let work_html = r#"
    <div class="TiMu singleQuesId" data="77001">
      <div class="Zy_TItle"><span class="newZy_TItle">【单选题】</span><div class="qtContent">1. 已批阅正确测验题干</div></div>
      <ul class="qtDetail"><li><i>A.</i><a>正确选项文本</a></li><li><i>B.</i><a>错误选项文本</a></li></ul>
      <div class="newAnswerBx">
        <div class="myAnswer"><span class="answerFont">我的答案：</span><span class="answerCon">A</span></div>
        <span class="marking_dui"></span>
      </div>
    </div>
    <div class="TiMu singleQuesId" data="77002">
      <div class="Zy_TItle"><span class="newZy_TItle">【多选题】</span><div class="qtContent">2. 半对严禁收割题干</div></div>
      <div class="newAnswerBx">
        <div class="myAnswer"><span class="answerFont">我的答案：</span><span class="answerCon">A</span></div>
        <span class="marking_dui"></span><span class="marking_bandui"></span>
      </div>
    </div>
    <div class="TiMu singleQuesId" data="77003">
      <div class="Zy_TItle"><span class="newZy_TItle">【单选题】</span><div class="qtContent">3. 纯字母测验无选项文本</div></div>
      <div class="newAnswerBx">
        <div class="rightAnswer"><span class="answerFont">正确答案：</span><span class="answerCon">C</span></div>
      </div>
    </div>
    "#;
    let parsed_work = parse_work_yipiyue_answers(work_html);
    assert_eq!(parsed_work.len(), 2, "must skip bandui item");
    let (n_parsed, n_added) = store.harvest_work_yipiyue_html(work_html).unwrap();
    assert_eq!(n_parsed, 2);
    assert_eq!(n_added, 2);

    // Upsert video answer + dedup
    assert!(store.upsert_video_answer("视频弹题测试题干", "A").unwrap());
    assert!(!store.upsert_video_answer("视频弹题测试题干", "A").unwrap());
    assert!(store.upsert_video_answer("视频弹题测试题干", "B").unwrap());

    // Search matches both stem and answer
    let hits_stem = store.search_all("满分为");
    assert_eq!(hits_stem.len(), 0);
    let hits_ans = store.search_all("选项乙");
    assert!(hits_ans.iter().any(|h| h.source == "考试"));

    // Export index files (CSV UTF-8 BOM + merged JSON)
    let meta = store.export_index_files().unwrap();
    assert_eq!(meta["video_count"], 1);
    let csv_bytes = fs::read(store.csv_path()).unwrap();
    assert!(csv_bytes.starts_with(b"\xEF\xBB\xBF"));
    assert!(store.merged_path().is_file());

    // Merge into a fresh target bank via merged JSON
    let dst_dir = tempdir().unwrap();
    let dst_store = BankStore::new(dst_dir.path().to_path_buf(), None);
    let merged_counts = dst_store
        .merge_external_bank(&store.merged_path(), false)
        .unwrap();
    assert!(merged_counts["exam"] >= 4);
    assert!(merged_counts["quiz"] >= 4);
    assert_eq!(merged_counts["video"], 1);

    // Verify exam_mode letter-only guard in TikuLocal
    let mut cfg = TikuConfig::default();
    cfg.provider = "Local".to_string();
    cfg.bank_dir = dir.path().to_string_lossy().into_owned();
    let tiku = TikuLocal::from_config(&cfg, dir.path());

    // Question 77003 only exists in quiz bank with letter-only "C" -> quiz mode returns "C", exam_mode MUST return None
    let q_quiz = QuestionQuery {
        id: "77003",
        title: "纯字母测验无选项文本",
        qtype: "single",
        exam_mode: false,
    };
    assert_eq!(tiku.query(&q_quiz), Some("C".to_string()));
    let q_exam = QuestionQuery {
        id: "77003",
        title: "纯字母测验无选项文本",
        qtype: "single",
        exam_mode: true,
    };
    assert_eq!(tiku.query(&q_exam), None);

    // Question 77001 promoted text answer "正确选项文本" to exam bank -> exam_mode returns text answer
    let q_promoted = QuestionQuery {
        id: "",
        title: "已批阅正确测验题干",
        qtype: "single",
        exam_mode: true,
    };
    assert_eq!(tiku.query(&q_promoted), Some("正确选项文本".to_string()));
}
