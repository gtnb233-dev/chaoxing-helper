use std::time::{Duration, SystemTime, UNIX_EPOCH};

use rand::Rng;
use reqwest::header::REFERER;
use serde_json::Value;

use crate::cookies::SessionManager;
use crate::logger::logger;
use crate::scheduler::CancelToken;

const LIVE_REFERER: &str =
    "https://mooc1.chaoxing.com/ananas/modules/live/index.html?v=2025-0725-1842";

fn now_ms() -> u128 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_millis())
        .unwrap_or(0)
}

fn val_to_str(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) => String::new(),
        Some(Value::String(s)) => s.clone(),
        Some(other) => other.to_string(),
    }
}

fn val_to_f64(v: Option<&Value>) -> f64 {
    match v {
        Some(Value::Number(n)) => n.as_f64().unwrap_or(0.0),
        Some(Value::String(s)) => s.trim().parse::<f64>().unwrap_or(0.0),
        _ => 0.0,
    }
}

/// Live stream heartbeat & status checker mirroring `api/live.py::Live`.
pub struct Live<'a> {
    session: &'a SessionManager,
    mooc1_base: String,
    zhibo_base: String,
    pub attachment: Value,
    pub userid: String,
    pub clazz_id: String,
    pub knowledge_id: String,
    pub course_id: String,
    pub name: String,
}

impl<'a> Live<'a> {
    #[allow(clippy::too_many_arguments)]
    pub fn new(
        session: &'a SessionManager,
        mooc1_base: &str,
        zhibo_base: &str,
        attachment: Value,
        userid: String,
        clazz_id: String,
        knowledge_id: String,
        course_id: String,
    ) -> Self {
        let name = attachment
            .get("property")
            .and_then(|p| p.get("title"))
            .and_then(Value::as_str)
            .unwrap_or("未知直播")
            .to_string();
        Self {
            session,
            mooc1_base: mooc1_base.trim_end_matches('/').to_string(),
            zhibo_base: zhibo_base.trim_end_matches('/').to_string(),
            attachment,
            userid,
            clazz_id,
            knowledge_id,
            course_id,
            name,
        }
    }

    pub fn do_finish(&self) -> bool {
        let prop = self.attachment.get("property");
        let stream_name = val_to_str(prop.and_then(|p| p.get("streamName")));
        let vdoid = val_to_str(prop.and_then(|p| p.get("vdoid")));
        if stream_name.is_empty() || vdoid.is_empty() || self.userid.is_empty() {
            logger().error("缺少直播必要参数，无法提交时长");
            return false;
        }
        let url = format!(
            "{}/saveTimePc?streamName={}&vdoid={}&userId={}&isStart=0&t={}&courseId={}",
            self.zhibo_base,
            stream_name,
            vdoid,
            self.userid,
            now_ms(),
            self.course_id
        );
        let Ok(client) = self.session.get_client_for_url(&url) else {
            return false;
        };
        let Ok(resp) = client
            .get(&url)
            .header(REFERER, LIVE_REFERER)
            .timeout(Duration::from_secs(10))
            .send()
        else {
            return false;
        };
        if !resp.status().is_success() {
            return false;
        }
        let Ok(raw) = resp.text() else {
            return false;
        };
        let text = raw.trim();
        if text == "@success" {
            return true;
        }
        let Ok(Value::Object(data)) = serde_json::from_str::<Value>(text) else {
            return false;
        };
        if data.get("result").and_then(Value::as_i64) == Some(1)
            || data.get("legacy").and_then(Value::as_str) == Some("@success")
        {
            return true;
        }
        if data
            .get("data")
            .and_then(|d| d.get("accepted"))
            .and_then(Value::as_bool)
            == Some(true)
        {
            return true;
        }
        match data.get("status") {
            Some(Value::Bool(true)) => true,
            Some(Value::String(s)) => {
                matches!(s.to_ascii_lowercase().as_str(), "true" | "success" | "1")
            }
            Some(Value::Number(n)) => n.as_i64() == Some(1),
            _ => false,
        }
    }

    pub fn get_status(&self) -> Option<Value> {
        let prop = self.attachment.get("property");
        let live_id = val_to_str(prop.and_then(|p| p.get("liveId")));
        let jobid = val_to_str(prop.and_then(|p| p.get("_jobid")));
        if live_id.is_empty()
            || self.userid.is_empty()
            || self.clazz_id.is_empty()
            || self.knowledge_id.is_empty()
        {
            logger().error("缺少直播状态查询必要参数");
            return None;
        }
        let url = format!(
            "{}/ananas/live/liveinfo?liveid={}&userid={}&clazzid={}&knowledgeid={}&courseid={}&jobid={}&ut=s",
            self.mooc1_base,
            live_id,
            self.userid,
            self.clazz_id,
            self.knowledge_id,
            self.course_id,
            jobid
        );
        let client = self.session.get_client_for_url(&url).ok()?;
        let resp = client
            .get(&url)
            .header(REFERER, LIVE_REFERER)
            .timeout(Duration::from_secs(10))
            .send()
            .ok()?;
        if !resp.status().is_success() {
            return None;
        }
        resp.json::<Value>().ok()
    }
}

pub struct LiveProcessor;

impl LiveProcessor {
    pub fn is_finished(live: &Live<'_>) -> (bool, Option<Value>) {
        let Some(status) = live.get_status() else {
            return (false, None);
        };
        let Some(data) = status.get("temp").and_then(|t| t.get("data")) else {
            return (false, Some(status));
        };
        let percent = val_to_f64(data.get("percentValue"));
        let time_long = val_to_f64(data.get("timeLong"));
        let duration = val_to_f64(data.get("duration"));
        if percent >= 100.0 || (duration > 0.0 && time_long >= duration * 1000.0) {
            return (true, Some(status));
        }
        (false, Some(status))
    }

    pub fn run_live(live: &Live<'_>, speed: f64, sleep_scale: f64, cancel: &CancelToken) -> bool {
        let Some(live_status) = live.get_status() else {
            logger().error("直播状态获取失败，无法继续");
            return false;
        };
        let data = live_status
            .get("temp")
            .and_then(|t| t.get("data"))
            .cloned()
            .unwrap_or(Value::Null);
        let mut duration = val_to_f64(data.get("duration"));
        let time_long_sec = val_to_f64(data.get("timeLong")) / 1000.0;
        let percent = val_to_f64(data.get("percentValue"));
        if percent >= 100.0 || (duration > 0.0 && time_long_sec >= duration) {
            logger().info(&format!("直播'{}'已完成，跳过重复刷取", live.name));
            return true;
        }
        if duration <= 0.0 {
            logger().warning("无法获取直播总时长，默认按30分钟处理");
            duration = 30.0 * 60.0;
        }
        let remaining_sec = (duration - time_long_sec.max(0.0)).max(60.0);
        let total_minutes = ((remaining_sec as i64) + 59) / 60;
        logger().info(&format!(
            "开始刷取直播'{}'，剩余约 {} 分钟（总时长 {} 分钟，按真实时间累计，speed={} 不生效）",
            live.name,
            total_minutes,
            (duration as i64) / 60,
            speed
        ));

        for i in 0..total_minutes {
            if cancel.wait_or_cancel(Duration::ZERO).is_err() {
                return false;
            }
            logger().info(&format!(
                "直播'{}'已推进 {}/{} 分钟",
                live.name,
                i + 1,
                total_minutes
            ));
            if !live.do_finish() {
                logger().warning(&format!("第 {} 分钟时长提交失败，将重试", i + 1));
                if cancel
                    .wait_or_cancel(Duration::from_secs_f64(5.0 * sleep_scale.max(0.0)))
                    .is_err()
                {
                    return false;
                }
                if !live.do_finish() {
                    logger().error("直播任务重试失败");
                    return false;
                }
            }
            let (finished, _) = Self::is_finished(live);
            if finished {
                logger().info(&format!("直播'{}'观看时长已达要求，任务完成", live.name));
                return true;
            }
            let wait_s = rand::thread_rng().gen_range(56.0..=63.0) * sleep_scale.max(0.0);
            if cancel.wait_or_cancel(Duration::from_secs_f64(wait_s)).is_err() {
                return false;
            }
        }

        let (finished, status) = Self::is_finished(live);
        if finished {
            logger().info(&format!("直播'{}'观看时长已达要求，任务完成", live.name));
            return true;
        }
        let sdata = status
            .as_ref()
            .and_then(|s| s.get("temp"))
            .and_then(|t| t.get("data"));
        if let Some(obj) = sdata.and_then(Value::as_object) {
            if obj.contains_key("percentValue") || obj.contains_key("timeLong") {
                logger().warning(&format!(
                    "直播'{}'本轮提交结束但服务端明确显示进度未满 100% ({:?}%)，返回未完成以待复查",
                    live.name,
                    obj.get("percentValue")
                ));
                return false;
            }
        }
        logger().warning(&format!(
            "直播'{}'全部时长已提交，服务端未返回进度明细，请稍后复查",
            live.name
        ));
        true
    }
}
