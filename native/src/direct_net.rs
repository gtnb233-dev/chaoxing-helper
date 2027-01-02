use std::collections::{BTreeMap, HashMap};
use std::env;
use std::net::{IpAddr, Ipv4Addr, SocketAddr, ToSocketAddrs};
use std::sync::{Arc, Mutex, OnceLock, RwLock};
use std::thread;
use std::time::{Duration, Instant};

use reqwest::dns::{Addrs, Name, Resolve, Resolving};
use serde::Deserialize;

use crate::logger::{log_info, log_warn};

pub const CHAOXING_DIRECT_HOSTS: &[&str] = &[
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
];

pub const FAIL_RETRY_COOLDOWN_SEC: u64 = 15;
const DOH_WORKERS: usize = 8;
const DOH_BATCH_DEADLINE_SEC: u64 = 10;

/// Mirrors `api/direct_net.py::is_fake_ip` (RFC 2544 Clash Fake-IP range 198.18.0.0/15).
pub fn is_fake_ip(ip_str: &str) -> bool {
    match ip_str.trim().parse::<Ipv4Addr>() {
        Ok(addr) => {
            let o = addr.octets();
            o[0] == 198 && (o[1] == 18 || o[1] == 19)
        }
        Err(_) => false,
    }
}

pub fn is_chaoxing_host(host: &str) -> bool {
    let h = host.trim().to_ascii_lowercase();
    h == "chaoxing.com" || h.ends_with(".chaoxing.com")
}

pub fn system_dns_is_fake_ip() -> bool {
    match ("mooc2-ans.chaoxing.com", 443u16).to_socket_addrs() {
        Ok(addrs) => {
            for sa in addrs {
                if let IpAddr::V4(v4) = sa.ip() {
                    let o = v4.octets();
                    if o[0] == 198 && (o[1] == 18 || o[1] == 19) {
                        return true;
                    }
                }
            }
            false
        }
        Err(_) => false,
    }
}

fn is_virtual_adapter_name(name: &str) -> bool {
    let low = name.to_ascii_lowercase();
    const PATTERNS: &[&str] = &[
        "clash",
        "meta",
        "flclash",
        "utun",
        "mihomo",
        "vethernet",
        "vmware",
        "virtualbox",
        "loopback",
        "radmin",
        "zerotier",
        "tailscale",
        "wireguard",
        "openvpn",
        "wintun",
        "docker",
    ];
    PATTERNS.iter().any(|p| low.contains(p))
}

fn is_usable_lan_ipv4(v4: Ipv4Addr) -> bool {
    let o = v4.octets();
    if o[0] == 127 || o[0] == 0 {
        return false;
    }
    if o[0] == 169 && o[1] == 254 {
        return false;
    }
    if o[0] == 198 && (o[1] == 18 || o[1] == 19) {
        return false;
    }
    true
}

#[cfg(windows)]
fn detect_physical_lan_ipv4_win32() -> Option<Ipv4Addr> {
    use std::ptr;
    use windows_sys::Win32::Foundation::{ERROR_BUFFER_OVERFLOW, NO_ERROR};
    use windows_sys::Win32::NetworkManagement::IpHelper::{
        GetAdaptersAddresses, GetIpForwardTable, GAA_FLAG_SKIP_ANYCAST, GAA_FLAG_SKIP_DNS_SERVER,
        GAA_FLAG_SKIP_MULTICAST, IP_ADAPTER_ADDRESSES_LH, MIB_IPFORWARDTABLE,
    };
    use windows_sys::Win32::Networking::WinSock::{AF_INET, SOCKADDR_IN};

    // 1. Read default IPv4 routes (Destination == 0.0.0.0) and their route metrics by interface index.
    let mut rt_size: u32 = 0;
    unsafe {
        GetIpForwardTable(ptr::null_mut(), &mut rt_size, 0);
    }
    if rt_size == 0 {
        return None;
    }
    let mut rt_buf = vec![0u8; rt_size as usize + 64];
    let rc = unsafe {
        GetIpForwardTable(
            rt_buf.as_mut_ptr() as *mut MIB_IPFORWARDTABLE,
            &mut rt_size,
            0,
        )
    };
    if rc != NO_ERROR {
        return None;
    }

    let mut default_routes: HashMap<u32, u32> = HashMap::new();
    unsafe {
        let table = &*(rt_buf.as_ptr() as *const MIB_IPFORWARDTABLE);
        let count = table.dwNumEntries as usize;
        let rows_ptr = table.table.as_ptr();
        for i in 0..count {
            let row = &*rows_ptr.add(i);
            if row.dwForwardDest == 0 && row.dwForwardMask == 0 {
                let if_idx = row.dwForwardIfIndex;
                let metric = row.dwForwardMetric1;
                default_routes
                    .entry(if_idx)
                    .and_modify(|m| {
                        if metric < *m {
                            *m = metric;
                        }
                    })
                    .or_insert(metric);
            }
        }
    }
    if default_routes.is_empty() {
        return None;
    }

    // 2. Enumerate IPv4 adapters via GetAdaptersAddresses, filter out virtual adapters, sort by metric.
    let flags = GAA_FLAG_SKIP_ANYCAST | GAA_FLAG_SKIP_MULTICAST | GAA_FLAG_SKIP_DNS_SERVER;
    let mut aa_size: u32 = 16384;
    let mut aa_buf = vec![0u8; aa_size as usize];
    for _ in 0..3 {
        let r = unsafe {
            GetAdaptersAddresses(
                AF_INET as u32,
                flags,
                ptr::null_mut(),
                aa_buf.as_mut_ptr() as *mut IP_ADAPTER_ADDRESSES_LH,
                &mut aa_size,
            )
        };
        if r == ERROR_BUFFER_OVERFLOW {
            aa_buf.resize(aa_size as usize + 1024, 0);
            continue;
        }
        if r != NO_ERROR {
            return None;
        }
        break;
    }

    unsafe fn wide_to_string(ptr: *const u16) -> String {
        if ptr.is_null() {
            return String::new();
        }
        let mut len = 0usize;
        while *ptr.add(len) != 0 {
            len += 1;
        }
        String::from_utf16_lossy(std::slice::from_raw_parts(ptr, len))
    }

    let mut candidates: Vec<(u64, Ipv4Addr)> = Vec::new();
    unsafe {
        let mut cur = aa_buf.as_ptr() as *const IP_ADAPTER_ADDRESSES_LH;
        while !cur.is_null() {
            let adapter = &*cur;
            let if_idx = adapter.Anonymous1.Anonymous.IfIndex;
            if let Some(&route_metric) = default_routes.get(&if_idx) {
                let friendly = wide_to_string(adapter.FriendlyName);
                let desc = wide_to_string(adapter.Description);
                if !is_virtual_adapter_name(&friendly) && !is_virtual_adapter_name(&desc) {
                    let mut ua = adapter.FirstUnicastAddress;
                    while !ua.is_null() {
                        let uref = &*ua;
                        // IpDadStatePreferred == 4 (matches PowerShell AddressState -eq 'Preferred')
                        if uref.DadState == 4
                            && !uref.Address.lpSockaddr.is_null()
                            && (*uref.Address.lpSockaddr).sa_family == AF_INET
                        {
                            let sin = &*(uref.Address.lpSockaddr as *const SOCKADDR_IN);
                            let raw_ip = sin.sin_addr.S_un.S_addr;
                            let v4 = Ipv4Addr::from(u32::from_be(raw_ip));
                            if is_usable_lan_ipv4(v4) {
                                let total_metric =
                                    (route_metric as u64) + (adapter.Ipv4Metric as u64);
                                candidates.push((total_metric, v4));
                                break;
                            }
                        }
                        ua = uref.Next;
                    }
                }
            }
            cur = adapter.Next;
        }
    }

    candidates.sort_by_key(|(metric, _)| *metric);
    candidates.first().map(|(_, ip)| *ip)
}

#[cfg(windows)]
fn detect_physical_lan_ipv4_powershell() -> Option<Ipv4Addr> {
    use std::os::windows::process::CommandExt;
    use std::process::Command;

    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let ps_cmd = concat!(
        "$v = 'Clash|Meta|FlClash|utun|Mihomo|vEthernet|VMware|VirtualBox|Loopback|Radmin|ZeroTier|Tailscale|WireGuard|OpenVPN|Wintun|Docker';",
        "$routes = Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue | ",
        "Where-Object { $_.InterfaceAlias -notmatch $v } | ",
        "Sort-Object { $_.RouteMetric + $_.InterfaceMetric };",
        "foreach ($r in $routes) { ",
        "  $ip = (Get-NetIPAddress -InterfaceIndex $r.InterfaceIndex -AddressFamily IPv4 -ErrorAction SilentlyContinue | ",
        "    Where-Object { $_.AddressState -eq 'Preferred' -and $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '198.18.*' -and $_.IPAddress -notlike '198.19.*' } | ",
        "    Select-Object -First 1).IPAddress; ",
        "  if ($ip) { Write-Output $ip; break } ",
        "}"
    );
    let out = Command::new("powershell")
        .args(["-NoProfile", "-Command", ps_cmd])
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let s = String::from_utf8_lossy(&out.stdout).trim().to_string();
    s.parse::<Ipv4Addr>().ok().filter(|ip| is_usable_lan_ipv4(*ip))
}

/// Fast native Win32 IP Helper physical NIC detection (~1 ms), with PowerShell fallback.
pub fn detect_physical_lan_ipv4() -> Option<Ipv4Addr> {
    #[cfg(windows)]
    {
        detect_physical_lan_ipv4_win32().or_else(detect_physical_lan_ipv4_powershell)
    }
    #[cfg(not(windows))]
    {
        None
    }
}

#[derive(Deserialize)]
struct DohAnswer {
    #[serde(rename = "type")]
    rr_type: Option<u32>,
    data: Option<String>,
}

#[derive(Deserialize)]
struct DohResponse {
    #[serde(rename = "Answer")]
    answer: Option<Vec<DohAnswer>>,
}

/// Parse an AliDNS JSON DoH response, picking the first valid non-Fake-IP A record (type=1).
pub fn parse_alidns_doh_json(body: &str) -> Option<Ipv4Addr> {
    let parsed: DohResponse = serde_json::from_str(body).ok()?;
    for ans in parsed.answer.unwrap_or_default() {
        if ans.rr_type == Some(1) {
            if let Some(ref d) = ans.data {
                let trimmed = d.trim();
                if let Ok(v4) = trimmed.parse::<Ipv4Addr>() {
                    if !is_fake_ip(trimmed) {
                        return Some(v4);
                    }
                }
            }
        }
    }
    None
}

fn build_doh_client(lan_ip: Ipv4Addr) -> Option<reqwest::blocking::Client> {
    reqwest::blocking::Client::builder()
        .no_proxy()
        .local_address(IpAddr::V4(lan_ip))
        .connect_timeout(Duration::from_secs(4))
        .timeout(Duration::from_secs(5))
        .pool_max_idle_per_host(4)
        .build()
        .ok()
}

fn resolve_single_with_client(client: &reqwest::blocking::Client, host: &str) -> Option<Ipv4Addr> {
    let resp = client
        .get("https://223.5.5.5/resolve")
        .query(&[("name", host), ("type", "A")])
        .send()
        .ok()?;
    if !resp.status().is_success() {
        return None;
    }
    let body = resp.text().ok()?;
    parse_alidns_doh_json(&body)
}

/// Trait allowing deterministic unit testing of `DirectNetManager` without network I/O.
pub trait DirectNetProbe: Send + Sync {
    fn system_dns_is_fake_ip(&self) -> bool;
    fn detect_physical_lan_ipv4(&self) -> Option<Ipv4Addr>;
    fn batch_resolve(&self, hosts: &[&str], lan_ip: Ipv4Addr) -> HashMap<String, Ipv4Addr>;
    fn resolve_one(&self, host: &str, lan_ip: Ipv4Addr) -> Option<Ipv4Addr>;
}

pub struct LiveDirectProbe;

impl DirectNetProbe for LiveDirectProbe {
    fn system_dns_is_fake_ip(&self) -> bool {
        system_dns_is_fake_ip()
    }

    fn detect_physical_lan_ipv4(&self) -> Option<Ipv4Addr> {
        detect_physical_lan_ipv4()
    }

    fn batch_resolve(&self, hosts: &[&str], lan_ip: Ipv4Addr) -> HashMap<String, Ipv4Addr> {
        let queue = Arc::new(Mutex::new(
            hosts.iter().map(|s| s.to_string()).collect::<Vec<_>>(),
        ));
        let results = Arc::new(Mutex::new(HashMap::new()));
        let deadline = Instant::now() + Duration::from_secs(DOH_BATCH_DEADLINE_SEC);
        let workers = DOH_WORKERS.min(hosts.len().max(1));

        let mut handles = Vec::with_capacity(workers);
        for _ in 0..workers {
            let queue = Arc::clone(&queue);
            let results = Arc::clone(&results);
            handles.push(thread::spawn(move || {
                // One persistent HTTP/TLS client reused per worker thread (matches Python's worker TLS session reuse).
                let Some(client) = build_doh_client(lan_ip) else {
                    return;
                };
                loop {
                    if Instant::now() >= deadline {
                        break;
                    }
                    let host = {
                        let mut q = queue.lock().unwrap();
                        q.pop()
                    };
                    let Some(h) = host else {
                        break;
                    };
                    if let Some(ip) = resolve_single_with_client(&client, &h) {
                        results.lock().unwrap().insert(h, ip);
                    }
                }
            }));
        }

        for h in handles {
            let _ = h.join();
        }
        Arc::try_unwrap(results)
            .ok()
            .map(|m| m.into_inner().unwrap())
            .unwrap_or_default()
    }

    fn resolve_one(&self, host: &str, lan_ip: Ipv4Addr) -> Option<Ipv4Addr> {
        let client = build_doh_client(lan_ip)?;
        resolve_single_with_client(&client, host)
    }
}

struct DirectState {
    initialized: bool,
    retry_after: Option<Instant>,
    lan_ip: Option<Ipv4Addr>,
    host_ip_map: HashMap<String, Ipv4Addr>,
}

pub struct DirectNetManager {
    state: RwLock<DirectState>,
    init_lock: Mutex<()>,
    probe: Arc<dyn DirectNetProbe>,
}

impl DirectNetManager {
    pub fn with_probe(probe: Arc<dyn DirectNetProbe>) -> Self {
        Self {
            state: RwLock::new(DirectState {
                initialized: false,
                retry_after: None,
                lan_ip: None,
                host_ip_map: HashMap::new(),
            }),
            init_lock: Mutex::new(()),
            probe,
        }
    }

    pub fn global() -> &'static Arc<DirectNetManager> {
        static INSTANCE: OnceLock<Arc<DirectNetManager>> = OnceLock::new();
        INSTANCE.get_or_init(|| Arc::new(DirectNetManager::with_probe(Arc::new(LiveDirectProbe))))
    }

    pub fn reset_retry_cooldown(&self) {
        let mut st = self.state.write().unwrap();
        st.retry_after = None;
    }

    /// Mirrors `api/direct_net.py::ensure_direct_bypass_ready`.
    pub fn ensure_ready(&self) -> (Option<Ipv4Addr>, usize) {
        if env::var("CHAOXING_DISABLE_DIRECT_BYPASS").ok().as_deref() == Some("1") {
            return (None, 0);
        }
        let _guard = self.init_lock.lock().unwrap();
        {
            let st = self.state.read().unwrap();
            if st.initialized {
                return (st.lan_ip, st.host_ip_map.len());
            }
            if let Some(until) = st.retry_after {
                if Instant::now() < until {
                    return (None, 0);
                }
            }
        }

        if !self.probe.system_dns_is_fake_ip() {
            let mut st = self.state.write().unwrap();
            st.initialized = true;
            st.retry_after = None;
            return (None, 0);
        }

        let Some(lan_ip) = self.probe.detect_physical_lan_ipv4() else {
            let mut st = self.state.write().unwrap();
            st.retry_after = Some(Instant::now() + Duration::from_secs(FAIL_RETRY_COOLDOWN_SEC));
            log_warn(&format!(
                "[直连加速] 检测到代理 Fake-IP (198.18.x.x)，但暂未识别到物理网卡 IPv4，将于 {}s 后重试",
                FAIL_RETRY_COOLDOWN_SEC
            ));
            return (None, 0);
        };

        let resolved = self.probe.batch_resolve(CHAOXING_DIRECT_HOSTS, lan_ip);
        if !resolved.is_empty() {
            let cnt = resolved.len();
            let mut st = self.state.write().unwrap();
            for (k, v) in resolved {
                st.host_ip_map.insert(k.to_ascii_lowercase(), v);
            }
            st.lan_ip = Some(lan_ip);
            st.initialized = true;
            st.retry_after = None;
            log_info(&format!(
                "[直连加速] 检测到代理 Fake-IP (198.18.x.x)，已自动绑定物理网卡 {} + 阿里 DoH 国内直连 {} 个超星域名",
                lan_ip, cnt
            ));
            return (Some(lan_ip), cnt);
        }

        let mut st = self.state.write().unwrap();
        st.retry_after = Some(Instant::now() + Duration::from_secs(FAIL_RETRY_COOLDOWN_SEC));
        log_warn(&format!(
            "[直连加速] 检测到代理 Fake-IP (198.18.x.x)，物理网卡 {} 阿里 DoH 解析暂未返回结果，将于 {}s 后重试",
            lan_ip, FAIL_RETRY_COOLDOWN_SEC
        ));
        (None, 0)
    }

    pub fn is_active(&self) -> bool {
        let st = self.state.read().unwrap();
        st.initialized && st.lan_ip.is_some() && !st.host_ip_map.is_empty()
    }

    pub fn is_initialized(&self) -> bool {
        if env::var("CHAOXING_DISABLE_DIRECT_BYPASS").ok().as_deref() == Some("1") {
            return true;
        }
        self.state.read().unwrap().initialized
    }

    pub fn lan_ip(&self) -> Option<Ipv4Addr> {
        self.state.read().unwrap().lan_ip
    }

    pub fn host_ip_snapshot(&self) -> BTreeMap<String, Ipv4Addr> {
        let st = self.state.read().unwrap();
        st.host_ip_map
            .iter()
            .map(|(k, v)| (k.clone(), *v))
            .collect()
    }

    /// Resolve a host via cached DoH table or on-demand AliDNS DoH if it's `*.chaoxing.com`.
    pub fn resolve_chaoxing_host(&self, host: &str) -> Option<Ipv4Addr> {
        let hlow = host.trim().to_ascii_lowercase();
        let lan_ip = {
            let st = self.state.read().unwrap();
            if let Some(&ip) = st.host_ip_map.get(&hlow) {
                return Some(ip);
            }
            st.lan_ip
        }?;
        if is_chaoxing_host(&hlow) {
            if let Some(ip) = self.probe.resolve_one(&hlow, lan_ip) {
                let mut st = self.state.write().unwrap();
                st.host_ip_map.insert(hlow, ip);
                return Some(ip);
            }
        }
        None
    }

    /// Mirrors `api/direct_net.py::get_chromium_host_resolver_arg`.
    pub fn chromium_host_resolver_arg(&self) -> Option<String> {
        let (lan_ip, cnt) = self.ensure_ready();
        if lan_ip.is_none() || cnt == 0 {
            return None;
        }
        let snap = self.host_ip_snapshot();
        if snap.is_empty() {
            return None;
        }
        let rules: Vec<String> = snap
            .into_iter()
            .map(|(host, ip)| format!("MAP {host} {ip}"))
            .collect();
        Some(format!("--host-resolver-rules={}", rules.join(", ")))
    }
}

/// Custom `reqwest::dns::Resolve` injecting domestic DoH IPv4 for `*.chaoxing.com`
/// while preserving exact TLS SNI & hostname verification.
pub struct DirectDnsResolver {
    manager: Arc<DirectNetManager>,
}

impl DirectDnsResolver {
    pub fn new(manager: Arc<DirectNetManager>) -> Self {
        Self { manager }
    }
}

impl Resolve for DirectDnsResolver {
    fn resolve(&self, name: Name) -> Resolving {
        let host = name.as_str().to_string();
        let manager = Arc::clone(&self.manager);
        Box::pin(async move {
            if let Some(v4) = manager.resolve_chaoxing_host(&host) {
                let addrs: Addrs = Box::new(std::iter::once(SocketAddr::new(IpAddr::V4(v4), 0)));
                return Ok(addrs);
            }
            let resolved: Vec<SocketAddr> = (host.as_str(), 0u16)
                .to_socket_addrs()
                .map_err(|e| Box::new(e) as Box<dyn std::error::Error + Send + Sync>)?
                .collect();
            let addrs: Addrs = Box::new(resolved.into_iter());
            Ok(addrs)
        })
    }
}
