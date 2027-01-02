# -*- coding: utf-8 -*-
"""FlClash TUN Fake-IP 检测、物理网卡绑定与 AliDNS DoH 直连超星单测。"""
import os
import unittest
from unittest.mock import Mock, patch

from api import direct_net


class DirectNetTests(unittest.TestCase):
    def setUp(self):
        self._saved = (
            direct_net._INITIALIZED,
            direct_net._INSTALLED_HOOK,
            direct_net._RETRY_AFTER,
            direct_net._LAN_IP,
            dict(direct_net._HOST_IP_MAP),
            direct_net.urllib3_conn.create_connection,
        )
        direct_net._INITIALIZED = False
        direct_net._INSTALLED_HOOK = False
        direct_net._RETRY_AFTER = 0.0
        direct_net._LAN_IP = None
        direct_net._HOST_IP_MAP.clear()
        direct_net.set_thread_bypass(False)

    def tearDown(self):
        (
            direct_net._INITIALIZED,
            direct_net._INSTALLED_HOOK,
            direct_net._RETRY_AFTER,
            direct_net._LAN_IP,
            old_map,
            old_conn,
        ) = self._saved
        direct_net._HOST_IP_MAP.clear()
        direct_net._HOST_IP_MAP.update(old_map)
        direct_net.urllib3_conn.create_connection = old_conn
        direct_net.set_thread_bypass(False)
        os.environ.pop("CHAOXING_DISABLE_DIRECT_BYPASS", None)

    def test_is_fake_ip_covers_rfc2544_clash_range(self):
        self.assertTrue(direct_net.is_fake_ip("198.18.0.1"))
        self.assertTrue(direct_net.is_fake_ip("198.19.255.254"))
        self.assertFalse(direct_net.is_fake_ip("198.20.0.1"))
        self.assertFalse(direct_net.is_fake_ip("114.114.114.114"))
        self.assertFalse(direct_net.is_fake_ip("invalid"))

    def test_disable_env_flag_short_circuits_probe(self):
        os.environ["CHAOXING_DISABLE_DIRECT_BYPASS"] = "1"
        with patch.object(direct_net, "_system_dns_is_fake_ip", side_effect=AssertionError("不应探测")):
            self.assertEqual(direct_net.ensure_direct_bypass_ready(), (None, 0))

    def test_normal_dns_leaves_connection_hook_untouched(self):
        with patch.object(direct_net, "_system_dns_is_fake_ip", return_value=False), \
                patch.object(direct_net, "_detect_physical_lan_ipv4", side_effect=AssertionError("不应查网卡")):
            self.assertEqual(direct_net.ensure_direct_bypass_ready(), (None, 0))
            self.assertFalse(direct_net._INSTALLED_HOOK)
            self.assertIsNone(direct_net.get_chromium_host_resolver_arg())

    def test_fake_ip_activates_physical_lan_alidns_doh_and_chromium_rules(self):
        def fake_doh(host, lan_ip):
            self.assertEqual(lan_ip, "192.168.1.50")
            return "42.202.130.10" if host.endswith(".chaoxing.com") else None

        with patch.object(direct_net, "_system_dns_is_fake_ip", return_value=True), \
                patch.object(direct_net, "_detect_physical_lan_ipv4", return_value="192.168.1.50"), \
                patch.object(direct_net, "_resolve_via_alidns_doh", side_effect=fake_doh):
            lan_ip, cnt = direct_net.ensure_direct_bypass_ready()
            self.assertEqual(lan_ip, "192.168.1.50")
            self.assertEqual(cnt, len(direct_net._CHAOXING_DIRECT_HOSTS))
            self.assertTrue(direct_net._INSTALLED_HOOK)

            arg = direct_net.get_chromium_host_resolver_arg()
            self.assertIsNotNone(arg)
            self.assertTrue(arg.startswith("--host-resolver-rules="))
            for must_host in ("passport2.chaoxing.com", "mooc1.chaoxing.com", "detect.chaoxing.com", "fanyapbl.fy.chaoxing.com"):
                self.assertIn(f"MAP {must_host} 42.202.130.10", arg)

    def test_patched_create_connection_binds_source_ip_only_when_tls_active(self):
        direct_net._LAN_IP = "192.168.1.50"
        direct_net._HOST_IP_MAP["mooc1.chaoxing.com"] = "42.202.130.11"
        captured = []

        def fake_orig(address, *args, **kwargs):
            captured.append((address, dict(kwargs)))
            return "CONN"

        with patch.object(direct_net, "_ORIG_CREATE_CONN", side_effect=fake_orig), \
                patch.object(direct_net, "_resolve_via_alidns_doh", return_value="42.202.130.99"):
            # 线程标志关闭时原样放行
            direct_net.set_thread_bypass(False)
            direct_net._patched_create_connection(("mooc1.chaoxing.com", 443))
            self.assertEqual(captured[-1][0], ("mooc1.chaoxing.com", 443))
            self.assertNotIn("source_address", captured[-1][1])

            # 线程标志开启：命中缓存域 -> 替换真实 IP + 绑定物理网卡源地址
            direct_net.set_thread_bypass(True)
            direct_net._patched_create_connection(("mooc1.chaoxing.com", 443))
            self.assertEqual(captured[-1][0], ("42.202.130.11", 443))
            self.assertEqual(captured[-1][1].get("source_address"), ("192.168.1.50", 0))

            # 未预缓存的冷门 *.chaoxing.com 子域按需 DoH 解析并缓存
            direct_net._patched_create_connection(("newsub.chaoxing.com", 443))
            self.assertEqual(captured[-1][0], ("42.202.130.99", 443))
            self.assertEqual(direct_net._HOST_IP_MAP.get("newsub.chaoxing.com"), "42.202.130.99")

            # 非超星外网域名不被拦截
            direct_net._patched_create_connection(("example.com", 443))
            self.assertEqual(captured[-1][0], ("example.com", 443))
            self.assertNotIn("source_address", captured[-1][1])

    def test_alidns_doh_ignores_fake_ip_and_closes_session(self):
        fake_sess = Mock()
        fake_resp = Mock(status_code=200)
        fake_resp.json.return_value = {
            "Answer": [
                {"type": 1, "data": "198.18.0.22"},
                {"type": 1, "data": "42.202.130.88"},
            ]
        }
        fake_sess.get.return_value = fake_resp
        with patch.object(direct_net.requests, "Session", return_value=fake_sess):
            ip = direct_net._resolve_via_alidns_doh("mooc1.chaoxing.com", "192.168.1.50")
        self.assertEqual(ip, "42.202.130.88")
        fake_sess.close.assert_called_once()

    def test_first_probe_failure_does_not_permanently_lock_out_bypass(self):
        # 首次探测物理网卡失败：不得永久置位 _INITIALIZED，冷却到期后允许重试并恢复直连
        with patch.object(direct_net, "_system_dns_is_fake_ip", return_value=True), \
                patch.object(direct_net, "_detect_physical_lan_ipv4", side_effect=[None, "192.168.1.50"]), \
                patch.object(direct_net, "_resolve_via_alidns_doh", return_value="42.202.130.10"):
            self.assertEqual(direct_net.ensure_direct_bypass_ready(), (None, 0))
            self.assertFalse(direct_net._INITIALIZED)
            self.assertGreater(direct_net._RETRY_AFTER, 0.0)
            # 模拟冷却期已过，再次调用成功激活
            direct_net._RETRY_AFTER = 0.0
            lan_ip, cnt = direct_net.ensure_direct_bypass_ready()
            self.assertEqual(lan_ip, "192.168.1.50")
            self.assertEqual(cnt, len(direct_net._CHAOXING_DIRECT_HOSTS))
            self.assertTrue(direct_net._INITIALIZED)
            self.assertTrue(direct_net.is_direct_bypass_active())

    def test_cxcaptcha_uses_bypass_capable_session_and_exit_ip_guard_skips_proxy_probe(self):
        import tempfile
        from api.captcha import CxCaptcha
        from api.cookies import SessionManager, _Session
        from api.device_profile import check_exit_ip_guard

        SessionManager.clear()
        cap = CxCaptcha("UA", "a=1", ocr=None)
        try:
            self.assertIsInstance(cap.s, _Session)
            self.assertFalse(cap.s.trust_env)
            self.assertEqual(cap.s.proxies, {})
        finally:
            cap.close()

        # Fake-IP 物理网卡直连已就绪时，check_exit_ip_guard 跳过走代理的 ipinfo 探针且不写 _ip_history.json
        with tempfile.TemporaryDirectory() as td, \
                patch.object(direct_net, "ensure_direct_bypass_ready", return_value=("10.20.2.247", 11)):
            sess = SessionManager.get_session()
            with patch.object(sess, "get", side_effect=AssertionError("TUN直连下不应请求代理探针")):
                guard = check_exit_ip_guard(sess, "acc1", td, record=True)
            self.assertEqual(guard["ip"], "10.20.2.247")
            self.assertEqual(guard["country"], "CN")
            self.assertEqual(guard["warnings"], [])
            self.assertFalse(os.path.exists(os.path.join(td, "_ip_history.json")))
        SessionManager.clear()


if __name__ == "__main__":
    unittest.main()
