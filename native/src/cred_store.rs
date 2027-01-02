use regex::Regex;
use sha2::{Digest, Sha256};

#[cfg(not(windows))]
use crate::error::CxError;
use crate::error::CxResult;

pub const CRED_TYPE_GENERIC: u32 = 1;
pub const CRED_PERSIST_LOCAL_MACHINE: u32 = 2;
pub const DEFAULT_TARGET_PREFIX: &str = "ChaoxingHelper";

/// Mirrors `api/cred_store.py::mask_username`.
pub fn mask_username(username: &str) -> String {
    let s = username.trim();
    let chars: Vec<char> = s.chars().collect();
    if chars.len() >= 7 {
        let head: String = chars[..3].iter().collect();
        let tail: String = chars[chars.len() - 4..].iter().collect();
        format!("{head}****{tail}")
    } else if chars.len() >= 3 {
        format!("{}***{}", chars[0], chars[chars.len() - 1])
    } else if !chars.is_empty() {
        "***".to_string()
    } else {
        String::new()
    }
}

/// Mirrors `api/cred_store.py::build_target_name`.
pub fn build_target_name(profile: &str) -> String {
    let raw = profile.trim();
    if raw.is_empty() || raw.eq_ignore_ascii_case("default") {
        return format!("{DEFAULT_TARGET_PREFIX}:default");
    }
    let re = Regex::new(r"[^A-Za-z0-9_.-]+").expect("valid regex");
    let replaced = re.replace_all(raw, "_");
    let truncated: String = replaced.chars().take(48).collect();
    let safe = truncated.trim_matches('_');
    if safe.is_empty() || safe != raw {
        let mut hasher = Sha256::new();
        hasher.update(raw.as_bytes());
        let digest = hex::encode(hasher.finalize());
        let digest12 = &digest[..12];
        let prefix: String = if safe.is_empty() {
            "u".to_string()
        } else {
            safe.chars().take(32).collect()
        };
        format!("{DEFAULT_TARGET_PREFIX}:{prefix}_{digest12}")
    } else {
        format!("{DEFAULT_TARGET_PREFIX}:{safe}")
    }
}

pub fn is_supported() -> bool {
    cfg!(windows)
}

#[cfg(windows)]
mod win_impl {
    use std::ffi::c_void;
    use std::ptr;

    use crate::error::{CxError, CxResult};

    use super::{build_target_name, CRED_PERSIST_LOCAL_MACHINE, CRED_TYPE_GENERIC};

    #[repr(C)]
    #[derive(Clone, Copy)]
    struct FileTime {
        dw_low_date_time: u32,
        dw_high_date_time: u32,
    }

    #[repr(C)]
    struct CredentialW {
        flags: u32,
        type_: u32,
        target_name: *mut u16,
        comment: *mut u16,
        last_written: FileTime,
        credential_blob_size: u32,
        credential_blob: *mut u8,
        persist: u32,
        attribute_count: u32,
        attributes: *mut c_void,
        target_alias: *mut u16,
        user_name: *mut u16,
    }

    #[link(name = "advapi32")]
    extern "system" {
        fn CredWriteW(credential: *const CredentialW, flags: u32) -> i32;
        fn CredReadW(
            target_name: *const u16,
            cred_type: u32,
            flags: u32,
            credential: *mut *mut CredentialW,
        ) -> i32;
        fn CredDeleteW(target_name: *const u16, cred_type: u32, flags: u32) -> i32;
        fn CredFree(buffer: *mut c_void);
    }

    #[link(name = "kernel32")]
    extern "system" {
        fn GetLastError() -> u32;
    }

    fn to_wide_nul(s: &str) -> Vec<u16> {
        s.encode_utf16().chain(std::iter::once(0)).collect()
    }

    unsafe fn from_wide_ptr(ptr: *const u16) -> String {
        if ptr.is_null() {
            return String::new();
        }
        let mut len = 0usize;
        while *ptr.add(len) != 0 {
            len += 1;
        }
        let slice = std::slice::from_raw_parts(ptr, len);
        String::from_utf16_lossy(slice)
    }

    pub fn save_credential(
        username: &str,
        password: &str,
        profile: &str,
        target: Option<&str>,
    ) -> CxResult<bool> {
        let clean_u = username.trim();
        if clean_u.is_empty() || password.is_empty() {
            return Err(CxError::CredentialError("账号与密码均不能为空".to_string()));
        }
        let tname = target
            .map(ToOwned::to_owned)
            .unwrap_or_else(|| build_target_name(profile));
        let mut target_w = to_wide_nul(&tname);
        let mut comment_w = to_wide_nul("ChaoxingHelper encrypted account credential");
        let mut user_w = to_wide_nul(clean_u);
        let mut blob: Vec<u8> = password
            .encode_utf16()
            .flat_map(u16::to_le_bytes)
            .collect();

        let cred = CredentialW {
            flags: 0,
            type_: CRED_TYPE_GENERIC,
            target_name: target_w.as_mut_ptr(),
            comment: comment_w.as_mut_ptr(),
            last_written: FileTime {
                dw_low_date_time: 0,
                dw_high_date_time: 0,
            },
            credential_blob_size: blob.len() as u32,
            credential_blob: blob.as_mut_ptr(),
            persist: CRED_PERSIST_LOCAL_MACHINE,
            attribute_count: 0,
            attributes: ptr::null_mut(),
            target_alias: ptr::null_mut(),
            user_name: user_w.as_mut_ptr(),
        };

        let ok = unsafe { CredWriteW(&cred, 0) };
        if ok == 0 {
            let err = unsafe { GetLastError() };
            return Err(CxError::CredentialError(format!(
                "写入 Windows 凭据管理器失败 (WinError {err})"
            )));
        }
        Ok(true)
    }

    pub fn load_credential(profile: &str, target: Option<&str>) -> Option<(String, String)> {
        let tname = target
            .map(ToOwned::to_owned)
            .unwrap_or_else(|| build_target_name(profile));
        let target_w = to_wide_nul(&tname);
        let mut pcred: *mut CredentialW = ptr::null_mut();
        let ok = unsafe { CredReadW(target_w.as_ptr(), CRED_TYPE_GENERIC, 0, &mut pcred) };
        if ok == 0 || pcred.is_null() {
            return None;
        }
        let result = unsafe {
            let cred = &*pcred;
            let username = from_wide_ptr(cred.user_name).trim().to_string();
            let size = cred.credential_blob_size as usize;
            if username.is_empty() || size == 0 || size % 2 != 0 || cred.credential_blob.is_null() {
                None
            } else {
                let raw = std::slice::from_raw_parts(cred.credential_blob, size);
                let u16s: Vec<u16> = raw
                    .chunks_exact(2)
                    .map(|c| u16::from_le_bytes([c[0], c[1]]))
                    .collect();
                match String::from_utf16(&u16s) {
                    Ok(pwd) if !pwd.is_empty() => Some((username, pwd)),
                    _ => None,
                }
            }
        };
        unsafe {
            CredFree(pcred as *mut c_void);
        }
        result
    }

    pub fn delete_checked(profile: &str, target: Option<&str>) -> CxResult<bool> {
        let tname = target
            .map(ToOwned::to_owned)
            .unwrap_or_else(|| build_target_name(profile));
        let target_w = to_wide_nul(&tname);
        // SAFETY: target_w is a live, NUL-terminated UTF-16 buffer for this call.
        if unsafe { CredDeleteW(target_w.as_ptr(), CRED_TYPE_GENERIC, 0) } != 0 {
            return Ok(true);
        }
        // SAFETY: read the calling thread's last error before any other Windows API.
        let err = unsafe { GetLastError() };
        const ERROR_NOT_FOUND: u32 = 1168;
        if err == ERROR_NOT_FOUND {
            return Ok(false);
        }
        Err(CxError::CredentialError(format!("清除 Windows 凭据失败 (WinError {err})")))
    }
}

pub fn save_credential(
    username: &str,
    password: &str,
    profile: &str,
    target: Option<&str>,
) -> CxResult<bool> {
    #[cfg(windows)]
    {
        win_impl::save_credential(username, password, profile, target)
    }
    #[cfg(not(windows))]
    {
        let _ = (username, password, profile, target);
        Err(CxError::CredentialError("当前平台不支持 Windows 凭据管理器".to_string()))
    }
}

pub fn load_credential(profile: &str, target: Option<&str>) -> Option<(String, String)> {
    #[cfg(windows)]
    {
        win_impl::load_credential(profile, target)
    }
    #[cfg(not(windows))]
    {
        let _ = (profile, target);
        None
    }
}

pub fn delete_credential(profile: &str, target: Option<&str>) -> bool {
    delete_credential_checked(profile, target).unwrap_or(false)
}

pub fn delete_credential_checked(profile: &str, target: Option<&str>) -> CxResult<bool> {
    #[cfg(windows)]
    {
        win_impl::delete_checked(profile, target)
    }
    #[cfg(not(windows))]
    {
        let _ = (profile, target);
        Err(CxError::CredentialError("当前平台不支持 Windows 凭据管理器".to_string()))
    }
}

pub fn has_credential(profile: &str, target: Option<&str>) -> bool {
    load_credential(profile, target).is_some()
}
