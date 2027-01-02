use serde_json::{Map, Value};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Status {
    Completed,
    InProgress,
    NotStarted,
    NoTasks,
    Unknown,
}

impl Status {
    pub fn as_code_name(&self) -> &'static str {
        match self {
            Status::Completed => "COMPLETED",
            Status::InProgress => "IN_PROGRESS",
            Status::NotStarted => "NOT_STARTED",
            Status::NoTasks => "NO_TASKS",
            Status::Unknown => "UNKNOWN",
        }
    }

    pub fn as_zh(&self) -> &'static str {
        match self {
            Status::Completed => "已完成",
            Status::InProgress => "学习中",
            Status::NotStarted => "未开始",
            Status::NoTasks => "暂无任务",
            Status::Unknown => "数据异常或未获取",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Progress {
    pub status: Status,
    pub done: u64,
    pub total: u64,
}

impl Progress {
    pub fn unknown() -> Self {
        Self {
            status: Status::Unknown,
            done: 0,
            total: 0,
        }
    }

    /// Mirrors `api/progress.py::Progress.describe` with integer truncation (never rounds 99.9% up to 100.0%).
    pub fn describe(&self) -> String {
        if self.status == Status::Unknown {
            return self.status.as_zh().to_string();
        }
        let mut counts = format!("{}/{}", self.done, self.total);
        if self.total > 0 {
            let tenths = (1000u128 * (self.done as u128)) / (self.total as u128);
            counts.push_str(&format!(" ({}.{}%)", tenths / 10, tenths % 10));
        }
        format!("{} {}", counts, self.status.as_zh())
    }
}

const MAX_COUNT: u64 = 1_000_000_000_000_000_000; // 10**18

fn parse_count(value: Option<&Value>) -> Option<u64> {
    let v = value?;
    match v {
        Value::Number(num) => {
            // Only exact non-negative integers strictly below 10^18; floats rejected.
            if num.is_f64() && num.as_u64().is_none() {
                return None;
            }
            let n = num.as_u64()?;
            if n < MAX_COUNT {
                Some(n)
            } else {
                None
            }
        }
        Value::String(s) => {
            // Python str.strip() also trims the four ASCII record separators.
            let trimmed = s.trim_matches(|c: char| c.is_whitespace() || matches!(c, '\u{1c}'..='\u{1f}'));
            if !trimmed.is_empty()
                && trimmed.len() <= 18
                && trimmed.bytes().all(|b| b.is_ascii_digit())
            {
                trimmed.parse::<u64>().ok()
            } else {
                None
            }
        }
        _ => None,
    }
}

/// Mirrors `api/progress.py::parse_progress`.
pub fn parse_progress(record: Option<&Value>) -> Progress {
    let obj = match record.and_then(Value::as_object) {
        Some(m) => m,
        None => return Progress::unknown(),
    };
    let done = match parse_count(obj.get("jobFinishCount")) {
        Some(v) => v,
        None => return Progress::unknown(),
    };
    let total = match parse_count(obj.get("jobCount")) {
        Some(v) => v,
        None => return Progress::unknown(),
    };
    if done > total {
        return Progress::unknown();
    }
    if total == 0 {
        return Progress {
            status: Status::NoTasks,
            done: 0,
            total: 0,
        };
    }
    if done == total {
        return Progress {
            status: Status::Completed,
            done,
            total,
        };
    }
    Progress {
        status: if done > 0 {
            Status::InProgress
        } else {
            Status::NotStarted
        },
        done,
        total,
    }
}

/// Mirrors `api/progress.py::course_progress`.
pub fn course_progress<'a>(
    courses: &'a [Value],
    records: Option<&Map<String, Value>>,
) -> Vec<(&'a Value, Progress)> {
    courses
        .iter()
        .map(|course| {
            let clazz_key = course
                .get("clazzId")
                .map(|v| match v {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                })
                .unwrap_or_default();
            let rec = records.and_then(|m| m.get(&clazz_key));
            (course, parse_progress(rec))
        })
        .collect()
}

/// Mirrors `api/progress.py::exit_code`.
pub fn exit_code<T>(rows: &[(T, Progress)]) -> i32 {
    if rows.is_empty() || rows.iter().any(|(_, p)| p.status == Status::Unknown) {
        return 2;
    }
    if rows.iter().all(|(_, p)| p.status == Status::Completed) {
        0
    } else {
        1
    }
}
