# -*- coding: utf-8 -*-
"""Windows 原生凭据管理器封装（零第三方依赖，经 DPAPI 加密存入系统凭据库，绝不落盘到项目目录）。"""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
from ctypes import wintypes
from typing import Optional, Tuple

CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
DEFAULT_TARGET_PREFIX = "ChaoxingHelper"


def mask_username(username: str) -> str:
    s = str(username or "").strip()
    if len(s) >= 7:
        return s[:3] + "****" + s[-4:]
    if len(s) >= 3:
        return s[0] + "***" + s[-1]
    return "***" if s else ""


def build_target_name(profile: str = "") -> str:
    raw = str(profile or "").strip()
    if not raw or raw.lower() == "default":
        return f"{DEFAULT_TARGET_PREFIX}:default"
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw)[:48].strip("_")
    if not safe or safe != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        prefix = safe[:32] if safe else "u"
        return f"{DEFAULT_TARGET_PREFIX}:{prefix}_{digest}"
    return f"{DEFAULT_TARGET_PREFIX}:{safe}"


if os.name == "nt":
    class _FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", _FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    _PCREDENTIALW = ctypes.POINTER(_CREDENTIALW)
    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    _advapi32.CredWriteW.argtypes = [_PCREDENTIALW, wintypes.DWORD]
    _advapi32.CredWriteW.restype = wintypes.BOOL

    _advapi32.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_PCREDENTIALW)]
    _advapi32.CredReadW.restype = wintypes.BOOL

    _advapi32.CredDeleteW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
    _advapi32.CredDeleteW.restype = wintypes.BOOL

    _advapi32.CredFree.argtypes = [ctypes.c_void_p]
    _advapi32.CredFree.restype = None


def is_supported() -> bool:
    return os.name == "nt"


def save_credential(
    username: str,
    password: str,
    *,
    profile: str = "",
    target: Optional[str] = None,
) -> bool:
    """将账号与密码通过 Windows 原生 DPAPI 加密存入系统凭据管理器。"""
    if os.name != "nt":
        return False
    clean_u = str(username or "").strip()
    raw_p = str(password or "")
    if not clean_u or not raw_p:
        raise ValueError("账号与密码均不能为空")
    tname = target or build_target_name(profile)
    blob = raw_p.encode("utf-16-le")
    blob_arr = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)

    cred = _CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = tname
    cred.Comment = "ChaoxingHelper encrypted account credential"
    cred.CredentialBlobSize = len(blob)
    cred.CredentialBlob = ctypes.cast(blob_arr, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = clean_u

    ok = bool(_advapi32.CredWriteW(ctypes.byref(cred), 0))
    if not ok:
        err = ctypes.get_last_error()
        raise OSError(f"写入 Windows 凭据管理器失败 (WinError {err})")
    return True


def load_credential(
    *,
    profile: str = "",
    target: Optional[str] = None,
) -> Optional[Tuple[str, str]]:
    """从 Windows 凭据管理器解密读取账号密码；不存在时返回 None。"""
    if os.name != "nt":
        return None
    tname = target or build_target_name(profile)
    pcred = _PCREDENTIALW()
    ok = bool(_advapi32.CredReadW(tname, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)))
    if not ok:
        return None
    try:
        cred = pcred.contents
        username = str(cred.UserName or "").strip()
        size = int(cred.CredentialBlobSize or 0)
        if not username or size <= 0 or not cred.CredentialBlob:
            return None
        raw = ctypes.string_at(cred.CredentialBlob, size)
        password = raw.decode("utf-16-le")
        if not password:
            return None
        return username, password
    except Exception:
        return None
    finally:
        _advapi32.CredFree(pcred)


def delete_credential(
    *,
    profile: str = "",
    target: Optional[str] = None,
) -> bool:
    """从 Windows 凭据管理器删除已保存凭据。"""
    if os.name != "nt":
        return False
    tname = target or build_target_name(profile)
    return bool(_advapi32.CredDeleteW(tname, CRED_TYPE_GENERIC, 0))


def has_credential(*, profile: str = "", target: Optional[str] = None) -> bool:
    return load_credential(profile=profile, target=target) is not None
