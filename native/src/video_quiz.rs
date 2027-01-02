use std::collections::{HashMap, HashSet};
use std::env;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;
use std::time::Duration;

use rand::Rng;
use regex::Regex;
use reqwest::header::REFERER;
use serde_json::Value;

use crate::answer::{QuestionQuery, TikuLocal};
use crate::bank_store::{normalize_question_key, resolve_bank_dir, BankStore, ExamLookAnswer};
use crate::config::VIDEO_REFERER;
use crate::cookies::SessionManager;
use crate::decode::CourseInfo;
use crate::logger::logger;
use crate::scheduler::CancelToken;

pub const DEFAULT_MOOC1_BASE: &str = "https://mooc1.chaoxing.com";

pub fn normalize_stem(text: &str) -> String {
    normalize_question_key(text)
}

#[derive(Debug, Default)]
pub struct AnswerBank {
    pub path: PathBuf,
    pub entries: HashMap<String, String>,
}

impl AnswerBank {
    pub fn load(path: &Path) -> Self {
        let mut bank = Self {
            path: path.to_path_buf(),
            entries: HashMap::new(),
        };
        if !path.is_file() {
            return bank;
        }
        let Ok(raw) = fs::read_to_string(path) else {
            return bank;
        };
        let clean = raw.strip_prefix('\u{feff}').unwrap_or(&raw);
        let Ok(data) = serde_json::from_str::<Value>(clean) else {
            return bank;
        };

        let mut insert_pair = |title: &str, ans: &Value| {
            let k = normalize_stem(title);
            let v = match ans {
                Value::String(s) => s.trim().to_string(),
                Value::Object(m) => m
                    .get("answer")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string(),
                _ => String::new(),
            };
            if !k.is_empty() && !v.is_empty() {
                bank.entries.insert(k, v);
            }
        };

        match &data {
            Value::Object(obj) => {
                if let Some(q) = obj.get("questions") {
                    match q {
                        Value::Object(qmap) => {
                            for (title, ans) in qmap {
                                insert_pair(title, ans);
                            }
                        }
                        Value::Array(arr) => {
                            for row in arr {
                                if let Some(t) = row.get("title").and_then(Value::as_str) {
                                    if let Some(a) = row.get("answer") {
                                        insert_pair(t, a);
                                    }
                                }
                            }
                        }
                        _ => {}
                    }
                } else {
                    for (title, ans) in obj {
                        insert_pair(title, ans);
                    }
                }
            }
            Value::Array(arr) => {
                for row in arr {
                    if let Some(t) = row.get("title").and_then(Value::as_str) {
                        if let Some(a) = row.get("answer") {
                            insert_pair(t, a);
                        }
                    }
                }
            }
            _ => {}
        }
        bank
    }

    pub fn lookup(&self, stem: &str) -> Option<&str> {
        self.entries.get(&normalize_stem(stem)).map(String::as_str)
    }
}

pub fn extract_letters(question: &Value) -> (Vec<String>, HashMap<String, String>) {
    let mut letters = Vec::new();
    let mut descriptions = HashMap::new();
    if let Some(opts) = question.get("options").and_then(Value::as_array) {
        for (i, o) in opts.iter().enumerate() {
            let Some(obj) = o.as_object() else {
                continue;
            };
            let fallback = char::from(b'A' + (i as u8 % 26)).to_string();
            let name = obj
                .get("name")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(|s| s.to_ascii_uppercase())
                .unwrap_or(fallback);
            let desc = obj
                .get("description")
                .and_then(Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            letters.push(name.clone());
            descriptions.insert(name, desc);
        }
    }
    (letters, descriptions)
}

fn combinations_rec(
    items: &[String],
    size: usize,
    start: usize,
    cur: &mut Vec<String>,
    out: &mut Vec<String>,
) {
    if cur.len() == size {
        out.push(cur.join(","));
        return;
    }
    for i in start..items.len() {
        cur.push(items[i].clone());
        combinations_rec(items, size, i + 1, cur, out);
        cur.pop();
    }
}

pub fn candidate_answers(letters: &[String], qtype: &str) -> Vec<String> {
    if letters.is_empty() {
        return Vec::new();
    }
    if qtype.contains("多选") {
        let mut ordered = Vec::new();
        let mut cur = Vec::new();
        for size in 2..=letters.len() {
            combinations_rec(letters, size, 0, &mut cur, &mut ordered);
        }
        for l in letters {
            ordered.push(l.clone());
        }
        return ordered;
    }
    letters.to_vec()
}

fn map_qtype(qtype: &str) -> &'static str {
    if qtype.contains("判断") {
        "judgement"
    } else if qtype.contains("多选") {
        "multiple"
    } else if qtype.contains("填空") {
        "completion"
    } else {
        "single"
    }
}

pub fn solve_text_to_letters(
    raw: &str,
    letters: &[String],
    descriptions: &HashMap<String, String>,
) -> Option<String> {
    static RE_LETTERS_ONLY: OnceLock<Regex> = OnceLock::new();
    static RE_ALPHA: OnceLock<Regex> = OnceLock::new();
    static RE_SPLIT: OnceLock<Regex> = OnceLock::new();

    let text = raw.trim();
    if text.is_empty() {
        return None;
    }
    let letter_set: HashSet<&str> = letters.iter().map(String::as_str).collect();
    let re_lo = RE_LETTERS_ONLY.get_or_init(|| Regex::new(r"^[A-Za-z\s,，、;；/|]+$").unwrap());
    let re_alpha = RE_ALPHA.get_or_init(|| Regex::new(r"[A-Za-z]").unwrap());
    if re_lo.is_match(text) {
        let mut chosen: Vec<String> = Vec::new();
        for m in re_alpha.find_iter(text) {
            let u = m.as_str().to_ascii_uppercase();
            if letter_set.contains(u.as_str()) && !chosen.contains(&u) {
                chosen.push(u);
            }
        }
        if !chosen.is_empty() {
            chosen.sort();
            return Some(chosen.join(","));
        }
    }

    let re_sp = RE_SPLIT.get_or_init(|| Regex::new(r"[,，;；\n]+").unwrap());
    let mut chosen: Vec<String> = Vec::new();
    for part in re_sp.split(text).map(str::trim).filter(|s| !s.is_empty()) {
        let pn = normalize_stem(part);
        let mut hit: Option<String> = None;
        for l in letters {
            if normalize_stem(descriptions.get(l).map(String::as_str).unwrap_or("")) == pn {
                hit = Some(l.clone());
                break;
            }
        }
        if hit.is_none() {
            for l in letters {
                let dn = normalize_stem(descriptions.get(l).map(String::as_str).unwrap_or(""));
                if !dn.is_empty() && (pn.contains(&dn) || dn.contains(&pn)) {
                    hit = Some(l.clone());
                    break;
                }
            }
        }
        if let Some(h) = hit {
            if !chosen.contains(&h) {
                chosen.push(h);
            }
        }
    }
    if chosen.is_empty() {
        None
    } else {
        chosen.sort();
        Some(chosen.join(","))
    }
}

pub struct VideoQuizSolver<'a> {
    session: &'a SessionManager,
    mooc1_base: String,
    course: &'a CourseInfo,
    job: Value,
    tiku: Option<&'a TikuLocal>,
    raw_bank_dir: String,
    project_root: PathBuf,
    auto_harvest_bank: bool,
    sleep_scale: f64,
    cancel: &'a CancelToken,
    pub bank: AnswerBank,
    pub quizzes: Vec<Value>,
    pub answers: HashMap<String, String>,
    pub rechecked: HashSet<String>,
}

impl<'a> VideoQuizSolver<'a> {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        session: &'a SessionManager,
        mooc1_base: &str,
        course: &'a CourseInfo,
        job: Value,
        tiku: Option<&'a TikuLocal>,
        bank_dir: &str,
        project_root: &Path,
        auto_harvest_bank: bool,
        sleep_scale: f64,
        cancel: &'a CancelToken,
    ) -> Self {
        let resolved_dir = resolve_bank_dir(bank_dir, project_root, true);
        let bank_path = env::var("CX_ANSWER_BANK")
            .ok()
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .map(PathBuf::from)
            .unwrap_or_else(|| resolved_dir.join("answers.json"));
        let bank = AnswerBank::load(&bank_path);
        Self {
            session,
            mooc1_base: mooc1_base.trim_end_matches('/').to_string(),
            course,
            job,
            tiku,
            raw_bank_dir: bank_dir.to_string(),
            project_root: project_root.to_path_buf(),
            auto_harvest_bank,
            sleep_scale,
            cancel,
            bank,
            quizzes: Vec::new(),
            answers: HashMap::new(),
            rechecked: HashSet::new(),
        }
    }

    fn fetch(&self) -> Vec<Value> {
        static RE_MID: OnceLock<Regex> = OnceLock::new();
        let mut mid = self
            .job
            .get("mid")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        if mid.is_empty() {
            let oi = self
                .job
                .get("otherinfo")
                .and_then(Value::as_str)
                .unwrap_or("");
            let re = RE_MID.get_or_init(|| Regex::new(r"mid_([0-9a-zA-Z]+)").unwrap());
            if let Some(c) = re.captures(oi) {
                mid = c[1].to_string();
            }
        }
        if mid.is_empty() {
            return Vec::new();
        }
        let url = format!("{}/mooc-ans/richvideo/initdatawithviewerV2", self.mooc1_base);
        let mut params = vec![
            ("mid", mid),
            ("classid", self.course.clazz_id.clone()),
            ("courseid", self.course.course_id.clone()),
        ];
        if !self.course.cpi.is_empty() {
            params.push(("cpi", self.course.cpi.clone()));
        }
        let Ok(client) = self.session.get_client_for_url(&url) else {
            return Vec::new();
        };
        let Ok(resp) = client
            .get(&url)
            .query(&params)
            .header(REFERER, VIDEO_REFERER)
            .timeout(Duration::from_secs(10))
            .send()
        else {
            return Vec::new();
        };
        if resp.status().as_u16() != 200 {
            logger().warning(&format!(
                "获取视频弹题数据失败: HTTP {}",
                resp.status().as_u16()
            ));
            return Vec::new();
        }
        let Ok(data) = resp.json::<Value>() else {
            return Vec::new();
        };
        let events: Vec<Value> = match data {
            Value::Array(arr) => arr,
            Value::Object(ref obj) => obj
                .get("adatas")
                .or_else(|| obj.get("data"))
                .and_then(Value::as_array)
                .cloned()
                .unwrap_or_default(),
            _ => Vec::new(),
        };
        let mut quizzes = Vec::new();
        for ev in events {
            let Some(ev_obj) = ev.as_object() else {
                continue;
            };
            let style = ev_obj
                .get("style")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_ascii_uppercase();
            if let Some(datas) = ev_obj.get("datas").and_then(Value::as_array) {
                for d in datas {
                    if let Some(dobj) = d.as_object() {
                        if matches!(style.as_str(), "QUIZ" | "INTERACTIVEQUIZ")
                            || (dobj.get("options").is_some() && dobj.get("questionType").is_some())
                        {
                            quizzes.push(d.clone());
                        }
                    }
                }
            }
        }
        quizzes
    }

    fn validate(&self, quiz: &Value, answer_content: &str) -> Option<Value> {
        let url = format!("{}/mooc-ans/question/quiz-validation", self.mooc1_base);
        let eventid = match quiz.get("resourceId") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Number(n)) => n.to_string(),
            _ => String::new(),
        };
        let memberinfo = quiz
            .get("memberinfo")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let objectid = self
            .job
            .get("objectid")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let client = self.session.get_client_for_url(&url).ok()?;
        let resp = client
            .get(&url)
            .query(&[
                ("classid", self.course.clazz_id.as_str()),
                ("cpi", self.course.cpi.as_str()),
                ("objectid", objectid.as_str()),
                ("eventid", eventid.as_str()),
                ("memberinfo", memberinfo.as_str()),
                ("answerContent", answer_content),
            ])
            .header(
                REFERER,
                "https://mooc1.chaoxing.com/mooc-ans/knowledge/cards",
            )
            .timeout(Duration::from_secs(10))
            .send()
            .ok()?;
        if resp.status().as_u16() != 200 {
            return None;
        }
        resp.json::<Value>().ok()
    }

    fn is_right(verdict: Option<&Value>) -> bool {
        verdict
            .and_then(|v| v.get("isRight"))
            .and_then(Value::as_bool)
            .unwrap_or(false)
    }

    fn resource_id_str(quiz: &Value) -> String {
        match quiz.get("resourceId") {
            Some(Value::String(s)) => s.clone(),
            Some(Value::Number(n)) => n.to_string(),
            _ => String::new(),
        }
    }

    fn solve(&mut self, quiz: &Value) -> bool {
        let rid = Self::resource_id_str(quiz);
        let stem = quiz
            .get("description")
            .or_else(|| quiz.get("title"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .trim()
            .to_string();
        let qtype = quiz
            .get("questionType")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_string();
        let (letters, descriptions) = extract_letters(quiz);
        if letters.is_empty() {
            return false;
        }

        let mut tried: Vec<String> = Vec::new();
        let mut chosen: Option<String> = None;

        // 1) Local answers.json bank
        let bank_raw = self.bank.lookup(&stem).map(ToOwned::to_owned);
        if let Some(ref raw) = bank_raw {
            if let Some(ans) = solve_text_to_letters(raw, &letters, &descriptions) {
                tried.push(ans.clone());
                let verdict = self.validate(quiz, &ans);
                if Self::is_right(verdict.as_ref()) {
                    chosen = Some(ans.clone());
                    logger().info(&format!(
                        "视频弹题[本地题库]作答正确: {} -> {}",
                        stem.chars().take(50).collect::<String>(),
                        ans
                    ));
                }
            }
        }

        // 2) TikuLocal fallback
        if chosen.is_none() {
            if let Some(tiku) = self.tiku {
                if !tiku.disabled {
                    let q = QuestionQuery {
                        id: "",
                        title: &stem,
                        qtype: map_qtype(&qtype),
                        exam_mode: false,
                    };
                    if let Some(res) = tiku.query(&q) {
                        if let Some(ans) = solve_text_to_letters(&res, &letters, &descriptions) {
                            if !tried.contains(&ans) {
                                tried.push(ans.clone());
                                let verdict = self.validate(quiz, &ans);
                                if Self::is_right(verdict.as_ref()) {
                                    chosen = Some(ans.clone());
                                    logger().info(&format!(
                                        "视频弹题[外部题库]作答正确: {} -> {}",
                                        stem.chars().take(50).collect::<String>(),
                                        ans
                                    ));
                                }
                            }
                        }
                    }
                }
            }
        }

        // 3) Enumeration
        let mut enumerated = false;
        if chosen.is_none() {
            for cand in candidate_answers(&letters, &qtype) {
                if tried.contains(&cand) {
                    continue;
                }
                tried.push(cand.clone());
                let verdict = self.validate(quiz, &cand);
                if Self::is_right(verdict.as_ref()) {
                    chosen = Some(cand.clone());
                    enumerated = true;
                    logger().info(&format!(
                        "视频弹题[枚举]作答正确: {} -> {}",
                        stem.chars().take(50).collect::<String>(),
                        cand
                    ));
                    break;
                }
                if self
                    .cancel
                    .wait_or_cancel(Duration::from_secs_f64(0.2 * self.sleep_scale.max(0.0)))
                    .is_err()
                {
                    return false;
                }
            }
        }

        if let Some(ans) = chosen {
            self.answers.insert(rid, ans.clone());
            if enumerated || bank_raw.is_none() {
                self.persist_video_answer(&stem, &ans, &descriptions, &qtype);
            }
            true
        } else {
            false
        }
    }

    fn persist_video_answer(
        &mut self,
        stem: &str,
        chosen: &str,
        descriptions: &HashMap<String, String>,
        qtype: &str,
    ) {
        if stem.is_empty() || chosen.is_empty() {
            return;
        }
        self.bank
            .entries
            .insert(normalize_stem(stem), chosen.to_string());
        if !self.auto_harvest_bank {
            return;
        }
        let write_dir = resolve_bank_dir(&self.raw_bank_dir, &self.project_root, false);
        let store = BankStore::new(write_dir, None);
        let _ = store.upsert_video_answer(stem, chosen);
        let ans_texts: Vec<String> = chosen
            .split(',')
            .map(|c| c.trim().to_ascii_uppercase())
            .filter_map(|l| descriptions.get(&l).map(|s| s.trim().to_string()))
            .filter(|s| !s.is_empty())
            .collect();
        if !ans_texts.is_empty() {
            let _ = store.upsert_exam_entries(
                &[ExamLookAnswer {
                    stem: stem.to_string(),
                    qtype: qtype.to_string(),
                    answer_texts: ans_texts,
                }],
                false,
                false,
            );
        }
    }

    pub fn prepare(&mut self, solve_immediately: bool) {
        self.quizzes = self.fetch();
        if self.quizzes.is_empty() {
            return;
        }
        logger().info(&format!(
            "检测到视频弹题 {} 道 ({})",
            self.quizzes.len(),
            self.job.get("name").and_then(Value::as_str).unwrap_or("")
        ));
        let cloned = self.quizzes.clone();
        if solve_immediately {
            for q in &cloned {
                self.solve(q);
            }
            return;
        }
        for q in &cloned {
            let start = q
                .get("startTime")
                .and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
                .unwrap_or(0.0);
            if start <= 0.0 {
                self.solve(q);
            }
        }
    }

    pub fn check_due(&mut self, play_time: f64) {
        if self.quizzes.is_empty() {
            return;
        }
        let cloned = self.quizzes.clone();
        for q in &cloned {
            let rid = Self::resource_id_str(q);
            if self.rechecked.contains(&rid) {
                continue;
            }
            let start = q
                .get("startTime")
                .and_then(|v| v.as_f64().or_else(|| v.as_str().and_then(|s| s.parse().ok())))
                .unwrap_or(0.0);
            if play_time + 2.0 < start {
                continue;
            }
            if !self.answers.contains_key(&rid) {
                let jitter = rand::thread_rng().gen_range(2.0..=4.5) * self.sleep_scale.max(0.0);
                if self
                    .cancel
                    .wait_or_cancel(Duration::from_secs_f64(jitter))
                    .is_err()
                {
                    return;
                }
                self.solve(q);
            }
            self.rechecked.insert(rid);
        }
    }
}
