# -*- coding: utf-8 -*-
"""Windows 下检测代理软件 TUN Fake-IP (198.18.0.0/15) 并自动通过物理网卡 + 阿里 DoH 直连国内超星。

仅当会话明确走国内直连（未指定 proxy_url 且 use_env_proxy=False）且检测到超星域名被解析为 Fake-IP 时激活；
普通直连环境与单元测试完全零干预、零开销。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import ipaddress
import os
import socket
import subprocess
import threading
import time
from typing import Dict, Optional, Tuple

import requests
import urllib3.util.connection as urllib3_conn
from loguru import logger

_CHAOXING_DIRECT_HOSTS = (
    "passport2.chaoxing.com",
    "mooc1.chaoxing.com",
    "mooc1-1.chaoxing.com",
    "mooc1-api.chaoxing.com",
    "mooc2-ans.chaoxing.com",
    "stat2-ans.chaoxing.com",
    "mobilelearn.chaoxing.com",
    "i.chaoxing.com",
    "i.mooc.chaoxing.com",
    "zhibo.chaoxing.com",
    "fanyapbl.fy.chaoxing.com",
    "detect.chaoxing.com",
    "2fi.chaoxing.com",
    "captcha.chaoxing.com",
    "captcha-b.chaoxing.com",
    "p.ananas.chaoxing.com",
    "s1.ananas.chaoxing.com",
    "d0.ananas.chaoxing.com",
    "s3.ananas.chaoxing.com",
)
_FAIL_RETRY_COOLDOWN_SEC = 15.0

_LOCK = threading.Lock()
_INITIALIZED = False
_INSTALLED_HOOK = False
_RETRY_AFTER = 0.0
_LAN_IP: Optional[str] = None
_HOST_IP_MAP: Dict[str, str] = {}
_ORIG_CREATE_CONN = urllib3_conn.create_connection
_BYPASS_TLS = threading.local()
_DOH_TLS = threading.local()


def is_fake_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(str(ip_str).strip())
        return addr.packed[0] == 198 and addr.packed[1] in (18, 19)
    except Exception:
        return False


def _system_dns_is_fake_ip() -> bool:
    try:
        ip = socket.gethostbyname("mooc2-ans.chaoxing.com")
        return is_fake_ip(ip)
    except Exception:
        return False


def _detect_physical_lan_ipv4() -> Optional[str]:
    if os.name != "nt":
        return None
    ps_cmd = (
        "$v = 'Clash|Meta|FlClash|utun|Mihomo|vEthernet|VMware|VirtualBox|Loopback|Radmin|ZeroTier|Tailscale|WireGuard|OpenVPN|Wintun|Docker';"
        "$routes = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | "
        "Where-Object { $_.InterfaceAlias -notmatch $v } | "
        "Sort-Object { $_.RouteMetric + $_.InterfaceMetric };"
        "foreach ($r in $routes) { "
        "  $ip = (Get-NetIPAddress -InterfaceIndex $r.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | "
        "    Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '198.18.*' -and $_.IPAddress -notlike '198.19.*' } | "
        "    Select-Object -First 1).IPAddress; "
        "  if ($ip) { Write-Output $ip; break } "
        "}"
    )
    try:
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            creationflags=no_win,
        )
        if res.returncode != 0:
            return None
        cand = (res.stdout or "").strip()
        ipaddress.IPv4Address(cand)
        return cand
    except Exception:
        return None


class _SourceAddressAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, source_ip: str, **kwargs):
        self._source_ip = source_ip
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs["source_address"] = (self._source_ip, 0)
        return super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)


def _resolve_via_alidns_doh(host: str, lan_ip: str) -> Optional[str]:
    pool_sessions = getattr(_DOH_TLS, "pool_sessions", None)
    pool_lan_ip = getattr(_DOH_TLS, "pool_lan_ip", None)
    use_pooled = isinstance(pool_sessions, list) and pool_lan_ip == lan_ip
    s: Optional[requests.Session] = None
    owned = True
    if use_pooled:
        cached = getattr(_DOH_TLS, "session", None)
        if cached is not None and getattr(_DOH_TLS, "lan_ip", None) == lan_ip:
            s = cached
            owned = False
        else:
            s = requests.Session()
            s.trust_env = False
            s.mount("https://", _SourceAddressAdapter(lan_ip, pool_connections=4, pool_maxsize=4))
            _DOH_TLS.session = s
            _DOH_TLS.lan_ip = lan_ip
            pool_lock = getattr(_DOH_TLS, "pool_lock", None)
            pool_active = getattr(_DOH_TLS, "pool_active", None)
            if pool_lock is not None:
                with pool_lock:
                    pool_sessions.append(s)
                    if isinstance(pool_active, set):
                        pool_active.add(id(s))
            else:
                pool_sessions.append(s)
            owned = False
    else:
        s = requests.Session()
        s.trust_env = False
        s.mount("https://", _SourceAddressAdapter(lan_ip))
    try:
        resp = s.get(
            "https://223.5.5.5/resolve",
            params={"name": host, "type": "A"},
            timeout=(4, 5),
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        for ans in data.get("Answer") or []:
            if ans.get("type") == 1 and ans.get("data"):
                cand = str(ans["data"]).strip()
                ipaddress.IPv4Address(cand)
                if not is_fake_ip(cand):
                    return cand
    except Exception:
        return None
    finally:
        if owned and s is not None:
            try:
                s.close()
            except Exception:
                pass
    return None


def _patched_create_connection(address, *args, **kwargs):
    if getattr(_BYPASS_TLS, "active", False) and _LAN_IP and isinstance(address, tuple) and len(address) == 2:
        host, port = address
        hlow = str(host or "").lower()
        real_ip = _HOST_IP_MAP.get(hlow)
        if real_ip is None and (hlow == "chaoxing.com" or hlow.endswith(".chaoxing.com")):
            resolved = _resolve_via_alidns_doh(hlow, _LAN_IP)
            if resolved:
                with _LOCK:
                    _HOST_IP_MAP[hlow] = resolved
                real_ip = resolved
        if real_ip:
            kwargs["source_address"] = (_LAN_IP, 0)
            return _ORIG_CREATE_CONN((real_ip, port), *args, **kwargs)
    return _ORIG_CREATE_CONN(address, *args, **kwargs)


def ensure_direct_bypass_ready() -> Tuple[Optional[str], int]:
    """探测并在需要时启用物理网卡 + DoH 国内直连；返回 (lan_ip, 已解析域名数)。"""
    global _INITIALIZED, _INSTALLED_HOOK, _RETRY_AFTER, _LAN_IP
    if os.environ.get("CHAOXING_DISABLE_DIRECT_BYPASS") == "1":
        return None, 0
    with _LOCK:
        if _INITIALIZED:
            return _LAN_IP, len(_HOST_IP_MAP)
        now = time.monotonic()
        if _RETRY_AFTER > 0.0 and now < _RETRY_AFTER:
            return None, 0
        if not _system_dns_is_fake_ip():
            _INITIALIZED = True
            _RETRY_AFTER = 0.0
            return None, 0
        lan_ip = _detect_physical_lan_ipv4()
        if not lan_ip:
            _RETRY_AFTER = time.monotonic() + _FAIL_RETRY_COOLDOWN_SEC
            logger.warning(
                "[直连加速] 检测到代理 Fake-IP (198.18.x.x)，但暂未识别到物理网卡 IPv4，将于 {:.0f}s 后重试",
                _FAIL_RETRY_COOLDOWN_SEC,
            )
            return None, 0
        resolved_cnt = 0
        doh_sessions = []
        doh_sess_lock = threading.Lock()
        active_sessions = set()

        def _worker_resolve(host: str) -> Optional[str]:
            _DOH_TLS.pool_sessions = doh_sessions
            _DOH_TLS.pool_lock = doh_sess_lock
            _DOH_TLS.pool_active = active_sessions
            _DOH_TLS.pool_lan_ip = lan_ip
            cur_sess = None
            try:
                with doh_sess_lock:
                    cur_sess = getattr(_DOH_TLS, "session", None)
                    if cur_sess is not None:
                        active_sessions.add(id(cur_sess))
                res = _resolve_via_alidns_doh(host, lan_ip)
                return res
            finally:
                with doh_sess_lock:
                    s_after = getattr(_DOH_TLS, "session", None)
                    if cur_sess is not None:
                        active_sessions.discard(id(cur_sess))
                    if s_after is not None:
                        active_sessions.discard(id(s_after))
                _DOH_TLS.pool_sessions = None
                _DOH_TLS.pool_lock = None
                _DOH_TLS.pool_active = None
                _DOH_TLS.pool_lan_ip = None

        pool = ThreadPoolExecutor(max_workers=8)
        futs = {}
        try:
            futs = {host: pool.submit(_worker_resolve, host) for host in _CHAOXING_DIRECT_HOSTS}
            deadline = time.monotonic() + 10.0
            for host, fut in futs.items():
                rem = max(0.05, deadline - time.monotonic())
                try:
                    ip = fut.result(timeout=rem)
                except Exception:
                    ip = None
                if ip:
                    _HOST_IP_MAP[host] = ip
                    resolved_cnt += 1
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
            with doh_sess_lock:
                idle_sessions = [s for s in doh_sessions if id(s) not in active_sessions]
            for s in idle_sessions:
                try:
                    s.close()
                except Exception:
                    pass
        if resolved_cnt > 0:
            _LAN_IP = lan_ip
            if not _INSTALLED_HOOK:
                urllib3_conn.create_connection = _patched_create_connection
                _INSTALLED_HOOK = True
            _INITIALIZED = True
            _RETRY_AFTER = 0.0
            logger.info(
                "[直连加速] 检测到代理 Fake-IP (198.18.x.x)，已自动绑定物理网卡 {} + 阿里 DoH 国内直连 {} 个超星域名",
                lan_ip,
                resolved_cnt,
            )
            return _LAN_IP, resolved_cnt
        _RETRY_AFTER = time.monotonic() + _FAIL_RETRY_COOLDOWN_SEC
        logger.warning(
            "[直连加速] 检测到代理 Fake-IP (198.18.x.x)，物理网卡 {} 阿里 DoH 解析暂未返回结果，将于 {:.0f}s 后重试",
            lan_ip,
            _FAIL_RETRY_COOLDOWN_SEC,
        )
        return None, 0


def is_direct_bypass_active() -> bool:
    with _LOCK:
        return bool(_INITIALIZED and _LAN_IP and _HOST_IP_MAP)


def get_chromium_host_resolver_arg() -> Optional[str]:
    """当系统 DNS 命中代理 Fake-IP 时，返回 Chromium --host-resolver-rules 参数以直连超星真实国内 IP。"""
    lan_ip, cnt = ensure_direct_bypass_ready()
    if not lan_ip or cnt <= 0:
        return None
    with _LOCK:
        items = [f"MAP {host} {ip}" for host, ip in sorted(_HOST_IP_MAP.items()) if host and ip]
    if not items:
        return None
    return "--host-resolver-rules=" + ", ".join(items)


def set_thread_bypass(enabled: bool) -> None:
    _BYPASS_TLS.active = bool(enabled)
