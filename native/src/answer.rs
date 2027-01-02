use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use regex::Regex;
use serde_json::Value;

use crate::bank_store::{normalize_question_key, resolve_bank_dir};
use crate::config::TikuConfig;

pub const FUZZY_MIN: f64 = 0.94;
pub const FUZZY_MARGIN: f64 = 0.015;

/// Exact port of Python `difflib.SequenceMatcher(None, a, b).ratio()`.
pub fn sequence_matcher_ratio(a_str: &str, b_str: &str) -> f64 {
    let a: Vec<char> = a_str.chars().collect();
    let b: Vec<char> = b_str.chars().collect();
    let total = a.len() + b.len();
    if total == 0 {
        return 1.0;
    }

    let mut b2j: HashMap<char, Vec<usize>> = HashMap::new();
    for (i, &ch) in b.iter().enumerate() {
        b2j.entry(ch).or_default().push(i);
    }

    // Python SequenceMatcher autojunk heuristic for len(b) >= 200
    let mut bpopular: HashSet<char> = HashSet::new();
    let n = b.len();
    if n >= 200 {
        let ntest = n / 100 + 1;
        for (&ch, idxs) in &b2j {
            if idxs.len() > ntest {
                bpopular.insert(ch);
            }
        }
        for ch in &bpopular {
            b2j.remove(ch);
        }
    }

    let find_longest_match = |alo: usize, ahi: usize, blo: usize, bhi: usize| -> (usize, usize, usize) {
        let mut besti = alo;
        let mut bestj = blo;
        let mut bestsize = 0usize;
        let mut j2len: HashMap<usize, usize> = HashMap::new();

        for i in alo..ahi {
            let mut newj2len: HashMap<usize, usize> = HashMap::new();
            if let Some(js) = b2j.get(&a[i]) {
                for &j in js {
                    if j < blo {
                        continue;
                    }
                    if j >= bhi {
                        break;
                    }
                    let k = if j > 0 {
                        j2len.get(&(j - 1)).copied().unwrap_or(0) + 1
                    } else {
                        1
                    };
                    newj2len.insert(j, k);
                    if k > bestsize {
                        besti = i + 1 - k;
                        bestj = j + 1 - k;
                        bestsize = k;
                    }
                }
            }
            j2len = newj2len;
        }

        while besti > alo
            && bestj > blo
            && !bpopular.contains(&b[bestj - 1])
            && a[besti - 1] == b[bestj - 1]
        {
            besti -= 1;
            bestj -= 1;
            bestsize += 1;
        }
        while besti + bestsize < ahi
            && bestj + bestsize < bhi
            && !bpopular.contains(&b[bestj + bestsize])
            && a[besti + bestsize] == b[bestj + bestsize]
        {
            bestsize += 1;
        }
        (besti, bestj, bestsize)
    };

    let mut queue = vec![(0usize, a.len(), 0usize, b.len())];
    let mut matches = 0usize;
    while let Some((alo, ahi, blo, bhi)) = queue.pop() {
        let (i, j, k) = find_longest_match(alo, ahi, blo, bhi);
        if k > 0 {
            matches += k;
            if alo < i && blo < j {
                queue.push((alo, i, blo, j));
            }
            if i + k < ahi && j + k < bhi {
                queue.push((i + k, ahi, j + k, bhi));
            }
        }
    }

    (2.0 * (matches as f64)) / (total as f64)
}

/// Mirrors `api/answer.py::strip_question_number`.
pub fn strip_question_number(title: &str) -> String {
    static RE_BR: OnceLock<Regex> = OnceLock::new();
    static RE_NUM: OnceLock<Regex> = OnceLock::new();
    static RE_SCORE: OnceLock<Regex> = OnceLock::new();

    // 1. ^\s*\d+\s*(?:[.、．)）]\s*)?(?=【)
    let re_br = RE_BR.get_or_init(|| Regex::new(r"^\s*\d+\s*(?:[.、．)）]\s*)?").unwrap());
    let s1 = if let Some(m) = re_br.find(title) {
        let rest = &title[m.end()..];
        if rest.starts_with('【') {
            rest
        } else {
            title
        }
    } else {
        title
    };

    // 2. ^\s*\d+\s*(?:[.．](?!\d)\s*|[.．]\s+|[、)）]\s*)
    let re_num = RE_NUM.get_or_init(|| Regex::new(r"^\s*\d+\s*").unwrap());
    let s2 = if let Some(m) = re_num.find(s1) {
        let rest = &s1[m.end()..];
        let mut chars = rest.chars();
        match chars.next() {
            Some(ch @ ('.' | '．')) => {
                let after_dot = &rest[ch.len_utf8()..];
                let next_is_digit = after_dot
                    .chars()
                    .next()
                    .map(char::is_numeric)
                    .unwrap_or(false);
                if !next_is_digit {
                    after_dot.trim_start()
                } else {
                    s1
                }
            }
            Some(ch @ ('、' | ')' | '）')) => rest[ch.len_utf8()..].trim_start(),
            _ => s1,
        }
    } else {
        s1
    };

    // 3. （\d+(?:\.\d+)?分）$
    let re_score = RE_SCORE.get_or_init(|| Regex::new(r"（\d+(?:\.\d+)?分）$").unwrap());
    re_score.replace(s2, "").into_owned()
}

pub fn normalize_title(text: &str) -> String {
    normalize_question_key(text)
}

/// Mirrors `api/answer.py::cut`.
pub fn cut(answer: Option<&str>) -> Option<Vec<String>> {
    const CUT_CHARS: &[char] = &[
        '\n', ',', '，', '|', '\r', '\t', '#', '*', '-', '_', '+', '@', '~', '/', '\\', '.', '&',
        ' ', '、',
    ];
    let raw = answer?;
    for &ch in CUT_CHARS {
        if !raw.contains(ch) {
            continue;
        }
        let res: Vec<String> = raw
            .split(ch)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(ToOwned::to_owned)
            .collect();
        if !res.is_empty() {
            return Some(res);
        }
    }
    let stripped = raw.trim();
    if stripped.is_empty() {
        None
    } else {
        Some(vec![stripped.to_string()])
    }
}

pub fn check_single(answer: Option<&str>) -> bool {
    let Some(raw) = answer else {
        return false;
    };
    let text = raw.trim();
    if text.is_empty() {
        return false;
    }
    for sep in ['\n', '|', '#', '\t', '\r', '、'] {
        let count = text
            .split(sep)
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .count();
        if count > 1 {
            return false;
        }
    }
    true
}

pub fn check_multiple(answer: Option<&str>) -> bool {
    cut(answer).map(|v| !v.is_empty()).unwrap_or(false)
}

pub fn check_judgement(answer: &str, true_list: &[String], false_list: &[String]) -> i32 {
    let val = answer.trim().to_lowercase();
    if matches!(
        val.as_str(),
        "true" | "t" | "1" | "对" | "正确" | "√" | "是" | "yes" | "y"
    ) || true_list
        .iter()
        .any(|x| x.trim().to_lowercase() == val)
    {
        return 1;
    }
    if matches!(
        val.as_str(),
        "false" | "f" | "0" | "错" | "错误" | "×" | "否" | "no" | "n" | "不对" | "不正确"
    ) || false_list
        .iter()
        .any(|x| x.trim().to_lowercase() == val)
    {
        return 0;
    }
    -1
}

pub fn check_completion(answer: Option<&str>) -> bool {
    answer.map(|s| !s.is_empty()).unwrap_or(false)
}

#[derive(Debug, Clone)]
pub struct ExamBankEntry {
    pub qtype: String,
    pub answer_texts: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct QuestionQuery<'a> {
    pub id: &'a str,
    pub title: &'a str,
    pub qtype: &'a str,
    pub exam_mode: bool,
}

#[derive(Debug, Clone)]
pub struct TikuLocal {
    pub disabled: bool,
    pub submit: bool,
    pub submit_low_cover: bool,
    pub cover_rate: f64,
    pub true_list: Vec<String>,
    pub false_list: Vec<String>,
    pub bank_dir: PathBuf,
    pub bank_path: PathBuf,
    pub by_id: HashMap<String, String>,
    pub by_title: HashMap<String, String>,
    pub exam_entries: HashMap<String, ExamBankEntry>,
    pub video_entries: HashMap<String, String>,
}

impl TikuLocal {
    pub fn from_config(cfg: &TikuConfig, project_root: &Path) -> Self {
        let providers: Vec<&str> = cfg
            .provider
            .split(',')
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .collect();
        let mut inst = Self {
            disabled: !providers.contains(&"Local"),
            submit: cfg.submit,
            submit_low_cover: cfg.submit_low_cover,
            cover_rate: cfg.cover_rate,
            true_list: cfg.true_list.clone(),
            false_list: cfg.false_list.clone(),
            bank_dir: PathBuf::new(),
            bank_path: PathBuf::new(),
            by_id: HashMap::new(),
            by_title: HashMap::new(),
            exam_entries: HashMap::new(),
            video_entries: HashMap::new(),
        };
        if !inst.disabled {
            inst.load(cfg, project_root);
        }
        inst
    }

    fn load(&mut self, cfg: &TikuConfig, project_root: &Path) {
        let raw_path = cfg.local_bank.trim();
        let path = if !raw_path.is_empty() && Path::new(raw_path).is_absolute() {
            let p = PathBuf::from(raw_path);
            self.bank_dir = p.parent().unwrap_or(project_root).to_path_buf();
            p
        } else {
            let resolved_dir = resolve_bank_dir(&cfg.bank_dir, project_root, true);
            self.bank_dir = resolved_dir.clone();
            let cand = resolved_dir.join("quiz_answers.json");
            if cand.is_file() {
                cand
            } else if !raw_path.is_empty() {
                project_root.join(raw_path)
            } else {
                cand
            }
        };
        self.bank_path = path.clone();

        if path.is_file() {
            if let Ok(raw) = fs::read_to_string(&path) {
                let clean = raw.strip_prefix('\u{feff}').unwrap_or(&raw);
                if let Ok(Value::Object(data)) = serde_json::from_str::<Value>(clean) {
                    if let Some(Value::Object(bi)) = data.get("by_id") {
                        for (qid, ans) in bi {
                            let k = qid.trim();
                            let v = value_to_trimmed_str(ans);
                            if !k.is_empty() && !v.is_empty() {
                                self.by_id.insert(k.to_string(), v);
                            }
                        }
                    }
                    if let Some(Value::Object(bt)) = data.get("by_title") {
                        for (title, ans) in bt {
                            let k = normalize_title(title);
                            let v = value_to_trimmed_str(ans);
                            if !k.is_empty() && !v.is_empty() {
                                self.by_title.insert(k, v);
                            }
                        }
                    }
                }
            }
        }

        let dir = path
            .parent()
            .map(Path::to_path_buf)
            .unwrap_or_else(|| self.bank_dir.clone());
        self.load_exam_bank(&dir.join("exam_answers.json"));
        self.load_video_bank(&dir.join("answers.json"));

        if self.by_id.is_empty()
            && self.by_title.is_empty()
            && self.exam_entries.is_empty()
            && self.video_entries.is_empty()
        {
            self.disabled = true;
        }
    }

    fn load_exam_bank(&mut self, exam_path: &Path) {
        if !exam_path.is_file() {
            return;
        }
        let Ok(raw) = fs::read_to_string(exam_path) else {
            return;
        };
        let clean = raw.strip_prefix('\u{feff}').unwrap_or(&raw);
        let Ok(Value::Object(data)) = serde_json::from_str::<Value>(clean) else {
            return;
        };
        let Some(Value::Object(bt)) = data.get("by_title") else {
            return;
        };
        for (title, val) in bt {
            let key = normalize_title(title);
            if key.is_empty() {
                continue;
            }
            let (qtype, texts) = match val {
                Value::Object(obj) => {
                    let qt = obj
                        .get("type")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .trim()
                        .to_string();
                    let ts = match obj.get("answer_texts") {
                        Some(Value::Array(arr)) => arr
                            .iter()
                            .map(value_to_trimmed_str)
                            .filter(|s| !s.is_empty())
                            .collect::<Vec<_>>(),
                        Some(Value::String(s)) if !s.trim().is_empty() => {
                            vec![s.trim().to_string()]
                        }
                        _ => Vec::new(),
                    };
                    (qt, ts)
                }
                other => {
                    let s = value_to_trimmed_str(other);
                    if s.is_empty() {
                        (String::new(), Vec::new())
                    } else {
                        (String::new(), vec![s])
                    }
                }
            };
            if !texts.is_empty() {
                self.exam_entries.insert(
                    key,
                    ExamBankEntry {
                        qtype,
                        answer_texts: texts,
                    },
                );
            }
        }
    }

    fn load_video_bank(&mut self, video_path: &Path) {
        if !video_path.is_file() {
            return;
        }
        let Ok(raw) = fs::read_to_string(video_path) else {
            return;
        };
        let clean = raw.strip_prefix('\u{feff}').unwrap_or(&raw);
        let Ok(Value::Object(data)) = serde_json::from_str::<Value>(clean) else {
            return;
        };
        let qmap = data
            .get("questions")
            .and_then(Value::as_object)
            .unwrap_or(&data);
        for (title, ans) in qmap {
            let v = match ans {
                Value::Object(m) => m
                    .get("answer")
                    .map(value_to_trimmed_str)
                    .unwrap_or_default(),
                other => value_to_trimmed_str(other),
            };
            let k = normalize_title(title);
            if !k.is_empty() && !v.is_empty() {
                self.video_entries.entry(k).or_insert(v);
            }
        }
    }

    fn fuzzy_best<'a, V>(mapping: &'a HashMap<String, V>, key: &str) -> Option<(&'a str, f64)> {
        if key.chars().count() < 4 || mapping.is_empty() {
            return None;
        }
        let mut best_key: Option<&'a str> = None;
        let mut best_score = 0.0f64;
        let mut second_score = 0.0f64;
        for candidate in mapping.keys() {
            let score = sequence_matcher_ratio(key, candidate);
            if score > best_score {
                second_score = best_score;
                best_score = score;
                best_key = Some(candidate.as_str());
            } else if score > second_score {
                second_score = score;
            }
        }
        if let Some(bk) = best_key {
            if best_score >= FUZZY_MIN && (best_score - second_score) >= FUZZY_MARGIN {
                return Some((bk, best_score));
            }
        }
        None
    }

    fn lookup_quiz(&self, q: &QuestionQuery<'_>) -> Option<String> {
        let qid = q.id.trim();
        if !qid.is_empty() {
            if let Some(ans) = self.by_id.get(qid) {
                return Some(ans.clone());
            }
        }
        let key = normalize_title(q.title);
        if !key.is_empty() {
            if let Some(ans) = self.by_title.get(&key) {
                return Some(ans.clone());
            }
            if let Some((fk, _)) = Self::fuzzy_best(&self.by_title, &key) {
                return self.by_title.get(fk).cloned();
            }
        }
        None
    }

    fn lookup_exam(&self, q: &QuestionQuery<'_>) -> Option<String> {
        if self.exam_entries.is_empty() {
            return None;
        }
        let key = normalize_title(q.title);
        let entry = if !key.is_empty() {
            self.exam_entries.get(&key).or_else(|| {
                Self::fuzzy_best(&self.exam_entries, &key)
                    .and_then(|(fk, _)| self.exam_entries.get(fk))
            })
        } else {
            None
        }?;
        if entry.answer_texts.is_empty() {
            return None;
        }
        if entry.qtype.contains("判断")
            || q.qtype == "judgement"
            || (entry.answer_texts.len() == 1
                && (entry.answer_texts[0] == "对" || entry.answer_texts[0] == "错"))
        {
            return Some(entry.answer_texts[0].clone());
        }
        if entry.qtype.contains("多选") || q.qtype == "multiple" {
            return Some(entry.answer_texts.join("|"));
        }
        Some(entry.answer_texts[0].clone())
    }

    pub fn format_answer(ans: Option<&str>, qtype: &str) -> Option<String> {
        static RE_MULTI: OnceLock<Regex> = OnceLock::new();
        static RE_SINGLE: OnceLock<Regex> = OnceLock::new();
        let text = ans?.trim();
        if text.is_empty() {
            return None;
        }
        if qtype == "multiple" {
            let re = RE_MULTI.get_or_init(|| Regex::new(r"^[A-Za-z,，、;；\s]+$").unwrap());
            if re.is_match(text) {
                let mut letters: Vec<char> = Vec::new();
                for ch in text.chars() {
                    if ch.is_ascii_alphabetic() {
                        let u = ch.to_ascii_uppercase();
                        if !letters.contains(&u) {
                            letters.push(u);
                        }
                    }
                }
                if !letters.is_empty() {
                    letters.sort();
                    return Some(
                        letters
                            .into_iter()
                            .map(|c| c.to_string())
                            .collect::<Vec<_>>()
                            .join(","),
                    );
                }
            }
            return Some(text.to_string());
        }
        if qtype == "single" {
            let re = RE_SINGLE.get_or_init(|| Regex::new(r"^([A-Za-z])\s*[.、:：]?$").unwrap());
            if let Some(c) = re.captures(text) {
                return Some(c[1].to_ascii_uppercase());
            }
            return Some(text.to_string());
        }
        if qtype == "judgement" {
            return match text.to_lowercase().as_str() {
                "a" | "对" | "正确" | "true" | "t" | "√" | "是" | "yes" | "y" | "1" => {
                    Some("对".to_string())
                }
                "b" | "错" | "错误" | "false" | "f" | "×" | "否" | "no" | "n" | "0" | "不对"
                | "不正确" => Some("错".to_string()),
                _ => Some(text.to_string()),
            };
        }
        Some(text.to_string())
    }

    pub fn is_option_letters_only(ans: &str) -> bool {
        static RE: OnceLock<Regex> = OnceLock::new();
        let re = RE.get_or_init(|| Regex::new(r"^[A-Za-z,，、;；\s]+$").unwrap());
        !ans.trim().is_empty() && re.is_match(ans.trim())
    }

    /// Mirrors `api/answer.py::TikuLocal.query`.
    pub fn query(&self, q: &QuestionQuery<'_>) -> Option<String> {
        if self.disabled {
            return None;
        }
        if q.exam_mode {
            if let Some(ans) = Self::format_answer(self.lookup_exam(q).as_deref(), q.qtype) {
                return Some(ans);
            }
            if let Some(ans) = Self::format_answer(self.lookup_quiz(q).as_deref(), q.qtype) {
                if (q.qtype == "single" || q.qtype == "multiple")
                    && Self::is_option_letters_only(&ans)
                {
                    return None;
                }
                return Some(ans);
            }
            return None;
        }

        if let Some(ans) = Self::format_answer(self.lookup_quiz(q).as_deref(), q.qtype) {
            return Some(ans);
        }
        if let Some(ans) = Self::format_answer(self.lookup_exam(q).as_deref(), q.qtype) {
            return Some(ans);
        }
        let vkey = normalize_title(q.title);
        if !vkey.is_empty() {
            if let Some(vans) = self.video_entries.get(&vkey) {
                return Self::format_answer(Some(vans.as_str()), q.qtype);
            }
        }
        None
    }

    pub fn get_submit_params(&self) -> &'static str {
        if self.submit {
            ""
        } else {
            "1"
        }
    }
}

fn value_to_trimmed_str(v: &Value) -> String {
    match v {
        Value::Null => String::new(),
        Value::String(s) => s.trim().to_string(),
        other => other.to_string().trim().to_string(),
    }
}
