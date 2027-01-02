use std::collections::HashSet;
use std::sync::Arc;
use std::time::Duration;

use rand::Rng;
use serde_json::{Map, Value};

use crate::base::{Chaoxing, StudyResult};
use crate::config::CommonConfig;
use crate::decode::{CourseInfo, CoursePointItem, CoursePointList};
use crate::error::{CxError, CxResult};
use crate::live::{Live, LiveProcessor};
use crate::logger::logger;
use crate::progress::{exit_code, parse_progress, Progress, Status};
use crate::scheduler::{run_tasks, ChapterResult, ChapterTask};

/// Deduplicates courses by `(courseId, clazzId)` preserving order.
pub fn dedupe_courses(courses: Vec<CourseInfo>) -> Vec<CourseInfo> {
    let mut seen = HashSet::new();
    let mut out = Vec::with_capacity(courses.len());
    for c in courses {
        let key = (c.course_id.clone(), c.clazz_id.clone());
        if seen.insert(key) {
            out.push(c);
        }
    }
    out
}

pub fn format_course_list(courses: &[CourseInfo]) -> String {
    courses
        .iter()
        .map(|c| {
            format!(
                "  ID: {} 班级ID: {} 课程名: {}",
                c.course_id, c.clazz_id, c.title
            )
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// Mirrors `main.py::filter_courses` (strict `all`/`*` standalone rule + explicit error on unmatched IDs).
pub fn filter_courses(
    all_courses: Vec<CourseInfo>,
    course_list: Option<&[String]>,
) -> CxResult<Vec<CourseInfo>> {
    let clean: Vec<String> = course_list
        .unwrap_or(&[])
        .iter()
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect();
    if clean.is_empty() {
        return Err(CxError::InputFormatError(format!(
            "未指定要学习的课程。请填写课程ID, 或使用 course_list = all 学习全部课程。\n{}",
            format_course_list(&all_courses)
        )));
    }
    if clean.iter().any(|x| x == "all" || x == "*") {
        if clean.len() > 1 {
            return Err(CxError::InputFormatError(format!(
                "all / * 表示全部课程, 不能和课程ID混写: {}",
                clean.join(", ")
            )));
        }
        logger().info("已显式指定学习全部课程");
        return Ok(dedupe_courses(all_courses));
    }

    let wanted: HashSet<&str> = clean.iter().map(String::as_str).collect();
    let filtered = dedupe_courses(
        all_courses
            .iter()
            .filter(|c| wanted.contains(c.course_id.as_str()))
            .cloned()
            .collect(),
    );
    let matched: HashSet<&str> = filtered.iter().map(|c| c.course_id.as_str()).collect();
    let unmatched: Vec<&str> = clean
        .iter()
        .map(String::as_str)
        .filter(|id| !matched.contains(id))
        .collect();
    if !unmatched.is_empty() {
        return Err(CxError::InputFormatError(format!(
            "课程ID {} 不在当前账号的课程列表中（course_list 只接受 courseId, 课程名无效）, 本次未启动任何刷课任务。可用课程如下:\n{}",
            unmatched.join(", "),
            format_course_list(&all_courses)
        )));
    }
    Ok(filtered)
}

pub fn format_time(num: f64) -> String {
    let total = num.round() as i64;
    let sec = total % 60;
    let mins = (total % 3600) / 60;
    let hrs = total / 3600;
    if hrs > 0 {
        format!("{hrs:02}:{mins:02}:{sec:02}")
    } else {
        format!("{mins:02}:{sec:02}")
    }
}

pub fn course_progress_typed<'a>(
    courses: &'a [CourseInfo],
    records: &Map<String, Value>,
) -> Vec<(&'a CourseInfo, Progress)> {
    courses
        .iter()
        .map(|c| (c, parse_progress(records.get(&c.clazz_id))))
        .collect()
}

pub fn format_status_lines(rows: &[(&CourseInfo, Progress)]) -> Vec<String> {
    let mut lines = Vec::with_capacity(rows.len() + 1);
    for (course, progress) in rows {
        let flag = match progress.status {
            Status::Completed => "OK",
            Status::Unknown => "UNKNOWN",
            Status::NoTasks => "EMPTY",
            _ => "PENDING",
        };
        let bar_w = 20usize;
        let bar = if progress.total > 0 && progress.status != Status::Unknown {
            let filled = ((progress.done * bar_w as u64) / progress.total).min(bar_w as u64) as usize;
            format!("[{}{}]", "#".repeat(filled), "-".repeat(bar_w - filled))
        } else if progress.status == Status::Unknown {
            format!("[{}]", "?".repeat(bar_w))
        } else {
            format!("[{}]", "-".repeat(bar_w))
        };
        lines.push(format!(
            "{flag:<7} {bar} {} {}: {}",
            course.course_id,
            course.title,
            progress.describe()
        ));
    }
    let code = exit_code(rows);
    if code == 2 {
        lines.push("TOTAL 未能核实全部课程进度".to_string());
    } else {
        let sum_done: u64 = rows.iter().map(|(_, p)| p.done).sum();
        let sum_total: u64 = rows.iter().map(|(_, p)| p.total).sum();
        lines.push(format!("TOTAL {sum_done}/{sum_total}"));
    }
    lines
}

/// Processes a single task point mirroring `main.py::process_job`.
pub fn process_job(
    cx: &Chaoxing,
    course: &CourseInfo,
    job: &mut Value,
    job_info: &Map<String, Value>,
    speed: f64,
) -> CxResult<StudyResult> {
    let jtype = job.get("type").and_then(Value::as_str).unwrap_or("");
    match jtype {
        "video" => {
            let mut res = cx.study_video(course, job, job_info, speed, "Video")?;
            if res == StudyResult::Timeout {
                return Ok(res);
            }
            if res.is_failure() {
                logger().warning("当前任务非视频任务, 正在尝试音频任务解码");
                res = cx.study_video(course, job, job_info, speed, "Audio")?;
            }
            if res.is_failure() {
                logger().warning(&format!(
                    "出现异常任务 -> 任务章节: {} 任务ID: {}, 已跳过",
                    course.title,
                    job.get("jobid").and_then(Value::as_str).unwrap_or("")
                ));
            }
            Ok(res)
        }
        "document" => cx.study_document(course, job),
        "workid" => cx.study_work(course, job, job_info),
        "read" => cx.study_read(course, job, job_info),
        "live" => {
            let uid = cx.get_uid().unwrap_or_default();
            let kid = job_info
                .get("knowledgeid")
                .map(|v| match v {
                    Value::String(s) => s.clone(),
                    other => other.to_string(),
                })
                .unwrap_or_default();
            let live = Live::new(
                &cx.session,
                &cx.endpoints.mooc1_base,
                &cx.endpoints.zhibo_base,
                job.clone(),
                uid,
                course.clazz_id.clone(),
                kid,
                course.course_id.clone(),
            );
            Ok(
                if LiveProcessor::run_live(&live, speed, cx.opts.timing_scale, &cx.cancel) {
                    StudyResult::Success
                } else {
                    StudyResult::Error
                },
            )
        }
        other => {
            logger().error(&format!("未知任务类型: {other}"));
            Ok(StudyResult::Error)
        }
    }
}

/// Processes a single chapter with up to 5 intra-chapter dynamic unlock rounds (`main.py::process_chapter`).
pub fn process_chapter(
    cx: &Chaoxing,
    course: &CourseInfo,
    point: &CoursePointItem,
    speed: f64,
) -> CxResult<ChapterResult> {
    logger().info(&format!("当前章节: {}", point.title));
    cx.rate_limiter
        .limit_rate(true, 0.0, 0.2, cx.opts.timing_scale, &cx.cancel)?;

    let mut processed_keys: HashSet<(String, String, String)> = HashSet::new();
    let mut failed = false;

    for round_idx in 0..5usize {
        let (jobs, job_info) = match cx.get_job_list(course, point) {
            Ok(pair) => pair,
            Err(CxError::TaskCancelled) => return Err(CxError::TaskCancelled),
            Err(CxError::BrowserStudyStopped(m)) => return Err(CxError::BrowserStudyStopped(m)),
            Err(_) => {
                logger().error(&format!("读取章节失败: {}", point.title));
                return Ok(ChapterResult::Error);
            }
        };

        if job_info
            .get("notOpen")
            .and_then(Value::as_bool)
            .unwrap_or(false)
        {
            return Ok(if round_idx == 0 {
                ChapterResult::NotOpen
            } else if failed {
                ChapterResult::Error
            } else {
                ChapterResult::Success
            });
        }

        if round_idx == 0 && point.has_finished && jobs.is_empty() {
            logger().info(&format!("章节：{} 已完成所有任务点", point.title));
            return Ok(ChapterResult::Success);
        }

        let mut fresh_jobs: Vec<((String, String, String), Value)> = Vec::new();
        for job in jobs {
            let jkey = (
                job.get("type")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
                job.get("jobid")
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
                job.get("objectid")
                    .or_else(|| job.get("id"))
                    .and_then(Value::as_str)
                    .unwrap_or("")
                    .to_string(),
            );
            if !processed_keys.contains(&jkey) {
                fresh_jobs.push((jkey, job));
            }
        }
        if fresh_jobs.is_empty() {
            break;
        }
        if round_idx > 0 {
            logger().info(&format!(
                "[顺序解锁] 章节《{}》前置完成后新解锁 {} 个任务点，继续顺序完成",
                point.title,
                fresh_jobs.len()
            ));
        }

        let mut round_succeeded = 0usize;
        let has_video_or_work = fresh_jobs
            .iter()
            .any(|(k, _)| k.0 == "video" || k.0 == "workid");
        for (jkey, mut job) in fresh_jobs {
            cx.cancel.wait_or_cancel(Duration::ZERO)?;
            processed_keys.insert(jkey);
            match process_job(cx, course, &mut job, &job_info, speed) {
                Ok(res) => {
                    if res.is_failure() {
                        failed = true;
                    } else {
                        round_succeeded += 1;
                    }
                }
                Err(CxError::TaskCancelled) => return Err(CxError::TaskCancelled),
                Err(CxError::BrowserStudyStopped(m)) => return Err(CxError::BrowserStudyStopped(m)),
                Err(e) => {
                    logger().error(&format!("任务点执行异常 ({}): {e}", point.title));
                    failed = true;
                }
            }
        }

        if failed || round_succeeded == 0 || !has_video_or_work {
            break;
        }
    }

    Ok(if failed {
        ChapterResult::Error
    } else {
        ChapterResult::Success
    })
}

pub fn is_course_sequential_locked(points_data: &CoursePointList) -> (bool, usize) {
    let locked_cnt = points_data.points.iter().filter(|p| p.need_unlock).count();
    (points_data.has_locked || locked_cnt > 0, locked_cnt)
}

pub fn run_sequential_unlock_course(
    cx: &Chaoxing,
    course: &CourseInfo,
    points: &[CoursePointItem],
    cfg: &CommonConfig,
) -> CxResult<bool> {
    let total_pts = points.len();
    let speed = cfg.speed.clamp(1.0, 2.0);
    let retry_interval = cfg.retry_interval.max(0.0);
    let notopen_action = cfg.notopen_action.as_str();
    let mut all_ok = true;
    let mut prev_made_progress = false;

    for (idx, point) in points.iter().enumerate() {
        cx.cancel.wait_or_cancel(Duration::ZERO)?;
        let locked_tag = if point.need_unlock {
            " [需前置解锁]"
        } else {
            ""
        };
        logger().info(&format!(
            "[顺序解锁 {}/{}] 《{}》 -> {}{}",
            idx + 1,
            total_pts,
            course.title,
            point.title,
            locked_tag
        ));

        let mut res = process_chapter(cx, course, point, speed)?;
        let mut tries = 0usize;
        while res == ChapterResult::NotOpen && tries < 3 {
            if !prev_made_progress && notopen_action == "continue" && !point.need_unlock {
                break;
            }
            tries += 1;
            let wait_sec =
                (retry_interval * tries as f64).clamp(0.2, 3.0) * cx.opts.timing_scale.max(0.0);
            cx.cancel.wait_or_cancel(Duration::from_secs_f64(wait_sec))?;
            let _ = cx.get_course_point(&course.course_id, &course.clazz_id, &course.cpi);
            res = process_chapter(cx, course, point, speed)?;
        }

        match res {
            ChapterResult::Success => {
                prev_made_progress = true;
            }
            ChapterResult::NotOpen => {
                if notopen_action != "continue" {
                    logger().error(&format!(
                        "[顺序解锁 {}/{}] 章节未解锁: {}",
                        idx + 1,
                        total_pts,
                        point.title
                    ));
                    all_ok = false;
                }
            }
            ChapterResult::Error | ChapterResult::Pending => {
                let mut err_tries = 1usize;
                while res == ChapterResult::Error && err_tries < 5 {
                    logger().warning(&format!(
                        "重试任务 {} - {} ({}/5)",
                        course.title, point.title, err_tries
                    ));
                    if retry_interval > 0.0 && cx.opts.timing_scale > 0.0 {
                        cx.cancel.wait_or_cancel(Duration::from_secs_f64(
                            retry_interval * cx.opts.timing_scale,
                        ))?;
                    }
                    res = process_chapter(cx, course, point, speed)?;
                    err_tries += 1;
                }
                if res == ChapterResult::Success {
                    prev_made_progress = true;
                } else {
                    all_ok = false;
                }
            }
        }
    }
    Ok(all_ok)
}

/// Strictly single-course serial Plan A processor with automatic sequential-unlock fallback.
pub fn process_courses(
    cx: Arc<Chaoxing>,
    courses: &[CourseInfo],
    cfg: &CommonConfig,
) -> CxResult<bool> {
    if courses.is_empty() {
        return Ok(true);
    }
    let switch_delay = cfg.course_switch_delay.max(0.0);
    let auto_unlock = cfg.auto_sequential_unlock;
    let speed = cfg.speed.clamp(1.0, 2.0);
    let mut all_ok = true;
    let total = courses.len();

    for (idx, course) in courses.iter().enumerate() {
        logger().info(&format!(
            "正在单课串行学习 ({}/{}): {}",
            idx + 1,
            total,
            course.title
        ));
        let points = cx.get_course_point(&course.course_id, &course.clazz_id, &course.cpi)?;
        let (has_locked, locked_cnt) = is_course_sequential_locked(&points);

        if !points.points.is_empty() && auto_unlock && has_locked {
            logger().info(&format!(
                "[顺序解锁] 自动识别到课程《{}》存在前置解锁栏（{} 个待解锁章节），已自动切换为逐节顺序解锁模式（jobs=1）",
                course.title, locked_cnt
            ));
            if !run_sequential_unlock_course(&cx, course, &points.points, cfg)? {
                all_ok = false;
            }
        } else if !points.points.is_empty() {
            let tasks: Vec<ChapterTask<CoursePointItem, CourseInfo>> = points
                .points
                .iter()
                .enumerate()
                .map(|(i, pt)| ChapterTask {
                    index: i,
                    point: pt.clone(),
                    course: course.clone(),
                    result: ChapterResult::Pending,
                    tries: 0,
                })
                .collect();
            let notopen_action = cfg.notopen_action.clone();
            let retry_interval = Duration::from_secs_f64(
                (cfg.retry_interval.max(0.0)) * cx.opts.timing_scale.max(0.0),
            );
            let cx_worker = Arc::clone(&cx);
            let done_tasks = run_tasks(
                tasks,
                cfg.jobs.max(1),
                retry_interval,
                cx.cancel.clone(),
                move |task, _cancel| {
                    let r = process_chapter(&cx_worker, &task.course, &task.point, speed)?;
                    task.result = r;
                    if r == ChapterResult::Success {
                        return Ok(false);
                    }
                    if r == ChapterResult::NotOpen && notopen_action == "continue" {
                        return Ok(false);
                    }
                    if matches!(r, ChapterResult::NotOpen | ChapterResult::Error) {
                        task.tries += 1;
                        if task.tries < 5 {
                            return Ok(true);
                        }
                    }
                    Ok(false)
                },
            )?;

            if done_tasks.iter().any(|t| t.result == ChapterResult::Error) {
                all_ok = false;
            }
            let not_open_pts: Vec<CoursePointItem> = done_tasks
                .iter()
                .filter(|t| t.result == ChapterResult::NotOpen)
                .map(|t| t.point.clone())
                .collect();
            let any_succeeded = done_tasks.iter().any(|t| t.result == ChapterResult::Success);
            if auto_unlock && !not_open_pts.is_empty() && any_succeeded && cfg.jobs > 1 {
                logger().info(&format!(
                    "[顺序解锁] 运行时检测到课程《{}》有 {} 个章节因前置锁返回未开放，自动切换顺序解锁按序复核",
                    course.title,
                    not_open_pts.len()
                ));
                if !run_sequential_unlock_course(&cx, course, &not_open_pts, cfg)? {
                    all_ok = false;
                }
            } else if !not_open_pts.is_empty() && cfg.notopen_action != "continue" {
                all_ok = false;
            }
        }

        if idx + 1 < total && switch_delay > 0.0 && cx.opts.timing_scale > 0.0 {
            let pause = rand::thread_rng().gen_range((switch_delay * 0.7)..=(switch_delay * 1.3))
                * cx.opts.timing_scale;
            cx.cancel.wait_or_cancel(Duration::from_secs_f64(pause))?;
        }
    }
    Ok(all_ok)
}

/// Full study pipeline with `skip_completed_courses`, `remedy_rounds` stagnation guard,
/// and strict `progress_code != 0` safety gate blocking post-study actions (`main.py::main`).
pub fn run_study_pipeline(
    cx: Arc<Chaoxing>,
    course_task: &[CourseInfo],
    cfg: &CommonConfig,
) -> CxResult<i32> {
    if cfg.auto_sign {
        logger().info("已开启自动签到, 开始检查签到活动...");
        for c in course_task {
            cx.sign_in_course(c);
        }
    }

    let mut learning_courses: Vec<CourseInfo> = course_task.to_vec();
    if cfg.skip_completed_courses && !learning_courses.is_empty() {
        let pre_records = cx.get_platform_job_progress(&learning_courses)?;
        let pre_rows = course_progress_typed(&learning_courses, &pre_records);
        if exit_code(&pre_rows) == 2 {
            logger().error("预检课程进度不完整，已停止");
            return Ok(2);
        }
        learning_courses = pre_rows
            .into_iter()
            .filter_map(|(c, p)| {
                if p.status == Status::Completed {
                    logger().info(&format!(
                        "课程《{}》平台任务点已 100% 完成，跳过刷课: {}",
                        c.title,
                        p.describe()
                    ));
                    None
                } else {
                    Some(c.clone())
                }
            })
            .collect();
    }

    let mut chapters_ok = if learning_courses.is_empty() {
        true
    } else {
        process_courses(Arc::clone(&cx), &learning_courses, cfg)?
    };

    let remedy_rounds = cfg.remedy_rounds.clamp(0, 5) as usize;
    let mut records = cx.get_platform_job_progress(course_task).unwrap_or_default();
    let mut last_sig: Option<Vec<(String, Status, u64, u64)>> = None;

    for round in 1..=remedy_rounds {
        let rows = course_progress_typed(course_task, &records);
        if chapters_ok && exit_code(&rows) == 0 {
            break;
        }
        if !chapters_ok || exit_code(&rows) == 2 {
            break;
        }
        let learn_keys: HashSet<(String, String)> = learning_courses
            .iter()
            .map(|c| (c.course_id.clone(), c.clazz_id.clone()))
            .collect();
        let need: Vec<CourseInfo> = rows
            .iter()
            .filter(|(c, p)| {
                matches!(p.status, Status::InProgress | Status::NotStarted)
                    && learn_keys.contains(&(c.course_id.clone(), c.clazz_id.clone()))
            })
            .map(|(c, _)| (*c).clone())
            .collect();
        if need.is_empty() {
            break;
        }
        let sig: Vec<(String, Status, u64, u64)> = rows
            .iter()
            .map(|(c, p)| (c.clazz_id.clone(), p.status, p.done, p.total))
            .collect();
        if last_sig.as_ref() == Some(&sig) {
            logger().warning("自动补漏后平台进度没有变化，停止重试，请检查未完成任务点。");
            break;
        }
        logger().warning(&format!(
            "检测到未完成内容，开始第 {}/{} 轮自动补漏",
            round, remedy_rounds
        ));
        chapters_ok = process_courses(Arc::clone(&cx), &need, cfg)?;
        records = cx.get_platform_job_progress(course_task).unwrap_or_default();
        last_sig = Some(sig);
    }

    let final_rows = course_progress_typed(course_task, &records);
    let mut progress_code = exit_code(&final_rows);
    if !chapters_ok {
        logger().error("部分章节处理失败，未确认全部完成");
        progress_code = 2;
    } else if progress_code == 0 {
        logger().info("所有课程学习任务已完成（平台任务点已核对 100%）");
    } else if progress_code == 1 {
        logger().warning("存在未完成或暂无任务的课程，未确认全部完成。");
    } else {
        logger().warning("未能核实全部课程进度，请稍后重新查询。");
    }

    // Strict safety gate: never run post-study learning count or exams if incomplete/unknown
    if progress_code != 0 {
        return Ok(progress_code);
    }

    if cfg.add_learning_count {
        for c in course_task {
            if !cx.increase_learning_count_for_course(c, cfg.target_count)? {
                return Ok(2);
            }
        }
    }

    Ok(0)
}
