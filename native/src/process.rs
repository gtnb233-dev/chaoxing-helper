use serde::{Deserialize, Serialize};
use serde_json::Value;

const SIGN_DONE_TEXTS: &[&str] = &[
    "success",
    "successful",
    "签到成功",
    "已经签到",
    "您已经签到",
    "已签到",
];

const SIGN_TEXT_PUNCT: &[char] = &[
    '.', '!', '。', '！', ',', '，', ';', '；', ' ', '\t', '\r', '\n',
];

/// Mirrors `api/process.py::sign_succeeded`.
pub fn sign_succeeded(result: Option<&str>) -> bool {
    let text = result.unwrap_or("").trim().to_lowercase();
    let cleaned = text.trim_matches(SIGN_TEXT_PUNCT);
    SIGN_DONE_TEXTS.contains(&cleaned)
}

/// Mirrors `api/process.py::sec2time`.
pub fn sec2time(seconds: i64) -> String {
    let hours = seconds / 3600;
    let minutes = (seconds % 3600) / 60;
    let secs = seconds % 60;
    if hours > 0 {
        format!("{hours}:{minutes:02}:{secs:02}")
    } else if seconds > 0 {
        format!("{minutes:02}:{secs:02}")
    } else {
        "--:--".to_string()
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PendingSignActivity {
    #[serde(rename = "activeId")]
    pub active_id: Value,
    pub name: String,
}

fn value_as_type_str(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => "None".to_string(),
        Some(Value::String(s)) => s.clone(),
        Some(Value::Number(n)) => n.to_string(),
        Some(Value::Bool(b)) => {
            if *b {
                "True".to_string()
            } else {
                "False".to_string()
            }
        }
        Some(other) => other.to_string(),
    }
}

fn is_truthy_active_id(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_i64().map(|x| x != 0).unwrap_or(true),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(m)) => !m.is_empty(),
    }
}

/// Mirrors `api/process.py::pending_sign_activities`.
pub fn pending_sign_activities(activities: &[Value]) -> Vec<PendingSignActivity> {
    let mut pending = Vec::new();
    for item in activities {
        let obj = match item.as_object() {
            Some(m) => m,
            None => continue,
        };
        let active_type = value_as_type_str(obj.get("activeType"));
        if active_type != "2" && active_type != "sign" {
            continue;
        }
        // ActivityStatus.ACTIVE == 1
        let is_active = obj
            .get("status")
            .and_then(|v| v.as_i64())
            .map(|x| x == 1)
            .unwrap_or(false);
        if !is_active {
            continue;
        }
        let active_id_val = obj.get("activeId");
        if !is_truthy_active_id(active_id_val) {
            continue;
        }
        let name = obj
            .get("name")
            .and_then(|v| v.as_str())
            .unwrap_or("签到")
            .to_string();
        pending.push(PendingSignActivity {
            active_id: active_id_val.cloned().unwrap_or(Value::Null),
            name,
        });
    }
    pending
}
