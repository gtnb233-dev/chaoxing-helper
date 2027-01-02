use std::collections::BTreeMap;
use std::sync::OnceLock;

use regex::Regex;
use scraper::{ElementRef, Html, Node, Selector};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};

use crate::font_decoder::FontDecoder;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CourseInfo {
    pub id: String,
    pub info: String,
    pub roleid: String,
    #[serde(rename = "clazzId")]
    pub clazz_id: String,
    #[serde(rename = "courseId")]
    pub course_id: String,
    pub cpi: String,
    pub title: String,
    pub desc: String,
    pub teacher: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CourseFolder {
    pub id: String,
    pub rename: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CoursePointItem {
    pub id: String,
    pub title: String,
    #[serde(rename = "jobCount")]
    pub job_count: Value,
    pub has_finished: bool,
    pub need_unlock: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct CoursePointList {
    #[serde(rename = "hasLocked")]
    pub has_locked: bool,
    pub enc: String,
    pub points: Vec<CoursePointItem>,
}

fn elem_text_trim(el: ElementRef<'_>) -> String {
    el.text().collect::<String>().trim().to_string()
}

fn elem_text_space_trim(el: ElementRef<'_>) -> String {
    let mut parts = Vec::new();
    for t in el.text() {
        let s = t.trim();
        if !s.is_empty() {
            parts.push(s);
        }
    }
    parts.join(" ")
}

/// Mirrors `api/decode.py::decode_course_list`.
pub fn decode_course_list(html_text: &str) -> Vec<CourseInfo> {
    let doc = Html::parse_document(html_text);
    let sel_div = Selector::parse("div.course").unwrap();
    let sel_not_open = Selector::parse("a.not-open-tip, div.not-open-tip").unwrap();
    let sel_clazz = Selector::parse("input.clazzId").unwrap();
    let sel_cid = Selector::parse("input.courseId").unwrap();
    let sel_a = Selector::parse("a").unwrap();
    let sel_name = Selector::parse("span.course-name").unwrap();
    let sel_desc = Selector::parse("p.margint10").unwrap();
    let sel_teacher = Selector::parse("p.color3").unwrap();
    let re_cpi = Regex::new(r"cpi=(.*?)&").unwrap();

    let mut course_list = Vec::new();
    for course in doc.select(&sel_div) {
        if course.select(&sel_not_open).next().is_some() {
            continue;
        }
        let id = course.value().attr("id").unwrap_or("").to_string();
        let info = course.value().attr("info").unwrap_or("").to_string();
        let roleid = course.value().attr("roleid").unwrap_or("").to_string();
        let clazz_id = course
            .select(&sel_clazz)
            .next()
            .and_then(|e| e.value().attr("value"))
            .unwrap_or("")
            .to_string();
        let course_id = course
            .select(&sel_cid)
            .next()
            .and_then(|e| e.value().attr("value"))
            .unwrap_or("")
            .to_string();
        let href = course
            .select(&sel_a)
            .next()
            .and_then(|e| e.value().attr("href"))
            .unwrap_or("");
        let cpi = re_cpi
            .captures(href)
            .map(|c| c[1].to_string())
            .unwrap_or_default();
        let title = course
            .select(&sel_name)
            .next()
            .and_then(|e| e.value().attr("title"))
            .unwrap_or("")
            .to_string();
        let desc = course
            .select(&sel_desc)
            .next()
            .and_then(|e| e.value().attr("title"))
            .unwrap_or("")
            .to_string();
        let teacher = course
            .select(&sel_teacher)
            .next()
            .and_then(|e| e.value().attr("title"))
            .unwrap_or("")
            .to_string();

        course_list.push(CourseInfo {
            id,
            info,
            roleid,
            clazz_id,
            course_id,
            cpi,
            title,
            desc,
            teacher,
        });
    }

    if course_list.is_empty() {
        let sel_li = Selector::parse("li.course").unwrap();
        let sel_a_cpi = Selector::parse("a[href*='cpi=']").unwrap();
        let sel_p = Selector::parse("div.course-info p").unwrap();
        let re_cpi2 = Regex::new(r"cpi=([^&]+)").unwrap();

        for li in doc.select(&sel_li) {
            if li.select(&sel_not_open).next().is_some() {
                continue;
            }
            let cid = li
                .value()
                .attr("courseid")
                .or_else(|| li.value().attr("courseId"))
                .unwrap_or("")
                .trim()
                .to_string();
            let clazz = li
                .value()
                .attr("clazzid")
                .or_else(|| li.value().attr("clazzId"))
                .unwrap_or("")
                .trim()
                .to_string();
            if cid.is_empty() || clazz.is_empty() {
                continue;
            }
            let mut cpi = li
                .value()
                .attr("personid")
                .or_else(|| li.value().attr("personId"))
                .unwrap_or("")
                .trim()
                .to_string();
            if cpi.is_empty() {
                if let Some(a_tag) = li.select(&sel_a_cpi).next() {
                    if let Some(href) = a_tag.value().attr("href") {
                        if let Some(c) = re_cpi2.captures(href) {
                            cpi = c[1].to_string();
                        }
                    }
                }
            }
            let title = li
                .select(&sel_name)
                .next()
                .map(|e| {
                    e.value()
                        .attr("title")
                        .filter(|s| !s.is_empty())
                        .map(ToOwned::to_owned)
                        .unwrap_or_else(|| elem_text_trim(e))
                })
                .unwrap_or_default()
                .trim()
                .to_string();
            let p_tags: Vec<ElementRef<'_>> = li.select(&sel_p).collect();
            let teacher = if p_tags.len() >= 2 {
                p_tags[1]
                    .value()
                    .attr("title")
                    .map(ToOwned::to_owned)
                    .unwrap_or_else(|| elem_text_trim(p_tags[1]))
            } else if !p_tags.is_empty() {
                p_tags[0]
                    .value()
                    .attr("title")
                    .map(ToOwned::to_owned)
                    .unwrap_or_else(|| elem_text_trim(p_tags[0]))
            } else {
                String::new()
            }
            .trim()
            .to_string();
            let id = li
                .value()
                .attr("id")
                .filter(|s| !s.is_empty())
                .map(ToOwned::to_owned)
                .unwrap_or_else(|| format!("course_{cid}_{clazz}"));

            course_list.push(CourseInfo {
                id,
                info: String::new(),
                roleid: String::new(),
                clazz_id: clazz,
                course_id: cid,
                cpi,
                title,
                desc: String::new(),
                teacher,
            });
        }
    }

    course_list
}

/// Mirrors `api/decode.py::decode_course_folder`.
pub fn decode_course_folder(html_text: &str) -> Vec<CourseFolder> {
    let doc = Html::parse_document(html_text);
    let sel_li = Selector::parse("ul.file-list > li").unwrap();
    let sel_in = Selector::parse("input.rename-input").unwrap();
    let mut out = Vec::new();
    for li in doc.select(&sel_li) {
        let Some(fid) = li.value().attr("fileid").filter(|s| !s.is_empty()) else {
            continue;
        };
        let rename = li
            .select(&sel_in)
            .next()
            .and_then(|e| e.value().attr("value"))
            .unwrap_or("")
            .to_string();
        out.push(CourseFolder {
            id: fid.to_string(),
            rename,
        });
    }
    out
}

/// Mirrors `api/decode.py::extract_course_enc`.
pub fn extract_course_enc(html_text: &str) -> String {
    if html_text.is_empty() {
        return String::new();
    }
    let doc = Html::parse_document(html_text);
    let sel = Selector::parse("input#enc").unwrap();
    if let Some(el) = doc.select(&sel).next() {
        let val = el.value().attr("value").unwrap_or("").trim();
        if !val.is_empty() {
            return val.to_string();
        }
    }
    static RE_ENC: OnceLock<[Regex; 3]> = OnceLock::new();
    let patterns = RE_ENC.get_or_init(|| {
        [
            Regex::new(r#"(?i)<input[^>]*\bid=["']enc["'][^>]*\bvalue=["']([^"']+)["']"#).unwrap(),
            Regex::new(r#"(?i)<input[^>]*\bvalue=["']([^"']+)["'][^>]*\bid=["']enc["']"#).unwrap(),
            Regex::new(r#"(?i)\bvar\s+enc\s*=\s*["']([0-9a-fA-F]{16,64})["']"#).unwrap(),
        ]
    });
    for re in patterns {
        if let Some(c) = re.captures(html_text) {
            return c[1].trim().to_string();
        }
    }
    String::new()
}

/// Mirrors `api/decode.py::decode_course_point`.
pub fn decode_course_point(html_text: &str) -> CoursePointList {
    let doc = Html::parse_document(html_text);
    let sel_unit = Selector::parse("div.chapter_unit").unwrap();
    let sel_li = Selector::parse("li").unwrap();
    let sel_div = Selector::parse("div").unwrap();
    let sel_title = Selector::parse("a.clicktitle").unwrap();
    let sel_hover = Selector::parse("span.bntHoverTips").unwrap();
    let sel_jc = Selector::parse("input.knowledgeJobCount").unwrap();
    let sel_lock = Selector::parse(".icon_lock, .lock_icon, .catalog_lock, [class*='lock']").unwrap();
    let re_cur = Regex::new(r"^cur(\d{1,20})$").unwrap();

    let mut has_locked = false;
    let mut points = Vec::new();

    for unit in doc.select(&sel_unit) {
        for raw_pt in unit.select(&sel_li) {
            let Some(point) = raw_pt.select(&sel_div).next() else {
                continue;
            };
            let Some(id_attr) = point.value().attr("id") else {
                continue;
            };
            let Some(c) = re_cur.captures(id_attr) else {
                continue;
            };
            let point_id = c[1].to_string();
            let point_title = point
                .select(&sel_title)
                .next()
                .map(|e| e.text().collect::<String>().replace('\n', "").trim().to_string())
                .unwrap_or_default();

            let job_count = if let Some(jc_el) = point.select(&sel_jc).next() {
                Value::String(jc_el.value().attr("value").unwrap_or("1").to_string())
            } else {
                Value::Number(1.into())
            };

            let hover_el = point.select(&sel_hover).next();
            let hover_text = hover_el
                .map(|e| e.text().collect::<String>())
                .unwrap_or_default();

            let mut need_unlock = ["解锁", "未开放", "完成上一", "闯关"]
                .iter()
                .any(|kw| hover_text.contains(kw))
                || point.select(&sel_lock).next().is_some();

            let mut is_finished = false;
            if hover_el.is_some() && hover_text.contains("已完成") {
                is_finished = true;
                need_unlock = false;
            }
            if need_unlock {
                has_locked = true;
            }
            points.push(CoursePointItem {
                id: point_id,
                title: point_title,
                job_count,
                has_finished: is_finished,
                need_unlock,
            });
        }
    }

    // Fallback DOM: mooc1/mycourse/studentstudycourselist
    if points.is_empty() {
        let sel_fb = Selector::parse(r#"div.posCatalog_select[id^="cur"]"#).unwrap();
        let sel_name = Selector::parse("span.posCatalog_name").unwrap();
        let sel_unfin = Selector::parse("input.jobUnfinishCount").unwrap();
        let sel_tip = Selector::parse("span.prevHoverTips").unwrap();
        let sel_done = Selector::parse(".icon_Completed").unwrap();
        let sel_fb_lock = Selector::parse(".icon_lock, .lock_icon, [class*='lock']").unwrap();

        for div in doc.select(&sel_fb) {
            let Some(id_attr) = div.value().attr("id") else {
                continue;
            };
            let Some(c) = re_cur.captures(id_attr) else {
                continue;
            };
            let pid = c[1].to_string();
            let title = div
                .select(&sel_name)
                .next()
                .map(|e| {
                    e.value()
                        .attr("title")
                        .filter(|s| !s.is_empty())
                        .map(ToOwned::to_owned)
                        .unwrap_or_else(|| elem_text_space_trim(e))
                })
                .unwrap_or_default()
                .trim()
                .to_string();
            let job_count = div
                .select(&sel_unfin)
                .next()
                .and_then(|e| e.value().attr("value"))
                .unwrap_or("0")
                .to_string();
            let tip_text = div
                .select(&sel_tip)
                .next()
                .map(elem_text_space_trim)
                .unwrap_or_default();
            let is_finished = div.select(&sel_done).next().is_some() || tip_text.contains("已完成");
            let need_unlock = !is_finished
                && (["解锁", "未开放", "完成上一", "闯关"]
                    .iter()
                    .any(|kw| tip_text.contains(kw))
                    || div.select(&sel_fb_lock).next().is_some());
            if need_unlock {
                has_locked = true;
            }
            points.push(CoursePointItem {
                id: pid,
                title,
                job_count: Value::String(job_count),
                has_finished: is_finished,
                need_unlock,
            });
        }
    }

    CoursePointList {
        has_locked,
        enc: extract_course_enc(html_text),
        points,
    }
}

/// Mirrors `api/decode.py::decode_course_card`.
pub fn decode_course_card(html_text: &str) -> (Vec<Value>, Map<String, Value>) {
    if html_text.contains("章节未开放") {
        let mut info = Map::new();
        info.insert("notOpen".to_string(), Value::Bool(true));
        return (Vec::new(), info);
    }

    // Match `mArg = {...};` cleanly (preserving inner spaces if valid JSON; fallback to space-stripped like Python)
    static RE_MARG_RAW: OnceLock<Regex> = OnceLock::new();
    static RE_MARG_COMPACT: OnceLock<Regex> = OnceLock::new();
    let re_raw = RE_MARG_RAW.get_or_init(|| Regex::new(r"mArg\s*=\s*(\{[^\r\n]*?\});").unwrap());
    let re_compact = RE_MARG_COMPACT.get_or_init(|| Regex::new(r"mArg=\{(.*?)\};").unwrap());

    let parsed_val: Option<Value> = re_raw
        .captures(html_text)
        .and_then(|c| serde_json::from_str::<Value>(&c[1]).ok())
        .or_else(|| {
            let no_spaces = html_text.replace(' ', "");
            re_compact
                .captures(&no_spaces)
                .and_then(|c| serde_json::from_str::<Value>(&format!("{{{}}}", &c[1])).ok())
        });

    let Some(Value::Object(cards_data)) = parsed_val else {
        return (Vec::new(), Map::new());
    };
    if cards_data.is_empty() {
        return (Vec::new(), Map::new());
    }

    let job_info = extract_job_info(&cards_data);
    let cards = cards_data
        .get("attachments")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let job_list = process_attachment_cards(&cards);
    (job_list, job_info)
}

fn extract_job_info(cards_data: &Map<String, Value>) -> Map<String, Value> {
    let Some(Value::Object(defaults)) = cards_data.get("defaults") else {
        return Map::new();
    };
    if defaults.is_empty() {
        return Map::new();
    }
    let mut info = Map::new();
    let str_or_empty = |k: &str| defaults.get(k).cloned().unwrap_or_else(|| json!(""));
    info.insert("ktoken".into(), str_or_empty("ktoken"));
    info.insert("mtEnc".into(), str_or_empty("mtEnc"));
    info.insert(
        "reportTimeInterval".into(),
        defaults.get("reportTimeInterval").cloned().unwrap_or_else(|| json!(60)),
    );
    info.insert("defenc".into(), str_or_empty("defenc"));
    info.insert("cardid".into(), str_or_empty("cardid"));
    info.insert("cpi".into(), str_or_empty("cpi"));
    info.insert("qnenc".into(), str_or_empty("qnenc"));
    info.insert("knowledgeid".into(), str_or_empty("knowledgeid"));
    for opt_k in [
        "schooldoublespeed",
        "ignoreVideoCtrl",
        "videoAutoPlay",
        "startCapture",
        "playingCapture",
        "captureInterval",
        "silentFaceCapture",
        "chapterCapture",
    ] {
        info.insert(
            opt_k.into(),
            defaults.get(opt_k).cloned().unwrap_or(Value::Null),
        );
    }
    info
}

pub fn process_attachment_cards(cards: &[Value]) -> Vec<Value> {
    let mut job_list = Vec::new();
    for raw_card in cards {
        let Some(card_obj) = raw_card.as_object() else {
            continue;
        };
        if card_obj
            .get("isPassed")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            continue;
        }
        let mut card = card_obj.clone();

        if card.get("job").map(Value::is_null).unwrap_or(true) {
            let card_type = card
                .get("type")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_lowercase();
            let prop = card.get("property").and_then(Value::as_object);
            let is_live = card_type.contains("live")
                || prop
                    .map(|p| {
                        p.get("liveId").map(|v| !v.is_null()).unwrap_or(false)
                            || p.get("streamName").map(|v| !v.is_null()).unwrap_or(false)
                            || p.get("vdoid").map(|v| !v.is_null()).unwrap_or(false)
                    })
                    .unwrap_or(false);
            if is_live {
                if let Some(j) = process_live_task(&card) {
                    job_list.push(j);
                }
                continue;
            }
            if card_type == "workid" {
                job_list.push(process_work_task(&card));
                continue;
            }
            if let Some(j) = process_read_task(&card) {
                job_list.push(j);
            }
            continue;
        }

        if let Some(Value::String(oi)) = card.get("otherInfo") {
            let cleaned = oi.split('&').next().unwrap_or("").to_string();
            card.insert("otherInfo".into(), Value::String(cleaned));
        }

        let card_type = card
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_lowercase();
        let prop = card.get("property").and_then(Value::as_object);
        let prop_type = prop
            .and_then(|p| p.get("type"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_lowercase();
        let resource_type = prop
            .and_then(|p| p.get("resourceType"))
            .and_then(Value::as_str)
            .unwrap_or("")
            .to_lowercase();

        let is_live = card_type.contains("live")
            || prop_type.contains("live")
            || resource_type.contains("live")
            || card_type.contains("livestream")
            || prop
                .map(|p| {
                    p.get("liveId").map(|v| !v.is_null()).unwrap_or(false)
                        || p.get("streamName").map(|v| !v.is_null()).unwrap_or(false)
                        || p.get("vdoid").map(|v| !v.is_null()).unwrap_or(false)
                })
                .unwrap_or(false);

        if is_live {
            if let Some(j) = process_live_task(&card) {
                job_list.push(j);
            }
        } else if card_type == "video" {
            if let Some(j) = process_video_task(&card) {
                job_list.push(j);
            }
        } else if card_type == "document" {
            job_list.push(process_document_task(&card));
        } else if card_type == "workid" {
            job_list.push(process_work_task(&card));
        } else if card_type == "read" {
            if let Some(j) = process_read_task(&card) {
                job_list.push(j);
            }
        }
    }
    job_list
}

fn val_or_empty(m: &Map<String, Value>, key: &str) -> Value {
    m.get(key).cloned().unwrap_or_else(|| json!(""))
}

fn process_live_task(card: &Map<String, Value>) -> Option<Value> {
    let prop = card
        .get("property")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let jobid = card
        .get("jobid")
        .cloned()
        .unwrap_or_else(|| match card.get("id") {
            Some(Value::String(s)) => Value::String(s.clone()),
            Some(Value::Null) | None => json!(""),
            Some(other) => Value::String(other.to_string()),
        });
    let name = prop
        .get("title")
        .or_else(|| prop.get("name"))
        .cloned()
        .unwrap_or_else(|| json!("未知直播"));
    Some(json!({
        "type": "live",
        "jobid": jobid,
        "name": name,
        "otherinfo": val_or_empty(card, "otherInfo"),
        "property": Value::Object(prop.clone()),
        "mid": val_or_empty(card, "mid"),
        "objectid": val_or_empty(card, "objectId"),
        "aid": val_or_empty(card, "aid"),
        "liveId": prop.get("liveId").cloned().unwrap_or(Value::Null),
        "streamName": prop.get("streamName").cloned().unwrap_or(Value::Null),
    }))
}

fn process_read_task(card: &Map<String, Value>) -> Option<Value> {
    let ct = card
        .get("type")
        .and_then(Value::as_str)
        .unwrap_or("")
        .to_lowercase();
    if ct != "read" {
        return None;
    }
    let prop = card
        .get("property")
        .and_then(Value::as_object)
        .cloned()
        .unwrap_or_default();
    let is_truthy = |v: Option<&Value>| -> bool {
        match v {
            None | Some(Value::Null) => false,
            Some(Value::String(s)) => !s.is_empty(),
            Some(Value::Bool(b)) => *b,
            _ => true,
        }
    };
    let read_jobid = if is_truthy(card.get("jobid")) {
        card.get("jobid").cloned().unwrap()
    } else if is_truthy(prop.get("jobid")) {
        prop.get("jobid").cloned().unwrap()
    } else {
        json!("")
    };
    let djobid = if is_truthy(prop.get("_jobid")) {
        prop.get("_jobid").cloned().unwrap()
    } else {
        json!("")
    };
    let jobid = if is_truthy(Some(&read_jobid)) {
        read_jobid.clone()
    } else {
        djobid.clone()
    };
    let special = is_truthy(Some(&djobid)) && !is_truthy(Some(&read_jobid));
    let jtoken = if is_truthy(card.get("jtoken")) {
        card.get("jtoken").cloned().unwrap()
    } else if is_truthy(prop.get("jtoken")) {
        prop.get("jtoken").cloned().unwrap()
    } else {
        json!("")
    };

    Some(json!({
        "title": val_or_empty(&prop, "title"),
        "type": "read",
        "id": val_or_empty(&prop, "id"),
        "jobid": jobid,
        "read_jobid": read_jobid,
        "djobid": djobid,
        "special": special,
        "jtoken": jtoken,
        "mid": val_or_empty(card, "mid"),
        "otherinfo": val_or_empty(card, "otherInfo"),
        "enc": val_or_empty(card, "enc"),
        "aid": val_or_empty(card, "aid"),
    }))
}

fn process_video_task(card: &Map<String, Value>) -> Option<Value> {
    let mid = card.get("mid")?.clone();
    let prop = card.get("property").and_then(Value::as_object);
    Some(json!({
        "type": "video",
        "jobid": val_or_empty(card, "jobid"),
        "name": prop.and_then(|p| p.get("name")).cloned().unwrap_or_else(|| json!("")),
        "otherinfo": val_or_empty(card, "otherInfo"),
        "mid": mid,
        "objectid": val_or_empty(card, "objectId"),
        "aid": val_or_empty(card, "aid"),
        "playTime": card.get("playTime").cloned().unwrap_or_else(|| json!(0)),
        "rt": prop.and_then(|p| p.get("rt")).cloned().unwrap_or_else(|| json!("")),
        "attDuration": val_or_empty(card, "attDuration"),
        "attDurationEnc": val_or_empty(card, "attDurationEnc"),
        "videoFaceCaptureEnc": val_or_empty(card, "videoFaceCaptureEnc"),
    }))
}

fn process_document_task(card: &Map<String, Value>) -> Value {
    let prop = card.get("property").and_then(Value::as_object);
    json!({
        "type": "document",
        "jobid": val_or_empty(card, "jobid"),
        "otherinfo": val_or_empty(card, "otherInfo"),
        "jtoken": val_or_empty(card, "jtoken"),
        "mid": val_or_empty(card, "mid"),
        "enc": val_or_empty(card, "enc"),
        "aid": val_or_empty(card, "aid"),
        "objectid": prop.and_then(|p| p.get("objectid")).cloned().unwrap_or_else(|| json!("")),
    })
}

fn process_work_task(card: &Map<String, Value>) -> Value {
    let prop = card.get("property").and_then(Value::as_object);
    let non_empty = |v: Option<&Value>| -> Option<Value> {
        match v {
            Some(Value::String(s)) if !s.is_empty() => Some(Value::String(s.clone())),
            Some(v) if !v.is_null() && !v.is_string() => Some(v.clone()),
            _ => None,
        }
    };
    let jobid = non_empty(card.get("jobid"))
        .or_else(|| non_empty(prop.and_then(|p| p.get("_jobid"))))
        .or_else(|| non_empty(prop.and_then(|p| p.get("workid"))))
        .unwrap_or_else(|| json!(""));
    json!({
        "type": "workid",
        "jobid": jobid,
        "otherinfo": val_or_empty(card, "otherInfo"),
        "mid": val_or_empty(card, "mid"),
        "enc": val_or_empty(card, "enc"),
        "aid": val_or_empty(card, "aid"),
    })
}

fn get_question_type(code: &str) -> &'static str {
    match code {
        "0" => "single",
        "1" => "multiple",
        "2" => "completion",
        "3" => "judgement",
        "4" => "shortanswer",
        _ => "unknown",
    }
}

fn extract_title(el: ElementRef<'_>, decoder: Option<&FontDecoder>) -> String {
    let mut raw = String::new();
    for desc in el.descendants() {
        match desc.value() {
            Node::Text(t) => raw.push_str(t.text.as_ref()),
            Node::Element(e) if e.name() == "img" => {
                let src = e.attr("src").unwrap_or("");
                raw.push_str(&format!(r#"<img src="{src}">"#));
            }
            _ => {}
        }
    }
    let cleaned = raw.replace(['\r', '\t', '\n'], "");
    if let Some(dec) = decoder {
        dec.decode(&cleaned).unwrap_or(cleaned)
    } else {
        cleaned
    }
}

fn extract_choice(el: ElementRef<'_>, decoder: Option<&FontDecoder>) -> String {
    let choice = el
        .value()
        .attr("aria-label")
        .filter(|s| !s.is_empty())
        .map(ToOwned::to_owned)
        .unwrap_or_else(|| el.text().collect::<String>());
    if choice.is_empty() {
        return String::new();
    }
    let cleaned0 = choice.replace(['\r', '\t', '\n'], "");
    let decoded = if let Some(dec) = decoder {
        dec.decode(&cleaned0).unwrap_or(cleaned0)
    } else {
        cleaned0
    };
    let trimmed = decoded.trim();
    if let Some(stripped) = trimmed.strip_suffix("选择") {
        stripped.trim_end().to_string()
    } else {
        trimmed.to_string()
    }
}

/// Mirrors `api/decode.py::decode_questions_info`.
pub fn decode_questions_info(html_content: &str) -> Value {
    let doc = Html::parse_document(html_content);
    let sel_form = Selector::parse("form").unwrap();
    let sel_input = Selector::parse("input").unwrap();
    let sel_style = Selector::parse("style#cxSecretStyle").unwrap();
    let sel_q = Selector::parse("div.singleQuesId").unwrap();
    let sel_timu = Selector::parse("div.TiMu").unwrap();
    let sel_title = Selector::parse("div.Zy_TItle").unwrap();
    let sel_ul = Selector::parse("ul").unwrap();
    let sel_li = Selector::parse("li").unwrap();

    let mut form_data = Map::new();
    let form_opt = doc.select(&sel_form).next();
    if let Some(form) = form_opt {
        for inp in form.select(&sel_input) {
            let Some(name_str) = inp.value().attr("name") else {
                continue;
            };
            if name_str.is_empty() || name_str.contains("answer") {
                continue;
            }
            let val = inp.value().attr("value").unwrap_or("");
            form_data.insert(name_str.to_string(), json!(val));
        }
    }

    let decoder = if doc.select(&sel_style).next().is_some() {
        let fd = FontDecoder::from_html(html_content);
        if fd.is_ready() {
            Some(fd)
        } else {
            None
        }
    } else {
        None
    };

    let mut questions = Vec::new();
    let mut ids = Vec::new();
    if let Some(form) = form_opt {
        for div_tag in form.select(&sel_q) {
            let qid = div_tag.value().attr("data").unwrap_or("").to_string();
            let q_type_code = div_tag
                .select(&sel_timu)
                .next()
                .and_then(|e| e.value().attr("data"))
                .unwrap_or("")
                .to_string();
            let q_type = get_question_type(&q_type_code);
            let q_title = div_tag
                .select(&sel_title)
                .next()
                .map(|e| extract_title(e, decoder.as_ref()))
                .unwrap_or_default();
            let mut opts: Vec<String> = div_tag
                .select(&sel_ul)
                .next()
                .map(|ul| {
                    ul.select(&sel_li)
                        .map(|li| extract_choice(li, decoder.as_ref()))
                        .collect()
                })
                .unwrap_or_default();
            opts.sort();
            let q_options = opts.join("\n");

            let mut af = BTreeMap::new();
            af.insert(format!("answer{qid}"), "");
            af.insert(format!("answertype{qid}"), q_type_code.as_str());

            ids.push(qid.clone());
            questions.push(json!({
                "id": qid,
                "title": q_title,
                "options": q_options,
                "type": q_type,
                "answerField": af,
            }));
        }
    }

    form_data.insert("questions".to_string(), Value::Array(questions));
    form_data.insert("answerwqbid".to_string(), json!(format!("{},", ids.join(","))));
    Value::Object(form_data)
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct WorkRecordDetail {
    pub id: String,
    pub title: String,
    pub type_label: String,
    pub my_answer: String,
    pub correct_answer: String,
    pub parse_ok: bool,
}

/// Mirrors `api/base.py::_parse_work_record_detail`.
pub fn parse_work_record_detail(html_text: &str) -> Vec<WorkRecordDetail> {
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

    static RE_Q_START: OnceLock<Regex> = OnceLock::new();
    static RE_TITLE: OnceLock<Regex> = OnceLock::new();
    static RE_TAGS: OnceLock<Regex> = OnceLock::new();
    static RE_WS: OnceLock<Regex> = OnceLock::new();

    let re_q = RE_Q_START.get_or_init(|| {
        Regex::new(r#"<div class="TiMu[^"]*singleQuesId" data="(\d+)"[^>]*>"#).unwrap()
    });
    let re_title =
        RE_TITLE.get_or_init(|| Regex::new(r"(?s)newZy_TItle\x22>(.*?)</span>(.*?)</div>").unwrap());
    let re_tags = RE_TAGS.get_or_init(|| Regex::new(r"<[^>]+>").unwrap());
    let re_ws = RE_WS.get_or_init(|| Regex::new(r"\s+").unwrap());

    static RE_MY: OnceLock<[Regex; 3]> = OnceLock::new();
    static RE_RIGHT: OnceLock<[Regex; 3]> = OnceLock::new();
    let re_my = RE_MY.get_or_init(|| {
        [
            Regex::new(r#"(?s)我的答案[:：]</span>\s*<div class="fl answerCon">\s*(.*?)\s*</div>"#).unwrap(),
            Regex::new(r#"(?s)我的答案[:：]\s*</span>\s*<div[^>]*class="[^"]*answerCon[^"]*"[^>]*>\s*(.*?)\s*</div>"#).unwrap(),
            Regex::new(r#"(?s)我的答案[:：]\s*</span>\s*<span[^>]*>\s*(.*?)\s*</span>"#).unwrap(),
        ]
    });
    let re_right = RE_RIGHT.get_or_init(|| {
        [
            Regex::new(r#"(?s)正确答案[:：]</span>\s*<div class="fl answerCon">\s*(.*?)\s*</div>"#).unwrap(),
            Regex::new(r#"(?s)正确答案[:：]\s*</span>\s*<div[^>]*class="[^"]*answerCon[^"]*"[^>]*>\s*(.*?)\s*</div>"#).unwrap(),
            Regex::new(r#"(?s)正确答案[:：]\s*</span>\s*<span[^>]*>\s*(.*?)\s*</span>"#).unwrap(),
        ]
    });
    let extract_answer = |qb: &str, patterns: &[Regex; 3]| -> Option<String> {
        for re in patterns {
            if let Some(c) = re.captures(qb) {
                let cleaned = re_tags.replace_all(&c[1], "");
                return Some(cleaned.trim().to_string());
            }
        }
        None
    };

    let matches: Vec<(usize, usize, String)> = re_q
        .captures_iter(html_text)
        .filter_map(|c| {
            let whole = c.get(0)?;
            Some((whole.start(), whole.end(), c[1].to_string()))
        })
        .collect();

    let mut out = Vec::new();
    for (idx, (_, body_start, qid)) in matches.iter().enumerate() {
        let next_start = matches
            .get(idx + 1)
            .map(|x| x.0)
            .unwrap_or(html_text.len());
        // Also cap at next `<div class="TiMu` just like Python's lookahead `(?=<div class="TiMu|$)`
        let tail = &html_text[*body_start..next_start];
        let qb = match tail.find(r#"<div class="TiMu"#) {
            Some(pos) => &tail[..pos],
            None => tail,
        };

        let (type_label, mut title) = if let Some(tm) = re_title.captures(qb) {
            (
                re_tags.replace_all(&tm[1], "").trim().to_string(),
                re_tags.replace_all(&tm[2], "").into_owned(),
            )
        } else {
            (String::new(), String::new())
        };
        if let Some(ref dec) = decoder {
            if !title.is_empty() {
                if let Ok(d) = dec.decode(&title) {
                    title = d;
                }
            }
        }
        title = re_ws.replace_all(&title, " ").trim().to_string();

        let my_raw = extract_answer(qb, re_my);
        let mut correct_raw = extract_answer(qb, re_right);
        if correct_raw.is_none()
            && my_raw.as_ref().map(|s| !s.is_empty()).unwrap_or(false)
            && qb.contains("marking_dui")
        {
            correct_raw = my_raw.clone();
        }
        let parse_ok = my_raw.is_some() && correct_raw.is_some();
        out.push(WorkRecordDetail {
            id: qid.clone(),
            title,
            type_label,
            my_answer: my_raw.unwrap_or_default(),
            correct_answer: correct_raw.unwrap_or_default(),
            parse_ok,
        });
    }
    out
}

/// Mirrors `api/base.py::normalize_answer_text`.
pub fn normalize_answer_text(ans: Option<&str>) -> String {
    let raw = ans.unwrap_or("");
    let s: String = raw
        .chars()
        .filter(|c| !c.is_whitespace())
        .collect::<String>()
        .to_uppercase();
    if matches!(
        s.as_str(),
        "TRUE" | "T" | "1" | "对" | "正确" | "√" | "是" | "YES" | "Y"
    ) {
        return "TRUE".to_string();
    }
    if matches!(
        s.as_str(),
        "FALSE" | "F" | "0" | "错" | "错误" | "×" | "X" | "否" | "NO" | "N" | "不对" | "不正确"
    ) {
        return "FALSE".to_string();
    }
    if !s.is_empty() && s.bytes().all(|b| b.is_ascii_uppercase() || b.is_ascii_digit()) {
        return s;
    }

    static RE_LEAD: OnceLock<Regex> = OnceLock::new();
    static RE_PUNCT: OnceLock<Regex> = OnceLock::new();
    let re_lead = RE_LEAD.get_or_init(|| Regex::new(r"^[A-Z][.、:：)?）]").unwrap());
    let re_punct =
        RE_PUNCT.get_or_init(|| Regex::new(r#"[，。、！？；：,.!?;:()（）\[\]【】"“”‘’\-_/\\|]"#).unwrap());

    let s1 = re_lead.replace(&s, "");
    re_punct.replace_all(&s1, "").into_owned()
}
