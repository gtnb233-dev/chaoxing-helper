use std::cmp::{Ordering, Reverse};
use std::collections::BinaryHeap;
use std::sync::{Arc, Condvar, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use crate::error::{CxError, CxResult};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ChapterResult {
    Success,
    Error,
    NotOpen,
    Pending,
}

#[derive(Debug, Clone)]
pub struct ChapterTask<P, C> {
    pub index: usize,
    pub point: P,
    pub course: C,
    pub result: ChapterResult,
    pub tries: usize,
}

impl<P, C> PartialEq for ChapterTask<P, C> {
    fn eq(&self, other: &Self) -> bool {
        self.index == other.index
    }
}

impl<P, C> Eq for ChapterTask<P, C> {}

impl<P, C> PartialOrd for ChapterTask<P, C> {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl<P, C> Ord for ChapterTask<P, C> {
    fn cmp(&self, other: &Self) -> Ordering {
        self.index.cmp(&other.index)
    }
}

#[derive(Clone, Default)]
pub struct CancelToken {
    inner: Arc<(Mutex<bool>, Condvar)>,
}

impl CancelToken {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn cancel(&self) {
        let (lock, cvar) = &*self.inner;
        let mut stopped = lock.lock().unwrap();
        *stopped = true;
        cvar.notify_all();
    }

    pub fn is_cancelled(&self) -> bool {
        let (lock, _) = &*self.inner;
        *lock.lock().unwrap()
    }

    /// Mirrors `api/scheduler.py::wait_or_cancel`.
    pub fn wait_or_cancel(&self, duration: Duration) -> CxResult<()> {
        let (lock, cvar) = &*self.inner;
        let stopped = lock.lock().unwrap();
        if *stopped {
            return Err(CxError::TaskCancelled);
        }
        if duration.is_zero() {
            return Ok(());
        }
        let (guard, _) = cvar.wait_timeout(stopped, duration).unwrap();
        if *guard {
            Err(CxError::TaskCancelled)
        } else {
            Ok(())
        }
    }
}

pub fn validate_concurrency(jobs: usize, interval_sec: f64) -> CxResult<()> {
    if jobs < 1 {
        return Err(CxError::ConfigError("jobs 必须为正整数".to_string()));
    }
    if !interval_sec.is_finite() || interval_sec < 0.0 || interval_sec > 4_294_967.0 {
        return Err(CxError::ConfigError("retry_interval 超出有效范围".to_string()));
    }
    Ok(())
}

struct QueueState<P, C> {
    ready: BinaryHeap<Reverse<ChapterTask<P, C>>>,
    retries: BinaryHeap<Reverse<ChapterTask<P, C>>>,
    next_retry: Option<Instant>,
    in_flight: usize,
    fatal_error: Option<CxError>,
}

/// Concurrent min-heap task runner mirroring `api/scheduler.py::run_tasks`.
///
/// Semantics preserved:
/// - Tasks execute in ascending `index` priority order.
/// - First retry is immediately eligible; subsequent retries follow global `retry_interval`.
/// - Any worker returning `Err(e)` (other than `TaskCancelled`) sets `cancel` so peer threads wake up promptly.
pub fn run_tasks<P, C, F>(
    tasks: Vec<ChapterTask<P, C>>,
    jobs: usize,
    retry_interval: Duration,
    cancel: CancelToken,
    attempt: F,
) -> CxResult<Vec<ChapterTask<P, C>>>
where
    P: Send + 'static,
    C: Send + 'static,
    F: Fn(&mut ChapterTask<P, C>, &CancelToken) -> CxResult<bool> + Send + Sync + 'static,
{
    if tasks.is_empty() {
        return Ok(Vec::new());
    }
    validate_concurrency(jobs, retry_interval.as_secs_f64())?;

    let worker_count = jobs.min(tasks.len());
    let mut ready = BinaryHeap::with_capacity(tasks.len());
    for t in tasks {
        ready.push(Reverse(t));
    }

    let state = Arc::new((
        Mutex::new(QueueState {
            ready,
            retries: BinaryHeap::new(),
            next_retry: None,
            in_flight: 0,
            fatal_error: None,
        }),
        Condvar::new(),
    ));
    let completed = Arc::new(Mutex::new(Vec::new()));
    let attempt = Arc::new(attempt);

    let mut handles = Vec::with_capacity(worker_count);
    for _ in 0..worker_count {
        let state = Arc::clone(&state);
        let completed = Arc::clone(&completed);
        let cancel = cancel.clone();
        let attempt = Arc::clone(&attempt);

        let handle = thread::spawn(move || loop {
            let mut task = {
                let (lock, cvar) = &*state;
                let mut st = lock.lock().unwrap();
                loop {
                    if cancel.is_cancelled() || st.fatal_error.is_some() {
                        return;
                    }
                    let now = Instant::now();
                    let retry_due = match st.next_retry {
                        None => true,
                        Some(t) => now >= t,
                    };
                    if !st.retries.is_empty() && retry_due {
                        if let Some(Reverse(rt)) = st.retries.pop() {
                            st.ready.push(Reverse(rt));
                            st.next_retry = Some(now + retry_interval);
                        }
                    }
                    if let Some(Reverse(next_task)) = st.ready.pop() {
                        st.in_flight += 1;
                        break next_task;
                    }
                    if !st.retries.is_empty() {
                        let wait_dur = st
                            .next_retry
                            .map(|t| t.saturating_duration_since(now))
                            .unwrap_or_else(|| Duration::from_millis(10));
                        let (guard, _) = cvar.wait_timeout(st, wait_dur).unwrap();
                        st = guard;
                        continue;
                    }
                    if st.in_flight == 0 {
                        return;
                    }
                    let (guard, _) = cvar
                        .wait_timeout(st, Duration::from_millis(25))
                        .unwrap();
                    st = guard;
                }
            };

            let res = attempt(&mut task, &cancel);
            let (lock, cvar) = &*state;
            let mut st = lock.lock().unwrap();
            st.in_flight = st.in_flight.saturating_sub(1);
            match res {
                Ok(true) => {
                    st.retries.push(Reverse(task));
                    cvar.notify_all();
                }
                Ok(false) => {
                    completed.lock().unwrap().push(task);
                    cvar.notify_all();
                }
                Err(CxError::TaskCancelled) => {
                    cvar.notify_all();
                    return;
                }
                Err(err) => {
                    if st.fatal_error.is_none() {
                        st.fatal_error = Some(err);
                    }
                    cancel.cancel();
                    cvar.notify_all();
                    return;
                }
            }
        });
        handles.push(handle);
    }

    for h in handles {
        let _ = h.join();
    }

    let (lock, _) = &*state;
    let mut st = lock.lock().unwrap();
    if let Some(err) = st.fatal_error.take() {
        return Err(err);
    }
    let mut done = Arc::try_unwrap(completed)
        .ok()
        .map(|m| m.into_inner().unwrap())
        .unwrap_or_default();
    done.sort_by_key(|t| t.index);
    Ok(done)
}
