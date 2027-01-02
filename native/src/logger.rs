use std::env;
use std::fs::{self, OpenOptions};
use std::io::{self, IsTerminal, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock};

use chrono::Local;
use unicode_width::UnicodeWidthChar;

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum LogLevel {
    Debug = 10,
    Info = 20,
    Warn = 30,
    Error = 40,
}

impl LogLevel {
    fn tag(self) -> &'static str {
        match self {
            LogLevel::Debug => "DEBUG",
            LogLevel::Info => "INFO ",
            LogLevel::Warn => "WARN ",
            LogLevel::Error => "ERROR",
        }
    }
}

/// Character display width matching `api/logger.py::_display_width`:
/// combining marks -> 0, East Asian Wide/Fullwidth -> 2, everything else (including '…') -> 1.
pub fn char_display_width(ch: char) -> usize {
    match UnicodeWidthChar::width(ch) {
        Some(0) => 0,
        Some(2) => 2,
        Some(_) => 1,
        None => 1,
    }
}

/// Mirrors `api/logger.py::_display_width`.
pub fn display_width(text: &str) -> usize {
    text.chars().map(char_display_width).sum()
}

/// Mirrors `api/logger.py::_fit_terminal_width` with `ellipsis_cols = 2` safety margin.
pub fn fit_terminal_width(text: &str, max_cols: usize) -> String {
    if max_cols < 20 || display_width(text) <= max_cols {
        return text.to_string();
    }
    let ellipsis_cols = 2usize;
    if let Some(sep_idx) = text.find(" |") {
        if sep_idx > 0 {
            let left = &text[..sep_idx];
            let right = &text[sep_idx..];
            let right_w = display_width(right);
            if max_cols >= right_w + ellipsis_cols + 12 {
                let budget = max_cols - right_w - ellipsis_cols;
                let mut acc = String::new();
                let mut cur = 0usize;
                for ch in left.chars() {
                    let cw = char_display_width(ch);
                    if cur + cw > budget {
                        break;
                    }
                    acc.push(ch);
                    cur += cw;
                }
                let trimmed = acc.trim_end();
                return format!("{trimmed}…{right}");
            }
        }
    }

    let mut acc = String::new();
    let mut cur = 0usize;
    let limit = max_cols.saturating_sub(ellipsis_cols);
    for ch in text.chars() {
        let cw = char_display_width(ch);
        if cur + cw > limit {
            break;
        }
        acc.push(ch);
        cur += cw;
    }
    format!("{acc}…")
}

#[cfg(windows)]
mod win_console {
    #[repr(C)]
    struct Coord {
        x: i16,
        y: i16,
    }

    #[repr(C)]
    struct SmallRect {
        left: i16,
        top: i16,
        right: i16,
        bottom: i16,
    }

    #[repr(C)]
    struct ConsoleScreenBufferInfo {
        size: Coord,
        cursor_pos: Coord,
        attributes: u16,
        window: SmallRect,
        max_window_size: Coord,
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetStdHandle(std_handle: u32) -> isize;
        fn GetConsoleMode(handle: isize, mode: *mut u32) -> i32;
        fn SetConsoleMode(handle: isize, mode: u32) -> i32;
        fn GetConsoleScreenBufferInfo(handle: isize, info: *mut ConsoleScreenBufferInfo) -> i32;
    }

    const STD_ERROR_HANDLE: u32 = (-12i32) as u32;
    const ENABLE_VIRTUAL_TERMINAL_PROCESSING: u32 = 0x0004;

    pub fn enable_vt_stderr() -> bool {
        unsafe {
            let handle = GetStdHandle(STD_ERROR_HANDLE);
            if handle == 0 || handle == -1 {
                return false;
            }
            let mut mode = 0u32;
            if GetConsoleMode(handle, &mut mode) == 0 {
                return false;
            }
            if (mode & ENABLE_VIRTUAL_TERMINAL_PROCESSING) != 0 {
                return true;
            }
            SetConsoleMode(handle, mode | ENABLE_VIRTUAL_TERMINAL_PROCESSING) != 0
        }
    }

    pub fn terminal_columns() -> usize {
        unsafe {
            let handle = GetStdHandle(STD_ERROR_HANDLE);
            if handle == 0 || handle == -1 {
                return 100;
            }
            let mut info: ConsoleScreenBufferInfo = std::mem::zeroed();
            if GetConsoleScreenBufferInfo(handle, &mut info) != 0 {
                let cols = (info.window.right - info.window.left + 1) as isize;
                if cols > 0 {
                    return cols as usize;
                }
            }
            100
        }
    }
}

pub fn supports_ansi_stderr() -> bool {
    if env::var_os("NO_COLOR").is_some() || env::var_os("CX_NO_COLOR").is_some() {
        return false;
    }
    if !io::stderr().is_terminal() {
        return false;
    }
    #[cfg(windows)]
    {
        win_console::enable_vt_stderr()
    }
    #[cfg(not(windows))]
    {
        true
    }
}

fn terminal_cols() -> usize {
    #[cfg(windows)]
    {
        win_console::terminal_columns()
    }
    #[cfg(not(windows))]
    {
        100
    }
}

type LogSink = Box<dyn Fn(LogLevel, &str, &str) + Send + Sync + 'static>;

struct LoggerState {
    min_level: LogLevel,
    last_inline_cols: usize,
    vt_enabled: Option<bool>,
    log_file: Option<PathBuf>,
    sink: Option<LogSink>,
}

impl Default for LoggerState {
    fn default() -> Self {
        Self {
            min_level: LogLevel::Info,
            last_inline_cols: 0,
            vt_enabled: None,
            log_file: None,
            sink: None,
        }
    }
}

/// Registers an optional in-process listener (used by the Rust desktop UI to stream live logs).
pub fn set_log_listener(listener: Option<LogSink>) {
    let mut st = state_lock().lock().unwrap();
    st.sink = listener;
}

static LOGGER: OnceLock<Mutex<LoggerState>> = OnceLock::new();

fn state_lock() -> &'static Mutex<LoggerState> {
    LOGGER.get_or_init(|| Mutex::new(LoggerState::default()))
}

pub fn configure_logging(
    verbose: bool,
    log_dir: Option<&Path>,
    profile_name: &str,
) -> Option<PathBuf> {
    let mut st = state_lock().lock().unwrap();
    st.min_level = if verbose {
        LogLevel::Debug
    } else {
        LogLevel::Info
    };
    st.vt_enabled = Some(supports_ansi_stderr());

    if let Some(dir) = log_dir {
        if fs::create_dir_all(dir).is_ok() {
            let safe_profile: String = profile_name
                .chars()
                .map(|c| {
                    if c.is_alphanumeric() || c == '-' || c == '_' {
                        c
                    } else {
                        '_'
                    }
                })
                .collect::<String>()
                .trim_matches('_')
                .chars()
                .take(32)
                .collect();
            let prefix = if safe_profile.is_empty() {
                "run_".to_string()
            } else {
                format!("run_{safe_profile}_")
            };
            let today = Local::now().format("%Y-%m-%d");
            let path = dir.join(format!("{prefix}{today}.log"));
            st.log_file = Some(path.clone());
            return Some(path);
        }
    }
    st.log_file = None;
    None
}

fn clear_inline_locked(st: &mut LoggerState, out: &mut dyn Write, is_tty: bool) {
    if st.last_inline_cols == 0 {
        return;
    }
    if is_tty {
        let vt = st.vt_enabled.unwrap_or(false);
        if vt {
            let _ = write!(out, "\r\x1b[2K");
        } else {
            let spaces = " ".repeat(st.last_inline_cols);
            let _ = write!(out, "\r{spaces}\r");
        }
        let _ = out.flush();
    }
    st.last_inline_cols = 0;
}

/// Clears any active inline progress line on stderr.
pub fn clear_inline_progress() {
    let mut st = state_lock().lock().unwrap();
    let is_tty = io::stderr().is_terminal();
    let mut err = io::stderr().lock();
    clear_inline_locked(&mut st, &mut err, is_tty);
}

/// Renders a single-line in-place progress update without wrapping.
pub fn emit_inline_progress(text: &str) {
    let clean: String = text
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    if clean.is_empty() {
        return;
    }
    let mut st = state_lock().lock().unwrap();
    let is_tty = io::stderr().is_terminal();
    let mut err = io::stderr().lock();
    if is_tty {
        if st.vt_enabled.is_none() {
            st.vt_enabled = Some(supports_ansi_stderr());
        }
        let cols = terminal_cols();
        let fitted = fit_terminal_width(&clean, cols.saturating_sub(2).max(40));
        let cur_cols = display_width(&fitted);
        if st.vt_enabled.unwrap_or(false) {
            let _ = write!(err, "\r\x1b[2K{fitted}");
        } else {
            let pad = st.last_inline_cols.saturating_sub(cur_cols);
            let _ = write!(err, "\r{fitted}{}", " ".repeat(pad));
        }
        let _ = err.flush();
        st.last_inline_cols = cur_cols;
    } else {
        let _ = writeln!(err, "{clean}");
        let _ = err.flush();
    }
}

/// Testable helper for concurrent inline progress writing into any `Write` sink.
pub fn emit_inline_to_writer(
    writer: &mut dyn Write,
    text: &str,
    is_tty: bool,
    vt_enabled: bool,
    cols: usize,
) {
    let clean: String = text
        .lines()
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join(" ");
    if clean.is_empty() {
        return;
    }
    let mut st = state_lock().lock().unwrap();
    if is_tty {
        let fitted = fit_terminal_width(&clean, cols.saturating_sub(2).max(40));
        let cur_cols = display_width(&fitted);
        if vt_enabled {
            let _ = write!(writer, "\r\x1b[2K{fitted}");
        } else {
            let pad = st.last_inline_cols.saturating_sub(cur_cols);
            let _ = write!(writer, "\r{fitted}{}", " ".repeat(pad));
        }
        let _ = writer.flush();
        st.last_inline_cols = cur_cols;
    } else {
        let _ = writeln!(writer, "{clean}");
        let _ = writer.flush();
    }
}

pub fn log_msg(level: LogLevel, msg: &str) {
    let mut st = state_lock().lock().unwrap();
    if level < st.min_level {
        return;
    }
    let ts_str = Local::now().format("%H:%M:%S").to_string();
    let line = format!("{ts_str} | {} | {msg}", level.tag());

    let is_tty = io::stderr().is_terminal();
    {
        let mut err = io::stderr().lock();
        clear_inline_locked(&mut st, &mut err, is_tty);
        let _ = writeln!(err, "{line}");
        let _ = err.flush();
    }

    if let Some(ref path) = st.log_file {
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
            let ts_full = Local::now().format("%Y-%m-%d %H:%M:%S%.3f");
            let _ = writeln!(f, "{ts_full} | {} | {msg}", level.tag());
        }
    }

    if let Some(ref cb) = st.sink {
        cb(level, &ts_str, msg);
    }
}

pub fn log_debug(msg: &str) {
    log_msg(LogLevel::Debug, msg);
}
pub fn log_info(msg: &str) {
    log_msg(LogLevel::Info, msg);
}
pub fn log_warn(msg: &str) {
    log_msg(LogLevel::Warn, msg);
}
pub fn log_error(msg: &str) {
    log_msg(LogLevel::Error, msg);
}

#[derive(Clone, Copy)]
pub struct LoggerFacade;

impl LoggerFacade {
    pub fn debug(&self, msg: &str) {
        log_debug(msg);
    }
    pub fn info(&self, msg: &str) {
        log_info(msg);
    }
    pub fn warning(&self, msg: &str) {
        log_warn(msg);
    }
    pub fn error(&self, msg: &str) {
        log_error(msg);
    }
}

pub fn logger() -> LoggerFacade {
    LoggerFacade
}
