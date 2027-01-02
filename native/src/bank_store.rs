use std::collections::{BTreeMap, HashMap, HashSet};
use std::env;
use std::fs::{self, File};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::OnceLock;
use std::time::Duration;

use chrono::Local;
use regex::Regex;
use scraper::{ElementRef, Html, Node, Selector};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

use crate::device_profile::{atomic_write_json, FileInterprocessLock};
use crate::error::{CxError, CxResult};
use crate::font_decoder::FontDecoder;

pub const DEFAULT_BANK_DIR: &str = r"E:\Project\chaoxing-bank-local";

fn map_radical(ch: char) -> char {
    match ch {
        '⻛' => '风',
        '⻔' => '门',
        '⻋' => '车',
        '⻢' => '马',
        '⻘' => '青',
        '⻆' => '角',
        '⻣' => '骨',
        '⻉' => '贝',
        '⻝' => '食',
        '⻓' => '长',
        '⻅' => '见',
        '⻚' => '页',
        '⻜' => '飞',
        '⻥' => '鱼',
        '⻦' => '鸟',
        other => other,
    }
}

fn is_punct_or_ws(ch: char) -> bool {
    ch.is_whitespace()
        || matches!(
            ch,
            '\u{3000}'
                | '，'
                | '。'
                | '、'
                | '！'
                | '？'
                | '；'
                | '：'
                | ','
                | '.'
                | '!'
                | '?'
                | ';'
                | ':'
                | '('
                | ')'
                | '（'
                | '）'
                | '['
                | ']'
                | '【'
                | '】'
                | '"'
                | '“'
                | '”'
                | '‘'
                | '’'
                | '\''
                | '-'
                | '_'
                | '/'
                | '\\'
                | '|'
                | '<'
                | '>'
                | '《'
                | '》'
        )
}

/// Strip `^\s*\d+\s*(?:[.、．)）]\s*)?(?=[【(（])` without needing lookahead.
fn strip_num_before_bracket(s: &str) -> &str {
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE.get_or_init(|| Regex::new(r"^\s*\d+\s*(?:[.、．)）]\s*)?").unwrap());
    if let Some(m) = re.find(s) {
        let rest = &s[m.end()..];
        if let Some(next_ch) = rest.chars().next() {
            if matches!(next_ch, '【' | '(' | '（') {
                return rest;
            }
        }
    }
    s
}

/// Strip `^\s*\d+\s*[.、．)）]\s*(?!\d)` matching Python's exact backtracking behavior.
fn strip_num_punct_not_digit(s: &str) -> &str {
    static RE_CORE: OnceLock<Regex> = OnceLock::new();
    let re = RE_CORE.get_or_init(|| Regex::new(r"^\s*\d+\s*[.、．)）]").unwrap());
    let Some(m) = re.find(s) else {
        return s;
    };
    let after_punct = &s[m.end()..];
    let ws_bytes: usize = after_punct
        .char_indices()
        .take_while(|(_, c)| c.is_whitespace())
        .map(|(_, c)| c.len_utf8())
        .sum();
    let after_ws = &after_punct[ws_bytes..];
    match after_ws.chars().next() {
        Some(c) if c.is_numeric() => {
            if ws_bytes > 0 {
                // Python `\s*` backtracks 1 whitespace char so `(?!\d)` sees whitespace.
                let ws_slice = &after_punct[..ws_bytes];
                let last_len = ws_slice.chars().next_back().map(char::len_utf8).unwrap_or(0);
                &s[m.end() + ws_bytes - last_len..]
            } else {
                s
            }
        }
        _ => after_ws,
    }
}

/// Mirrors `api/bank_store.py::normalize_question_key` 100% faithfully.
pub fn normalize_question_key(text: &str) -> String {
    let translated: String = text.chars().map(map_radical).collect();
    let s0 = translated.trim();
    if s0.is_empty() {
        return String::new();
    }
    let s1 = strip_num_before_bracket(s0);
    let s2 = strip_num_punct_not_digit(s1);

    static RE_BRACKET_TAG: OnceLock<Regex> = OnceLock::new();
    static RE_PAREN_TYPE: OnceLock<Regex> = OnceLock::new();
    static RE_TRAIL_SCORE: OnceLock<Regex> = OnceLock::new();

    let re_bt = RE_BRACKET_TAG.get_or_init(|| Regex::new(r"^【[^】]{1,12}】\s*").unwrap());
    let re_pt = RE_PAREN_TYPE.get_or_init(|| {
        Regex::new(r"^[（(]\s*(?:单选题|多选题|判断题|填空题|简答题|论述题|选择题)[^)）]{0,24}[)）]\s*")
            .unwrap()
    });
    let re_ts =
        RE_TRAIL_SCORE.get_or_init(|| Regex::new(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]\s*$").unwrap());

    let s3 = re_bt.replace(s2, "");
    let s4 = re_pt.replace(&s3, "");
    let s5 = re_ts.replace(&s4, "");

    s5.chars()
        .filter(|&c| !is_punct_or_ws(c))
        .collect::<String>()
        .to_lowercase()
}

pub fn normalize_judge_text(raw: &str) -> Option<&'static str> {
    match raw.trim().to_lowercase().as_str() {
        "对" | "正确" | "true" | "t" | "√" | "是" | "yes" | "y" | "1" | "a" => Some("对"),
        "错" | "错误" | "false" | "f" | "×" | "否" | "no" | "n" | "0" | "不对" | "不正确" | "b" => {
            Some("错")
        }
        _ => None,
    }
}

pub fn resolve_bank_dir(
    explicit_dir: &str,
    project_root: &Path,
    prefer_existing_only: bool,
) -> PathBuf {
    let mut candidates = Vec::new();
    let exp = explicit_dir.trim();
    if !exp.is_empty() {
        let p = PathBuf::from(exp);
        if p.is_absolute() {
            candidates.push(p);
        } else {
            candidates.push(project_root.join(p));
        }
    }
    if let Ok(env_d) = env::var("CHAOXING_BANK_DIR") {
        let t = env_d.trim();
        if !t.is_empty() {
            candidates.push(PathBuf::from(t));
        }
    }
    candidates.push(PathBuf::from(DEFAULT_BANK_DIR));

    for cand in candidates {
        if cand.is_dir() {
            return cand;
        }
        if !prefer_existing_only && fs::create_dir_all(&cand).is_ok() {
            return cand;
        }
    }
    PathBuf::from(DEFAULT_BANK_DIR)
}

fn read_bank_file(path: &Path, allow_missing: bool) -> CxResult<Map<String, Value>> {
    let raw = match fs::read_to_string(path) {
        Ok(raw) => raw,
        Err(e) if allow_missing && e.kind() == std::io::ErrorKind::NotFound => return Ok(Map::new()),
        Err(e) => return Err(CxError::ConfigError(format!("读取 {} 失败：{e}", path.display()))),
    };
    let clean = raw.strip_prefix('\u{feff}').unwrap_or(&raw);
    let data: Map<String, Value> = serde_json::from_str(clean)
        .map_err(|e| CxError::ConfigError(format!("{} 不是有效的题库对象：{e}", path.display())))?;
    for key in ["by_id", "by_title", "questions", "_meta", "exam_answers", "quiz_answers", "video_answers"] {
        if data.get(key).is_some_and(|v| !v.is_object()) {
            return Err(CxError::ConfigError(format!("{} 的 {key} 必须是对象", path.display())));
        }
    }
    for (parent, key) in [("exam_answers","by_title"), ("quiz_answers","by_id"),
                          ("quiz_answers","by_title"), ("video_answers","questions")] {
        if data.get(parent).and_then(|v| v.get(key)).is_some_and(|v| !v.is_object()) {
            return Err(CxError::ConfigError(format!("{} 的 {parent}.{key} 必须是对象", path.display())));
        }
    }
    if data.get("items").is_some_and(|v| !v.is_array()) {
        return Err(CxError::ConfigError(format!("{} 的 items 必须是数组", path.display())));
    }
    for q in [data.get("questions"), data.get("video_answers").and_then(|v| v.get("questions"))]
        .into_iter().flatten().filter_map(Value::as_object)
    {
        if q.values().any(|v| !v.is_string() && !v.get("answer").is_some_and(Value::is_string)) {
            return Err(CxError::ConfigError(format!("{} 的弹题答案格式无效", path.display())));
        }
    }
    if path.file_name().is_some_and(|f| f == "answers.json") && !data.contains_key("questions")
        && !data.values().all(Value::is_string) && !data.contains_key("video_answers")
    {
        return Err(CxError::ConfigError(format!("{} 缺少 questions 或有效的旧版题目映射", path.display())));
    }
    Ok(data)
}

// A missing collection is empty. A bad file must never become the input to a write.
fn read_json_object(path: &Path) -> Map<String, Value> {
    read_bank_file(path, true).unwrap_or_else(|err| {
        eprintln!("{err}");
        Map::new()
    })
}

fn collapse_ws(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}

fn elem_text_collapsed(el: ElementRef<'_>) -> String {
    let mut parts = Vec::new();
    for txt in el.text() {
        let t = txt.trim();
        if !t.is_empty() {
            parts.push(t);
        }
    }
    collapse_ws(&parts.join(" "))
}

/// Mirrors `api/bank_store.py::extract_exam_detail_url`.
pub fn extract_exam_detail_url(look_html: &str, base_url: &str) -> String {
    if look_html.is_empty() {
        return String::new();
    }
    let base = if base_url.is_empty() {
        "https://mooc1.chaoxing.com"
    } else {
        base_url
    };
    let resolve_href = |href: &str| -> String {
        let h = href.trim();
        if h.starts_with("http://") || h.starts_with("https://") {
            h.to_string()
        } else if h.starts_with("//") {
            format!("https:{h}")
        } else {
            format!("{}/{}", base.trim_end_matches('/'), h.trim_start_matches('/'))
        }
    };

    let doc = Html::parse_document(look_html);
    let sel = Selector::parse("a[href]").unwrap();
    for a in doc.select(&sel) {
        let href = a.value().attr("href").unwrap_or("").trim();
        let txt = elem_text_collapsed(a);
        if href.contains("reVersionPaperMarkContentNew")
            || txt.contains("查看试卷详情")
            || txt.contains("查看详情")
        {
            return resolve_href(href);
        }
    }
    static RE: OnceLock<Regex> = OnceLock::new();
    let re = RE
        .get_or_init(|| Regex::new(r#"href=["']([^"']*reVersionPaperMarkContentNew[^"']*)["']"#).unwrap());
    if let Some(c) = re.captures(look_html) {
        let href = c[1].replace("&amp;", "&");
        return resolve_href(&href);
    }
    String::new()
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ExamLookAnswer {
    pub stem: String,
    #[serde(rename = "type")]
    pub qtype: String,
    pub answer_texts: Vec<String>,
}

/// Mirrors `api/bank_store.py::parse_exam_look_answers`.
pub fn parse_exam_look_answers(html_text: &str) -> Vec<ExamLookAnswer> {
    if html_text.is_empty() || !html_text.contains("questionLi") {
        return Vec::new();
    }
    let doc = Html::parse_document(html_text);
    let sel_q = Selector::parse("div.questionLi").unwrap();
    let sel_h3 = Selector::parse("h3.mark_name").unwrap();
    let sel_li = Selector::parse("ul.mark_letter li").unwrap();
    let sel_ans = Selector::parse("div.mark_answer").unwrap();
    let sel_right = Selector::parse(".rightAnswerContent, .correctAnswerContent").unwrap();
    let sel_score = Selector::parse(".mark_score .totalScore, .mark_score i, .mark_score").unwrap();
    let sel_dui = Selector::parse(".marking_dui").unwrap();
    let sel_stu = Selector::parse(".stuAnswerContent").unwrap();

    static RE_META: OnceLock<Regex> = OnceLock::new();
    static RE_LEAD_NUM: OnceLock<Regex> = OnceLock::new();
    static RE_OPT: OnceLock<Regex> = OnceLock::new();
    static RE_RIGHT_LABEL: OnceLock<Regex> = OnceLock::new();
    static RE_RIGHT_STOP: OnceLock<Regex> = OnceLock::new();
    static RE_SCORE: OnceLock<Regex> = OnceLock::new();
    static RE_MY: OnceLock<Regex> = OnceLock::new();
    static RE_LETTERS_ONLY: OnceLock<Regex> = OnceLock::new();

    let re_meta = RE_META.get_or_init(|| {
        Regex::new(r"[（(]\s*(单选题|多选题|判断题|填空题|简答题|论述题|选择题)\s*[,，]?\s*(?:([\d.]+)\s*分)?\s*[)）]")
            .unwrap()
    });
    let re_lead_num = RE_LEAD_NUM.get_or_init(|| Regex::new(r"^\s*\d+\s*[.、．]\s*").unwrap());
    let re_opt = RE_OPT.get_or_init(|| Regex::new(r"^([A-Ha-h])\s*[.、．:：)）]\s*(.*)$").unwrap());
    let re_right_label = RE_RIGHT_LABEL.get_or_init(|| Regex::new(r"正确答案\s*[:：]\s*").unwrap());
    let re_right_stop =
        RE_RIGHT_STOP.get_or_init(|| Regex::new(r"\s+(?:我的答案|得分|[\d.]+\s*分)").unwrap());
    let re_score = RE_SCORE.get_or_init(|| Regex::new(r"([\d.]+)\s*分").unwrap());
    let re_my = RE_MY.get_or_init(|| Regex::new(r"我的答案\s*[:：]\s*([^\s]+)").unwrap());
    let re_letters = RE_LETTERS_ONLY.get_or_init(|| Regex::new(r"^[A-Ha-h,\s，、;；]+$").unwrap());

    let mut extracted = Vec::new();
    for q_div in doc.select(&sel_q) {
        let Some(h3) = q_div.select(&sel_h3).next() else {
            continue;
        };
        let raw_h3 = elem_text_collapsed(h3);
        if raw_h3.is_empty() {
            continue;
        }

        let mut qtype = String::new();
        let mut full_score: Option<f64> = None;
        let stem = if let Some(caps) = re_meta.captures(&raw_h3) {
            qtype = caps[1].trim().to_string();
            if let Some(m2) = caps.get(2) {
                full_score = m2.as_str().parse::<f64>().ok();
            }
            let whole = caps.get(0).unwrap();
            raw_h3[whole.end()..].trim().to_string()
        } else {
            re_lead_num.replace(&raw_h3, "").trim().to_string()
        };
        if stem.is_empty() {
            continue;
        }

        let mut opt_map: HashMap<String, String> = HashMap::new();
        for li in q_div.select(&sel_li) {
            let txt = elem_text_collapsed(li);
            if let Some(caps) = re_opt.captures(&txt) {
                opt_map.insert(caps[1].to_ascii_uppercase(), caps[2].trim().to_string());
            }
        }

        let Some(ans_box) = q_div.select(&sel_ans).next() else {
            continue;
        };
        let ans_text = elem_text_collapsed(ans_box);

        let mut raw_correct = String::new();
        if let Some(el) = ans_box.select(&sel_right).next() {
            raw_correct = elem_text_collapsed(el);
        }
        if raw_correct.is_empty() {
            if let Some(m) = re_right_label.find(&ans_text) {
                let tail = &ans_text[m.end()..];
                let end = re_right_stop
                    .find(tail)
                    .map(|x| x.start())
                    .unwrap_or(tail.len());
                raw_correct = tail[..end].trim().to_string();
            }
        }

        if raw_correct.is_empty() {
            let score_txt = ans_box
                .select(&sel_score)
                .next()
                .map(elem_text_collapsed)
                .unwrap_or_else(|| ans_text.clone());
            let got_score: Option<f64> = re_score
                .captures(&score_txt)
                .and_then(|c| c[1].parse::<f64>().ok());
            let has_dui = ans_box.select(&sel_dui).next().is_some();
            let is_full = match (full_score, got_score) {
                (Some(fs), Some(gs)) if gs > 0.0 && gs + 1e-6 >= fs => true,
                _ => has_dui && got_score.map(|gs| gs > 0.0).unwrap_or(true),
            };
            if !is_full {
                continue;
            }
            if let Some(stu) = ans_box.select(&sel_stu).next() {
                raw_correct = elem_text_collapsed(stu);
            } else if let Some(caps) = re_my.captures(&ans_text) {
                raw_correct = caps[1].trim().to_string();
            }
        }
        if raw_correct.is_empty() {
            continue;
        }

        let mut answer_texts: Vec<String> = Vec::new();
        if qtype.contains("判断") {
            if let Some(j) = normalize_judge_text(&raw_correct) {
                answer_texts.push(j.to_string());
            }
        } else if re_letters.is_match(&raw_correct) {
            let mut letters: Vec<String> = Vec::new();
            for ch in raw_correct.chars() {
                if matches!(ch, 'A'..='H' | 'a'..='h') {
                    let u = ch.to_ascii_uppercase().to_string();
                    if !letters.contains(&u) {
                        letters.push(u);
                    }
                }
            }
            if opt_map.is_empty() {
                continue;
            }
            for lab in &letters {
                if let Some(val) = opt_map.get(lab) {
                    if !val.is_empty() {
                        answer_texts.push(val.clone());
                    }
                }
            }
            if answer_texts.len() != letters.len() {
                continue;
            }
        } else if let Some(j) = normalize_judge_text(&raw_correct) {
            let judge_only_opts = opt_map.is_empty()
                || opt_map
                    .values()
                    .all(|v| matches!(v.as_str(), "对" | "错" | "正确" | "错误"));
            if judge_only_opts {
                answer_texts.push(j.to_string());
                if qtype.is_empty() {
                    qtype = "判断题".to_string();
                }
            } else {
                answer_texts.push(raw_correct);
            }
        } else {
            answer_texts.push(raw_correct);
        }

        if !answer_texts.is_empty() {
            let final_type = if !qtype.is_empty() {
                qtype
            } else if answer_texts.len() > 1 {
                "多选题".to_string()
            } else {
                "单选题".to_string()
            };
            extracted.push(ExamLookAnswer {
                stem,
                qtype: final_type,
                answer_texts,
            });
        }
    }
    extracted
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WorkYipiyueItem {
    pub id: String,
    pub title: String,
    pub type_label: String,
    pub correct_answer: String,
    pub answer_texts: Vec<String>,
    pub parse_ok: bool,
}

fn elem_has_secret_ancestor(el: ElementRef<'_>) -> bool {
    el.ancestors().any(|anc| {
        anc.value()
            .as_element()
            .map(|e| e.classes().any(|c| c == "font-cxsecret"))
            .unwrap_or(false)
    })
}

fn collect_scoped(
    el: ElementRef<'_>,
    parent_secret: bool,
    dec: &FontDecoder,
    parts: &mut Vec<String>,
) {
    let secret = parent_secret || el.value().classes().any(|c| c == "font-cxsecret");
    for child in el.children() {
        match child.value() {
            Node::Text(t) => {
                let raw = t.text.as_ref();
                if raw.trim().is_empty() {
                    continue;
                }
                if secret {
                    parts.push(dec.decode(raw).unwrap_or_else(|_| raw.to_string()));
                } else {
                    parts.push(raw.to_string());
                }
            }
            Node::Element(_) => {
                if let Some(child_el) = ElementRef::wrap(child) {
                    collect_scoped(child_el, secret, dec, parts);
                }
            }
            _ => {}
        }
    }
}

fn decode_element_scoped(el: ElementRef<'_>, decoder: Option<&FontDecoder>) -> String {
    let Some(dec) = decoder else {
        return elem_text_collapsed(el);
    };
    let mut parts = Vec::new();
    let initial_secret = elem_has_secret_ancestor(el);
    collect_scoped(el, initial_secret, dec, &mut parts);
    collapse_ws(&parts.join(" "))
}

/// Mirrors `api/bank_store.py::parse_work_yipiyue_answers` with DOM-scoped `font-cxsecret` decoding.
pub fn parse_work_yipiyue_answers(html_text: &str) -> Vec<WorkYipiyueItem> {
    if html_text.is_empty() || (!html_text.contains("TiMu") && !html_text.contains("singleQuesId")) {
        return Vec::new();
    }
    let decoder = if html_text.contains("cxSecretStyle") {
        let fd = FontDecoder::from_html(html_text);
        if fd.is_ready() {
            Some(fd)
        } else {
            None
        }
    } else {
        None
    };

    struct YipiyueMatchers {
        sel_blk1: Selector,
        sel_blk2: Selector,
        sel_qt1: Selector,
        sel_qt2: Selector,
        sel_qt3: Selector,
        sel_type: Selector,
        sel_opt_li: Selector,
        sel_i: Selector,
        sel_a: Selector,
        sel_ans1: Selector,
        sel_ans2: Selector,
        sel_cand: Selector,
        sel_label: Selector,
        sel_con: Selector,
        sel_dui: Selector,
        sel_wrong: Selector,
        sel_sc: Selector,
        sel_my_con: Selector,
        re_id: Regex,
        re_br: Regex,
        re_qtype: Regex,
        re_lead: Regex,
        re_lead_tag: Regex,
        re_lab: Regex,
        re_opt_strip: Regex,
        re_opt_full: Regex,
        re_rc_label: Regex,
        re_rc_stop: Regex,
        re_my_label: Regex,
        re_my_stop: Regex,
        re_num: Regex,
        re_letters: Regex,
    }
    static MATCHERS: OnceLock<YipiyueMatchers> = OnceLock::new();
    let m = MATCHERS.get_or_init(|| YipiyueMatchers {
        sel_blk1: Selector::parse("div.TiMu.singleQuesId").unwrap(),
        sel_blk2: Selector::parse("div.TiMu").unwrap(),
        sel_qt1: Selector::parse(".qtContent").unwrap(),
        sel_qt2: Selector::parse(".Zy_TItle div").unwrap(),
        sel_qt3: Selector::parse(".Zy_TItle").unwrap(),
        sel_type: Selector::parse(".newZy_TItle").unwrap(),
        sel_opt_li: Selector::parse("ul.qtDetail > li, ul.Zy_ulTop > li").unwrap(),
        sel_i: Selector::parse("i").unwrap(),
        sel_a: Selector::parse("a").unwrap(),
        sel_ans1: Selector::parse("div.newAnswerBx").unwrap(),
        sel_ans2: Selector::parse("div.Py_answer").unwrap(),
        sel_cand: Selector::parse(".rightAnswer, .correctAnswer, .Py_answer, .myAnswerBx").unwrap(),
        sel_label: Selector::parse(".answerFont, span").unwrap(),
        sel_con: Selector::parse(".answerCon").unwrap(),
        sel_dui: Selector::parse(".marking_dui, .fr.dui, i.dui").unwrap(),
        sel_wrong: Selector::parse(
            r#".marking_cuo, .marking_bandui, .fr.cuo, i.cuo, [class*="bandui"], [class*="bdui"]"#,
        )
        .unwrap(),
        sel_sc: Selector::parse(".scoreNum, .newAnswerScore").unwrap(),
        sel_my_con: Selector::parse(".myAnswer .answerCon").unwrap(),
        re_id: Regex::new(r"(\d{5,})").unwrap(),
        re_br: Regex::new(r"[【】\[\]\s]+").unwrap(),
        re_qtype: Regex::new(r"【([^】]{1,12})】").unwrap(),
        re_lead: Regex::new(r"^\s*\d+\s*[.、．]?\s*").unwrap(),
        re_lead_tag: Regex::new(r"^【[^】]{1,12}】\s*").unwrap(),
        re_lab: Regex::new(r"^\s*([A-Ha-h])").unwrap(),
        re_opt_strip: Regex::new(r"^\s*[A-Ha-h]\s*[.、．:：)）]\s*").unwrap(),
        re_opt_full: Regex::new(r"^([A-Ha-h])\s*[.、．:：)）]\s*(.*)$").unwrap(),
        re_rc_label: Regex::new(r"正确答案\s*[:：]\s*").unwrap(),
        re_rc_stop: Regex::new(r"\s+(?:我的答案|答案解析|得分|[\d.]+\s*分)").unwrap(),
        re_my_label: Regex::new(r"我的答案\s*[:：]\s*").unwrap(),
        re_my_stop: Regex::new(r"\s+(?:得分|[\d.]+\s*分|答案解析)").unwrap(),
        re_num: Regex::new(r"([\d.]+)").unwrap(),
        re_letters: Regex::new(r"^[A-Ha-h,\s，、;；]+$").unwrap(),
    });

    let doc = Html::parse_document(html_text);
    let mut blocks: Vec<ElementRef<'_>> = doc.select(&m.sel_blk1).collect();
    if blocks.is_empty() {
        blocks = doc.select(&m.sel_blk2).collect();
    }

    let sel_qt1 = &m.sel_qt1;
    let sel_qt2 = &m.sel_qt2;
    let sel_qt3 = &m.sel_qt3;
    let sel_type = &m.sel_type;
    let sel_opt_li = &m.sel_opt_li;
    let sel_i = &m.sel_i;
    let sel_a = &m.sel_a;
    let sel_ans1 = &m.sel_ans1;
    let sel_ans2 = &m.sel_ans2;
    let sel_cand = &m.sel_cand;
    let sel_label = &m.sel_label;
    let sel_con = &m.sel_con;
    let sel_dui = &m.sel_dui;
    let sel_wrong = &m.sel_wrong;
    let sel_sc = &m.sel_sc;
    let sel_my_con = &m.sel_my_con;
    let re_id = &m.re_id;
    let re_br = &m.re_br;
    let re_qtype = &m.re_qtype;
    let re_lead = &m.re_lead;
    let re_lead_tag = &m.re_lead_tag;
    let re_lab = &m.re_lab;
    let re_opt_strip = &m.re_opt_strip;
    let re_opt_full = &m.re_opt_full;
    let re_rc_label = &m.re_rc_label;
    let re_rc_stop = &m.re_rc_stop;
    let re_my_label = &m.re_my_label;
    let re_my_stop = &m.re_my_stop;
    let re_num = &m.re_num;
    let re_letters = &m.re_letters;

    let mut items = Vec::new();
    for blk in blocks {
        let mut qid = blk.value().attr("data").unwrap_or("").trim().to_string();
        if qid.is_empty() {
            if let Some(bid) = blk.value().attr("id") {
                if let Some(c) = re_id.captures(bid) {
                    qid = c[1].to_string();
                }
            }
        }
        let Some(qt_el) = blk
            .select(&sel_qt1)
            .next()
            .or_else(|| blk.select(&sel_qt2).next())
            .or_else(|| blk.select(&sel_qt3).next())
        else {
            continue;
        };

        let mut qtype = blk
            .select(&sel_type)
            .next()
            .map(|e| re_br.replace_all(&decode_element_scoped(e, decoder.as_ref()), "").into_owned())
            .unwrap_or_default();
        let raw_stem = decode_element_scoped(qt_el, decoder.as_ref());
        if qtype.is_empty() {
            if let Some(c) = re_qtype.captures(&raw_stem) {
                qtype = c[1].trim().to_string();
            }
        }
        let stem0 = re_lead.replace(&raw_stem, "");
        let stem = re_lead_tag.replace(&stem0, "").trim().to_string();
        if stem.is_empty() {
            continue;
        }

        let mut opt_map: HashMap<String, String> = HashMap::new();
        for li in blk.select(&sel_opt_li) {
            if let Some(i_el) = li.select(&sel_i).next() {
                let itxt = decode_element_scoped(i_el, decoder.as_ref());
                if let Some(c) = re_lab.captures(&itxt) {
                    let lab = c[1].to_ascii_uppercase();
                    let opt_txt = if let Some(a_el) = li.select(&sel_a).next() {
                        decode_element_scoped(a_el, decoder.as_ref())
                    } else {
                        re_opt_strip
                            .replace(&decode_element_scoped(li, decoder.as_ref()), "")
                            .trim()
                            .to_string()
                    };
                    if !opt_txt.is_empty() {
                        opt_map.insert(lab, opt_txt);
                    }
                    continue;
                }
            }
            let full_li = decode_element_scoped(li, decoder.as_ref());
            if let Some(c) = re_opt_full.captures(&full_li) {
                let val = c[2].trim();
                if !val.is_empty() {
                    opt_map.insert(c[1].to_ascii_uppercase(), val.to_string());
                }
            }
        }

        let Some(ans_bx) = blk
            .select(&sel_ans1)
            .next()
            .or_else(|| blk.select(&sel_ans2).next())
        else {
            continue;
        };

        let mut raw_correct = String::new();
        let mut multi_blank_parts: Vec<String> = Vec::new();
        for cand in ans_bx.select(&sel_cand) {
            let label_txt = cand
                .select(&sel_label)
                .next()
                .map(|e| decode_element_scoped(e, decoder.as_ref()))
                .unwrap_or_default();
            if label_txt.contains("正确答案") {
                let vals: Vec<String> = cand
                    .select(&sel_con)
                    .map(|c| decode_element_scoped(c, decoder.as_ref()))
                    .filter(|s| !s.is_empty())
                    .collect();
                if vals.len() > 1 {
                    raw_correct = vals.join("#");
                    multi_blank_parts = vals;
                } else if vals.len() == 1 {
                    raw_correct = vals[0].clone();
                }
                if !raw_correct.is_empty() {
                    break;
                }
            }
        }
        if raw_correct.is_empty() {
            let bx_text = decode_element_scoped(ans_bx, decoder.as_ref());
            if let Some(m) = re_rc_label.find(&bx_text) {
                let tail = &bx_text[m.end()..];
                let end = re_rc_stop.find(tail).map(|x| x.start()).unwrap_or(tail.len());
                raw_correct = tail[..end].trim().to_string();
            }
        }

        if raw_correct.is_empty() {
            let has_dui = ans_bx.select(&sel_dui).next().is_some();
            let has_wrong = ans_bx.select(&sel_wrong).next().is_some();
            if !(has_dui && !has_wrong) {
                continue;
            }
            if let Some(sc_el) = ans_bx.select(&sel_sc).next() {
                let sc_txt = decode_element_scoped(sc_el, decoder.as_ref());
                if let Some(c) = re_num.captures(&sc_txt) {
                    if c[1].parse::<f64>().map(|v| v <= 0.0).unwrap_or(false) {
                        continue;
                    }
                }
            }
            let vals: Vec<String> = ans_bx
                .select(&sel_my_con)
                .map(|c| decode_element_scoped(c, decoder.as_ref()))
                .filter(|s| !s.is_empty())
                .collect();
            if vals.len() > 1 {
                raw_correct = vals.join("#");
                multi_blank_parts = vals;
            } else if vals.len() == 1 {
                raw_correct = vals[0].clone();
            } else {
                let bx_text = decode_element_scoped(ans_bx, decoder.as_ref());
                if let Some(m) = re_my_label.find(&bx_text) {
                    let tail = &bx_text[m.end()..];
                    let end = re_my_stop.find(tail).map(|x| x.start()).unwrap_or(tail.len());
                    raw_correct = tail[..end].trim().to_string();
                }
            }
        }

        let raw_correct = raw_correct.trim().to_string();
        if raw_correct.is_empty() {
            continue;
        }

        let mut answer_texts: Vec<String> = Vec::new();
        let mut quiz_ans = raw_correct.clone();
        if qtype.contains("判断") {
            let Some(j) = normalize_judge_text(&raw_correct) else {
                continue;
            };
            quiz_ans = j.to_string();
            answer_texts.push(j.to_string());
        } else if multi_blank_parts.is_empty() && re_letters.is_match(&raw_correct) {
            let mut letters: Vec<String> = Vec::new();
            for ch in raw_correct.chars() {
                if matches!(ch, 'A'..='H' | 'a'..='h') {
                    let u = ch.to_ascii_uppercase().to_string();
                    if !letters.contains(&u) {
                        letters.push(u);
                    }
                }
            }
            if letters.is_empty() {
                continue;
            }
            quiz_ans = letters.join(",");
            if !opt_map.is_empty() {
                let mapped: Vec<String> = letters
                    .iter()
                    .filter_map(|lab| opt_map.get(lab).filter(|v| !v.is_empty()).cloned())
                    .collect();
                if mapped.len() == letters.len() {
                    answer_texts = mapped;
                }
            }
        } else if !multi_blank_parts.is_empty() {
            answer_texts = multi_blank_parts;
        } else {
            answer_texts.push(raw_correct);
        }

        items.push(WorkYipiyueItem {
            id: qid,
            title: stem,
            type_label: if !qtype.is_empty() {
                qtype
            } else if answer_texts.len() > 1 {
                "多选题".to_string()
            } else {
                "单选题".to_string()
            },
            correct_answer: quiz_ans,
            answer_texts,
            parse_ok: true,
        });
    }
    items
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BankStats {
    pub bank_dir: String,
    pub exam_count: usize,
    pub quiz_by_id: usize,
    pub quiz_by_title: usize,
    pub video_count: usize,
    pub missing_count: usize,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct BankSearchHit {
    pub source: String,
    pub key: String,
    pub answer: String,
}

// Lock all outputs in a deterministic order before changing any collection.
// Standalone operations still hold only the lock for the file being written.
#[derive(Default)]
struct BatchLocks(BTreeMap<PathBuf, FileInterprocessLock>);

impl BatchLocks {
    fn reserve(mut paths: Vec<PathBuf>) -> CxResult<Self> {
        paths.sort();
        paths.dedup();
        let mut held = Self::default();
        for path in paths {
            let lock = FileInterprocessLock::acquire(&path, Duration::from_secs(15)).require()?;
            held.0.insert(path, lock);
        }
        Ok(held)
    }

    fn acquire(&self, path: &Path) -> CxResult<Option<FileInterprocessLock>> {
        if self.0.contains_key(path) {
            return Ok(None);
        }
        FileInterprocessLock::acquire(path, Duration::from_secs(15)).require().map(Some)
    }
}

#[derive(Default)]
pub struct MergeReport {
    pub counts: BTreeMap<String, usize>,
    pub inserted: usize,
    pub updated: usize,
    pub skipped: usize,
}

impl BankStats {
    fn indexed_count(&self) -> usize {
        self.exam_count + self.quiz_by_id + self.quiz_by_title + self.video_count
    }
}

pub struct BankStore {
    pub bank_dir: PathBuf,
    pub mirror_dir: Option<PathBuf>,
}

impl BankStore {
    pub fn new(bank_dir: PathBuf, mirror_dir: Option<PathBuf>) -> Self {
        let mirror = mirror_dir.filter(|m| {
            m.to_string_lossy().to_ascii_lowercase() != bank_dir.to_string_lossy().to_ascii_lowercase()
        });
        Self {
            bank_dir,
            mirror_dir: mirror,
        }
    }

    pub fn exam_path(&self) -> PathBuf {
        self.bank_dir.join("exam_answers.json")
    }
    pub fn quiz_path(&self) -> PathBuf {
        self.bank_dir.join("quiz_answers.json")
    }
    pub fn video_path(&self) -> PathBuf {
        self.bank_dir.join("answers.json")
    }
    pub fn missing_path(&self) -> PathBuf {
        self.bank_dir.join("exam_missing.json")
    }
    pub fn csv_path(&self) -> PathBuf {
        self.bank_dir.join("chaoxing_bank.csv")
    }
    pub fn merged_path(&self) -> PathBuf {
        self.bank_dir.join("chaoxing_bank_merged.json")
    }

    pub fn stats(&self) -> BankStats {
        self.collect_stats(|p| Ok(read_json_object(p))).expect("infallible stats reader")
    }

    pub fn checked_stats(&self) -> CxResult<BankStats> {
        self.collect_stats(|p| read_bank_file(p, true))
    }

    fn collect_stats(&self, read: impl Fn(&Path) -> CxResult<Map<String, Value>>) -> CxResult<BankStats> {
        let exam_data = read(&self.exam_path())?;
        let quiz_data = read(&self.quiz_path())?;
        let video_data = read(&self.video_path())?;
        let mut missing_data = read(&self.missing_path())?;
        if missing_data.is_empty() {
            if let Some(ref md) = self.mirror_dir {
                missing_data = read(&md.join("exam_missing.json"))?;
            }
        }
        let exam_count = exam_data
            .get("by_title")
            .and_then(Value::as_object)
            .map(Map::len)
            .unwrap_or(0);
        let quiz_by_id = quiz_data
            .get("by_id")
            .and_then(Value::as_object)
            .map(Map::len)
            .unwrap_or(0);
        let quiz_by_title = quiz_data
            .get("by_title")
            .and_then(Value::as_object)
            .map(Map::len)
            .unwrap_or(0);
        let video_count = video_data
            .get("questions")
            .and_then(Value::as_object)
            .map(Map::len)
            .unwrap_or_else(|| video_data.len());
        let missing_count = missing_data
            .get("items")
            .and_then(Value::as_array)
            .map(Vec::len)
            .unwrap_or(0);

        Ok(BankStats {
            bank_dir: self.bank_dir.to_string_lossy().into_owned(),
            exam_count,
            quiz_by_id,
            quiz_by_title,
            video_count,
            missing_count,
        })
    }

    /// Keyword search across all 3 offline banks (matches `main.py::run_bank_offline_command("search")`).
    pub fn search_all(&self, keyword: &str) -> Vec<BankSearchHit> {
        let kw = keyword.trim().to_lowercase();
        let kw_norm = normalize_question_key(keyword);
        if kw.is_empty() && kw_norm.is_empty() {
            return Vec::new();
        }
        let mut hits = Vec::new();

        let matches_kw = |text: &str| -> bool {
            let low = text.to_lowercase();
            (!kw.is_empty() && low.contains(&kw))
                || (!kw_norm.is_empty() && normalize_question_key(text).contains(&kw_norm))
        };

        let exam_data = read_json_object(&self.exam_path());
        if let Some(bt) = exam_data.get("by_title").and_then(Value::as_object) {
            for (k, v) in bt {
                let ans = v
                    .get("answer_texts")
                    .and_then(Value::as_array)
                    .map(|arr| {
                        arr.iter()
                            .filter_map(Value::as_str)
                            .collect::<Vec<_>>()
                            .join(" | ")
                    })
                    .unwrap_or_else(|| v.to_string());
                if matches_kw(k) || matches_kw(&ans) {
                    hits.push(BankSearchHit {
                        source: "考试".to_string(),
                        key: k.clone(),
                        answer: ans,
                    });
                }
            }
        }

        let quiz_data = read_json_object(&self.quiz_path());
        if let Some(bt) = quiz_data.get("by_title").and_then(Value::as_object) {
            for (k, v) in bt {
                let ans = v
                    .as_str()
                    .map(ToOwned::to_owned)
                    .unwrap_or_else(|| v.to_string());
                if matches_kw(k) || matches_kw(&ans) {
                    hits.push(BankSearchHit {
                        source: "章节".to_string(),
                        key: k.clone(),
                        answer: ans,
                    });
                }
            }
        }

        let video_data = read_json_object(&self.video_path());
        let vq = video_data
            .get("questions")
            .and_then(Value::as_object)
            .unwrap_or(&video_data);
        for (k, v) in vq {
            let ans = v
                .as_str()
                .map(ToOwned::to_owned)
                .or_else(|| v.get("answer").and_then(Value::as_str).map(ToOwned::to_owned))
                .unwrap_or_else(|| v.to_string());
            if matches_kw(k) || matches_kw(&ans) {
                hits.push(BankSearchHit {
                    source: "弹题".to_string(),
                    key: k.clone(),
                    answer: ans,
                });
            }
        }
        hits
    }

    pub fn search(&self, keyword: &str, limit: usize) -> Vec<BankSearchHit> {
        let mut hits = self.search_all(keyword);
        hits.truncate(limit);
        hits
    }

    pub fn upsert_exam_entries(
        &self,
        entries: &[ExamLookAnswer],
        overwrite: bool,
        refresh_exports: bool,
    ) -> CxResult<usize> {
        self.write_exam_entries(entries, overwrite, refresh_exports, &BatchLocks::default())
    }

    fn write_exam_entries(
        &self, entries: &[ExamLookAnswer], overwrite: bool, refresh_exports: bool, locks: &BatchLocks,
    ) -> CxResult<usize> {
        if entries.is_empty() {
            return Ok(0);
        }
        let mut added = 0usize;
        let mut resolved_keys: HashSet<String> = HashSet::new();
        let now = Local::now().format("%Y-%m-%dT%H:%M:%S").to_string();

        let exam_path = self.exam_path();
        {
            let _lock = locks.acquire(&exam_path)?;
            let mut data = read_bank_file(&exam_path, true)?;
            let mut meta = data
                .get("_meta")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let mut by_title = data
                .get("by_title")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let mut norm_to_existing: HashMap<String, String> = by_title
                .keys()
                .map(|k| (normalize_question_key(k), k.clone()))
                .collect();

            for item in entries {
                let key = normalize_question_key(&item.stem);
                if key.is_empty() {
                    continue;
                }
                let texts: Vec<String> = item
                    .answer_texts
                    .iter()
                    .map(|t| t.trim().to_string())
                    .filter(|t| !t.is_empty())
                    .collect();
                if texts.is_empty() {
                    continue;
                }
                let qtype = if !item.qtype.trim().is_empty() {
                    item.qtype.trim().to_string()
                } else if texts.len() == 1 && (texts[0] == "对" || texts[0] == "错") {
                    "判断题".to_string()
                } else if texts.len() > 1 {
                    "多选题".to_string()
                } else {
                    "单选题".to_string()
                };

                if let Some(existing) = norm_to_existing.get(&key) {
                    if !overwrite {
                        resolved_keys.insert(key);
                        continue;
                    }
                    let new_val = json!({"type": qtype, "answer_texts": texts});
                    if by_title.get(existing) != Some(&new_val) {
                        by_title.insert(existing.clone(), new_val);
                        added += 1;
                    }
                } else {
                    let new_val = json!({"type": qtype, "answer_texts": texts});
                    by_title.insert(key.clone(), new_val);
                    norm_to_existing.insert(key.clone(), key.clone());
                    added += 1;
                }
                resolved_keys.insert(key);
            }

            if added > 0 {
                meta.insert("updated".to_string(), json!(now));
                meta.insert("count".to_string(), json!(by_title.len()));
                data.insert("_meta".to_string(), Value::Object(meta));
                data.insert("by_title".to_string(), Value::Object(by_title));
                atomic_write_json(&exam_path, &Value::Object(data))?;
            }
        }

        if !resolved_keys.is_empty() {
            self.prune_missing(&resolved_keys, locks)?;
        }
        if added > 0 && refresh_exports {
            self.export_index_files()?;
        }
        Ok(added)
    }

    fn prune_missing(&self, resolved_keys: &HashSet<String>, locks: &BatchLocks) -> CxResult<()> {
        let mut paths = vec![self.missing_path()];
        if let Some(ref md) = self.mirror_dir {
            paths.push(md.join("exam_missing.json"));
        }
        let now = Local::now().format("%Y-%m-%dT%H:%M:%S").to_string();
        for p in paths {
            if !p.is_file() {
                continue;
            }
            let _lock = locks.acquire(&p)?;
            let mut data = read_bank_file(&p, true)?;
            let Some(items) = data.get("items").and_then(Value::as_array) else {
                continue;
            };
            let kept: Vec<Value> = items
                .iter()
                .filter(|it| {
                    let stem = it.get("stem").and_then(Value::as_str).unwrap_or("");
                    !resolved_keys.contains(&normalize_question_key(stem))
                })
                .cloned()
                .collect();
            if kept.len() != items.len() {
                data.insert("items".to_string(), Value::Array(kept));
                data.insert("updated".to_string(), json!(now));
                atomic_write_json(&p, &Value::Object(data))?;
            }
        }
        Ok(())
    }

    pub fn harvest_exam_look_html(&self, html_text: &str) -> CxResult<usize> {
        let parsed = parse_exam_look_answers(html_text);
        if parsed.is_empty() {
            return Ok(0);
        }
        self.upsert_exam_entries(&parsed, false, true)
    }

    pub fn harvest_work_detail(
        &self,
        items: &[WorkYipiyueItem],
        overwrite: bool,
        refresh_exports: bool,
    ) -> CxResult<usize> {
        if items.is_empty() {
            return Ok(0);
        }
        let mut added = 0usize;
        let mut exam_promote: Vec<ExamLookAnswer> = Vec::new();
        let now = Local::now().format("%Y-%m-%dT%H:%M:%S").to_string();
        let quiz_path = self.quiz_path();

        {
            let _lock = FileInterprocessLock::acquire(&quiz_path, Duration::from_secs(15)).require()?;
            let mut data = read_bank_file(&quiz_path, true)?;
            let mut meta = data
                .get("_meta")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let mut by_id = data
                .get("by_id")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();
            let mut by_title = data
                .get("by_title")
                .and_then(Value::as_object)
                .cloned()
                .unwrap_or_default();

            for q in items {
                if !q.parse_ok {
                    continue;
                }
                let mut correct = q.correct_answer.trim().to_string();
                if correct.is_empty() {
                    continue;
                }
                if q.type_label.contains("判断") {
                    if let Some(j) = normalize_judge_text(&correct) {
                        correct = j.to_string();
                    }
                }
                let qid = q.id.trim();
                let norm_title = normalize_question_key(&q.title);
                let mut changed = false;
                if !qid.is_empty() && (overwrite || !by_id.contains_key(qid)) {
                    if by_id.get(qid).and_then(Value::as_str) != Some(correct.as_str()) {
                        by_id.insert(qid.to_string(), json!(correct));
                        changed = true;
                    }
                }
                if !norm_title.is_empty() && (overwrite || !by_title.contains_key(&norm_title)) {
                    if by_title.get(&norm_title).and_then(Value::as_str) != Some(correct.as_str()) {
                        by_title.insert(norm_title.clone(), json!(correct));
                        changed = true;
                    }
                }
                if changed {
                    added += 1;
                }
                if !norm_title.is_empty() {
                    if q.type_label.contains("判断") && (correct == "对" || correct == "错") {
                        exam_promote.push(ExamLookAnswer {
                            stem: q.title.clone(),
                            qtype: "判断题".to_string(),
                            answer_texts: vec![correct],
                        });
                    } else if !q.answer_texts.is_empty() {
                        exam_promote.push(ExamLookAnswer {
                            stem: q.title.clone(),
                            qtype: if q.type_label.is_empty() {
                                "单选题".to_string()
                            } else {
                                q.type_label.clone()
                            },
                            answer_texts: q.answer_texts.clone(),
                        });
                    }
                }
            }

            if added > 0 {
                meta.insert("updated".to_string(), json!(now));
                meta.insert("by_id_count".to_string(), json!(by_id.len()));
                meta.insert("by_title_count".to_string(), json!(by_title.len()));
                data.insert("_meta".to_string(), Value::Object(meta));
                data.insert("by_id".to_string(), Value::Object(by_id));
                data.insert("by_title".to_string(), Value::Object(by_title));
                atomic_write_json(&quiz_path, &Value::Object(data))?;
            }
        }

        if !exam_promote.is_empty() {
            let _ = self.upsert_exam_entries(&exam_promote, false, false);
        }
        if added > 0 && refresh_exports {
            self.export_index_files()?;
        }
        Ok(added)
    }

    pub fn harvest_work_yipiyue_html(&self, html_text: &str) -> CxResult<(usize, usize)> {
        let parsed = parse_work_yipiyue_answers(html_text);
        if parsed.is_empty() {
            return Ok((0, 0));
        }
        let added = self.harvest_work_detail(&parsed, false, true)?;
        Ok((parsed.len(), added))
    }

    pub fn upsert_video_answer(&self, stem: &str, answer: &str) -> CxResult<bool> {
        let mut entries = Map::new();
        entries.insert(stem.to_string(), json!(answer));
        Ok(self.write_video_answers(&entries, true, &BatchLocks::default())? > 0)
    }

    fn write_video_answers(
        &self, entries: &Map<String, Value>, overwrite: bool, locks: &BatchLocks,
    ) -> CxResult<usize> {
        if entries.is_empty() {
            return Ok(0);
        }
        let target = self.video_path();
        let _lock = locks.acquire(&target)?;
        let mut data = read_bank_file(&target, true)?;
        let mut questions = video_questions(&data);
        let mut index: HashMap<String, String> = questions.keys()
            .map(|k| (normalize_question_key(k), k.clone())).collect();
        let mut changed = 0;
        for (stem, answer) in entries {
            let stem = stem.trim();
            let key = normalize_question_key(stem);
            let answer = video_text(answer);
            if key.is_empty() || answer.is_empty() {
                continue;
            }
            if let Some(original) = index.get(&key) {
                if !overwrite || questions.get(original).is_some_and(|old| video_text(old) == answer) {
                    continue;
                }
                questions.insert(original.clone(), json!(answer));
            } else {
                index.insert(key, stem.to_string());
                questions.insert(stem.to_string(), json!(answer));
            }
            changed += 1;
        }
        if changed > 0 {
            data.insert("questions".to_string(), Value::Object(questions));
            data.insert("updated".to_string(), json!(Local::now().format("%Y-%m-%dT%H:%M:%S").to_string()));
            atomic_write_json(&target, &Value::Object(data))?;
        }
        Ok(changed)
    }

    pub fn merge_external_bank(
        &self,
        source_path: &Path,
        overwrite: bool,
    ) -> CxResult<BTreeMap<String, usize>> {
        Ok(self.merge_with_report(source_path, overwrite)?.counts)
    }

    pub fn merge_with_report(&self, source_path: &Path, overwrite: bool) -> CxResult<MergeReport> {
        let mut counts = BTreeMap::new();
        counts.insert("exam".to_string(), 0usize);
        counts.insert("quiz".to_string(), 0usize);
        counts.insert("video".to_string(), 0usize);
        if !source_path.try_exists()? {
            return Err(CxError::ConfigError(format!("找不到外部题库：{}", source_path.display())));
        }

        let mut files = Vec::new();
        if source_path.is_dir() {
            for fn_name in [
                "exam_answers.json",
                "quiz_answers.json",
                "answers.json",
                "chaoxing_bank_merged.json",
            ] {
                let fp = source_path.join(fn_name);
                if fp.try_exists()? {
                    files.push(fp);
                }
            }
        } else {
            files.push(source_path.to_path_buf());
        }

        if files.is_empty() {
            return Err(CxError::ConfigError(format!("目录内未找到可导入的题库：{}", source_path.display())));
        }
        let inputs = files.iter().map(|p| read_bank_file(p, false)).collect::<CxResult<Vec<_>>>()?;
        let mut paths = vec![self.exam_path(), self.quiz_path(), self.video_path(),
                             self.missing_path(), self.merged_path(), self.csv_path()];
        if let Some(mirror) = &self.mirror_dir {
            paths.push(mirror.join("exam_missing.json"));
        }
        let locks = BatchLocks::reserve(paths)?;
        let before = self.checked_stats()?.indexed_count();
        if let Some(mirror) = &self.mirror_dir {
            read_bank_file(&mirror.join("exam_missing.json"), true)?;
        }
        let mut received = 0;
        for data in inputs {
            if data.is_empty() {
                continue;
            }
            if data.get("exam_answers").and_then(Value::as_object).is_some()
                || data.get("quiz_answers").and_then(Value::as_object).is_some()
                || data.get("video_answers").and_then(Value::as_object).is_some()
            {
                if let Some(bt) = data
                    .get("exam_answers")
                    .and_then(|v| v.get("by_title"))
                    .and_then(Value::as_object)
                {
                    received += bt.len();
                    let entries = exam_entries_from_by_title(bt);
                    *counts.get_mut("exam").unwrap() +=
                        self.write_exam_entries(&entries, overwrite, false, &locks)?;
                }
                if let Some(qa) = data.get("quiz_answers").and_then(Value::as_object) {
                    received += quiz_keys(qa);
                    *counts.get_mut("quiz").unwrap() += self.merge_quiz_dict(qa, overwrite, &locks)?;
                }
                if let Some(vq) = data
                    .get("video_answers")
                    .and_then(|v| v.get("questions"))
                    .and_then(Value::as_object)
                {
                    received += vq.len();
                    *counts.get_mut("video").unwrap() += self.write_video_answers(vq, overwrite, &locks)?;
                }
                continue;
            }

            if let Some(bt) = data.get("by_title").and_then(Value::as_object) {
                if !data.contains_key("by_id")
                    && bt
                        .values()
                        .take(5)
                        .any(|v| v.get("answer_texts").is_some())
                {
                    received += bt.len();
                    let entries = exam_entries_from_by_title(bt);
                    *counts.get_mut("exam").unwrap() +=
                        self.write_exam_entries(&entries, overwrite, false, &locks)?;
                    continue;
                }
            }

            if data.get("by_id").and_then(Value::as_object).is_some()
                || data.get("by_title").and_then(Value::as_object).is_some()
            {
                received += quiz_keys(&data);
                *counts.get_mut("quiz").unwrap() += self.merge_quiz_dict(&data, overwrite, &locks)?;
                continue;
            }

            let vq = video_questions(&data);
            received += vq.len();
            *counts.get_mut("video").unwrap() += self.write_video_answers(&vq, overwrite, &locks)?;
        }

        if counts.values().any(|&v| v > 0) {
            self.export_locked(&locks).map_err(|e| CxError::ConfigError(
                format!("数据已合并，但刷新索引失败：{e}")
            ))?;
        }
        let inserted = self.checked_stats()?.indexed_count().saturating_sub(before);
        let changed = counts.values().sum::<usize>();
        Ok(MergeReport {
            counts,
            inserted,
            updated: changed.saturating_sub(inserted),
            skipped: received.saturating_sub(changed),
        })
    }

    fn merge_quiz_dict(&self, src: &Map<String, Value>, overwrite: bool, locks: &BatchLocks) -> CxResult<usize> {
        let src_id = src.get("by_id").and_then(Value::as_object);
        let src_title = src.get("by_title").and_then(Value::as_object);
        let mut added = 0usize;
        let quiz_path = self.quiz_path();
        let _lock = locks.acquire(&quiz_path)?;
        let mut dst = read_bank_file(&quiz_path, true)?;
        let mut meta = dst
            .get("_meta")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let mut by_id = dst
            .get("by_id")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let mut by_title = dst
            .get("by_title")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();

        if let Some(map) = src_id {
            for (k, v) in map {
                let kt = k.trim();
                let vt = v.as_str().unwrap_or("").trim();
                if !kt.is_empty() && !vt.is_empty() && (overwrite || !by_id.contains_key(kt)) {
                    if by_id.get(kt).and_then(Value::as_str) != Some(vt) {
                        by_id.insert(kt.to_string(), json!(vt));
                        added += 1;
                    }
                }
            }
        }
        if let Some(map) = src_title {
            for (k, v) in map {
                let kt = normalize_question_key(k);
                let vt = v.as_str().unwrap_or("").trim();
                if !kt.is_empty() && !vt.is_empty() && (overwrite || !by_title.contains_key(&kt)) {
                    if by_title.get(&kt).and_then(Value::as_str) != Some(vt) {
                        by_title.insert(kt, json!(vt));
                        added += 1;
                    }
                }
            }
        }
        if added > 0 {
            meta.insert(
                "updated".to_string(),
                json!(Local::now().format("%Y-%m-%dT%H:%M:%S").to_string()),
            );
            meta.insert("by_id_count".to_string(), json!(by_id.len()));
            meta.insert("by_title_count".to_string(), json!(by_title.len()));
            dst.insert("_meta".to_string(), Value::Object(meta));
            dst.insert("by_id".to_string(), Value::Object(by_id));
            dst.insert("by_title".to_string(), Value::Object(by_title));
            atomic_write_json(&quiz_path, &Value::Object(dst))?;
        }
        Ok(added)
    }

    pub fn export_index_files(&self) -> CxResult<Value> {
        let locks = BatchLocks::reserve(vec![self.merged_path(), self.csv_path()])?;
        self.export_locked(&locks)
    }

    fn export_locked(&self, locks: &BatchLocks) -> CxResult<Value> {
        let exam_data = read_bank_file(&self.exam_path(), true)?;
        let quiz_data = read_bank_file(&self.quiz_path(), true)?;
        let video_data = read_bank_file(&self.video_path(), true)?;
        let now = Local::now().format("%Y-%m-%dT%H:%M:%S").to_string();

        let exam_bt = exam_data
            .get("by_title")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let quiz_id = quiz_data
            .get("by_id")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let quiz_bt = quiz_data
            .get("by_title")
            .and_then(Value::as_object)
            .cloned()
            .unwrap_or_default();
        let video_q = video_questions(&video_data);

        let meta = json!({
            "exported_at": now,
            "source_dir": self.bank_dir.to_string_lossy(),
            "exam_count": exam_bt.len(),
            "quiz_by_id_count": quiz_id.len(),
            "quiz_by_title_count": quiz_bt.len(),
            "video_count": video_q.len(),
        });
        let merged = json!({
            "meta": meta,
            "exam_answers": {"by_title": exam_bt},
            "quiz_answers": {"by_id": quiz_id, "by_title": quiz_bt},
            "video_answers": {"questions": video_q},
        });
        let merged_path = self.merged_path();
        {
            let _lock = locks.acquire(&merged_path)?;
            atomic_write_json(&merged_path, &merged)?;
        }

        let csv_path = self.csv_path();
        {
            let _lock = locks.acquire(&csv_path)?;
            if let Some(p) = csv_path.parent() {
                fs::create_dir_all(p)?;
            }
            static TMP_SEQ: AtomicU64 = AtomicU64::new(0);
            let seq = TMP_SEQ.fetch_add(1, Ordering::Relaxed);
            let pid = std::process::id();
            let tmp = csv_path.with_file_name(format!("chaoxing_bank.{pid}.{seq}.csv.tmp"));
            let mut f = File::create(&tmp)?;
            // UTF-8 BOM for Excel compatibility
            f.write_all(b"\xEF\xBB\xBFsource,key_type,key,question_type,answer\r\n")?;
            let write_row = |f: &mut File, cols: [&str; 5]| -> std::io::Result<()> {
                for (i, col) in cols.iter().enumerate() {
                    if i > 0 {
                        f.write_all(b",")?;
                    }
                    if col.contains([',', '"', '\n', '\r']) {
                        let escaped = col.replace('"', "\"\"");
                        write!(f, "\"{escaped}\"")?;
                    } else {
                        f.write_all(col.as_bytes())?;
                    }
                }
                f.write_all(b"\r\n")
            };
            if let Some(bt) = merged["exam_answers"]["by_title"].as_object() {
                for (k, v) in bt {
                    let qt = v.get("type").and_then(Value::as_str).unwrap_or("");
                    let ans = v
                        .get("answer_texts")
                        .and_then(Value::as_array)
                        .map(|a| {
                            a.iter()
                                .filter_map(Value::as_str)
                                .collect::<Vec<_>>()
                                .join(" | ")
                        })
                        .unwrap_or_default();
                    write_row(&mut f, ["exam", "by_title", k, qt, &ans])?;
                }
            }
            if let Some(qi) = merged["quiz_answers"]["by_id"].as_object() {
                for (k, v) in qi {
                    write_row(&mut f, ["quiz", "by_id", k, "", v.as_str().unwrap_or("")])?;
                }
            }
            if let Some(qt) = merged["quiz_answers"]["by_title"].as_object() {
                for (k, v) in qt {
                    write_row(&mut f, ["quiz", "by_title", k, "", v.as_str().unwrap_or("")])?;
                }
            }
            if let Some(vq) = merged["video_answers"]["questions"].as_object() {
                for (k, v) in vq {
                    write_row(&mut f, ["video", "questions", k, "", video_text(v)])?;
                }
            }
            f.sync_all()?;
            drop(f);
            if let Err(e) = fs::rename(&tmp, &csv_path) {
                let _ = fs::remove_file(&tmp);
                return Err(CxError::Io(e));
            }
        }
        Ok(merged["meta"].clone())
    }
}

fn quiz_keys(data: &Map<String, Value>) -> usize {
    ["by_id", "by_title"].iter()
        .filter_map(|k| data.get(*k).and_then(Value::as_object)).map(Map::len).sum()
}

fn video_text(v: &Value) -> &str {
    v.as_str().or_else(|| v.get("answer").and_then(Value::as_str)).unwrap_or("").trim()
}

fn video_questions(data: &Map<String, Value>) -> Map<String, Value> {
    if let Some(q) = data.get("questions").and_then(Value::as_object) {
        q.clone()
    } else if data.values().all(Value::is_string) {
        data.clone()
    } else {
        Map::new()
    }
}

fn exam_entries_from_by_title(bt: &Map<String, Value>) -> Vec<ExamLookAnswer> {
    let mut entries = Vec::new();
    for (k, v) in bt {
        if let Some(obj) = v.as_object() {
            let texts: Vec<String> = obj
                .get("answer_texts")
                .and_then(Value::as_array)
                .map(|arr| {
                    arr.iter()
                        .filter_map(Value::as_str)
                        .map(ToOwned::to_owned)
                        .collect()
                })
                .unwrap_or_default();
            entries.push(ExamLookAnswer {
                stem: k.clone(),
                qtype: obj
                    .get("type")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
                answer_texts: texts,
            });
        }
    }
    entries
}
