# -*- coding: utf-8 -*-
"""对齐 Samueli924/chaoxing 单课多线程、宽字符防折行、无人工核对自动接续与滑块 examcheck 判定回归测试。"""
import json
import sys
import threading
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main  # noqa: E402
from api import browser_video as video  # noqa: E402
from api import direct_net  # noqa: E402
from api import exam as exam_mod  # noqa: E402
from api import logger as logger_mod  # noqa: E402
from api.exceptions import BrowserStudyStopped  # noqa: E402


class UpstreamAlignmentTests(unittest.TestCase):
    def test_inline_progress_fits_cjk_display_width_without_wrapping(self):
        long_line = (
            "[静默后台进度] 4.1习近平法治思想是新时代全面依法治国必须长期坚持的指导思想.mp4 "
            "|############--------|  66.8% (06:21/09:30)"
        )
        fitted = logger_mod._fit_terminal_width(long_line, 96)
        self.assertLessEqual(logger_mod._display_width(fitted), 96)
        self.assertIn("66.8% (06:21/09:30)", fitted)
        self.assertIn("…", fitted)

    def test_direct_net_includes_captcha_and_ananas_cdn_hosts(self):
        hosts = set(direct_net._CHAOXING_DIRECT_HOSTS)
        for required in (
            "captcha.chaoxing.com",
            "captcha-b.chaoxing.com",
            "mooc1-api.chaoxing.com",
            "p.ananas.chaoxing.com",
            "s1.ananas.chaoxing.com",
        ):
            self.assertIn(required, hosts)

    def test_auto_mode_browser_failure_falls_back_to_protocol_without_manual_stop(self):
        client = main.Chaoxing.__new__(main.Chaoxing)
        client.kwargs = {"video_mode": "auto", "browser_headless": True, "face_auto_capture": False}
        client.rate_limiter = Mock()
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = dict(
            status="success", duration=60, dtoken="dt1", crc="c1", key="k1", playTime=30000
        )
        with patch.object(main.SessionManager, "get_session", return_value=session), \
                patch.object(client, "get_fid", return_value="1"), \
                patch.object(client, "_refresh_video_status", return_value={"dtoken": "dt2", "duration": 60, "playTime": 40}), \
                patch.object(video, "study_video_in_browser", return_value=False) as br_mock, \
                patch.object(client, "video_progress_log", return_value=(True, 200)) as log_mock:
            res = client.study_video(
                {"courseId": "1", "clazzId": "2", "cpi": "3"},
                {"objectid": "obj1", "jobid": "j1", "name": "4.1测试.mp4", "playTime": 0},
                {"playingCapture": "1", "knowledgeid": "k1"},
            )
            self.assertEqual(res, main.StudyResult.SUCCESS)
            br_mock.assert_called_once()
            log_mock.assert_called()

    def test_browser_video_exits_early_on_90s_stall_instead_of_16min_timeout(self):
        clock = [0.0]
        page = Mock()
        page.goto.return_value = SimpleNamespace(ok=True, status=200)
        page.reload.return_value = None
        ctx = Mock()
        ctx.new_page.return_value = page
        browser = Mock()

        def wait(seconds=0):
            clock[0] += seconds
            if clock[0] > 400:
                self.fail("停滞检测未及时退出")

        with ExitStack() as stack:
            stack.enter_context(patch("playwright.sync_api.sync_playwright", return_value=nullcontext(Mock())))
            stack.enter_context(patch("api.browser_stealth.launch_browser_with_fallback", return_value=browser))
            stack.enter_context(patch("api.browser_stealth.create_stealth_context", return_value=ctx))
            stack.enter_context(patch("api.exam.cookies_from_session", return_value=[{}]))
            stack.enter_context(patch("api.browser_video.time", new=SimpleNamespace(monotonic=lambda: clock[0])))
            stack.enter_context(patch("api.browser_video.wait_or_cancel", side_effect=wait))
            stack.enter_context(patch("api.browser_video.build_study_navigation_url", return_value="about:blank"))
            stack.enter_context(patch("api.browser_video._switch_to_job_card_tab"))
            stack.enter_context(patch("api.browser_video._detect_study_page_error", return_value=""))
            stack.enter_context(patch("api.browser_video._find_face_prompt", return_value=None))
            stack.enter_context(patch("api.browser_video._is_job_finished_in_dom", return_value=False))
            stack.enter_context(patch("api.browser_video._try_solve_inline_quiz"))
            stack.enter_context(patch("api.logger.emit_inline_progress"))
            stack.enter_context(patch("api.logger.clear_inline_progress"))
            stack.enter_context(
                patch(
                    "api.browser_video._ensure_video_playing",
                    return_value={"found": True, "ended": False, "currentTime": 381.0, "duration": 570.0, "paused": False},
                )
            )
            state = {}
            ok = video.study_video_in_browser(
                Mock(),
                Mock(),
                {"courseId": "a", "clazzId": "b", "cpi": "c"},
                {"name": "4.1卡住视频.mp4"},
                {"knowledgeid": "k"},
                course_enc="enc1",
                estimated_duration=1800,
                out_state=state,
            )
        self.assertFalse(ok)
        self.assertEqual(state.get("reason"), "stalled")
        self.assertLess(clock[0], 250.0)
        page.reload.assert_called_once()

    def test_face_wait_over_90s_does_not_trigger_false_stall_reload(self):
        clock = [0.0]
        page = Mock()
        page.goto.return_value = SimpleNamespace(ok=True, status=200)
        ctx = Mock()
        ctx.new_page.return_value = page
        browser = Mock()

        def wait(seconds=0):
            clock[0] += seconds
            if clock[0] > 400:
                self.fail("测试超时")

        # 前 120s 处于人脸识别等待，之后弹窗消失并恢复正常播完确认
        def fake_face(_page):
            return page if clock[0] < 120.0 else None

        def fake_finished(_page, _oid, _jid):
            return clock[0] >= 128.0

        with ExitStack() as stack:
            stack.enter_context(patch("playwright.sync_api.sync_playwright", return_value=nullcontext(Mock())))
            stack.enter_context(patch("api.browser_stealth.launch_browser_with_fallback", return_value=browser))
            stack.enter_context(patch("api.browser_stealth.create_stealth_context", return_value=ctx))
            stack.enter_context(patch("api.exam.cookies_from_session", return_value=[{}]))
            stack.enter_context(patch("api.browser_video.time", new=SimpleNamespace(monotonic=lambda: clock[0])))
            stack.enter_context(patch("api.browser_video.wait_or_cancel", side_effect=wait))
            stack.enter_context(patch("api.browser_video.build_study_navigation_url", return_value="about:blank"))
            stack.enter_context(patch("api.browser_video._switch_to_job_card_tab"))
            stack.enter_context(patch("api.browser_video._beep_alert"))
            stack.enter_context(patch("api.browser_video._detect_study_page_error", return_value=""))
            stack.enter_context(patch("api.browser_video._find_face_prompt", side_effect=fake_face))
            stack.enter_context(patch("api.browser_video._is_job_finished_in_dom", side_effect=fake_finished))
            stack.enter_context(patch("api.browser_video._try_solve_inline_quiz"))
            stack.enter_context(patch("api.logger.emit_inline_progress"))
            stack.enter_context(patch("api.logger.clear_inline_progress"))
            stack.enter_context(
                patch(
                    "api.browser_video._ensure_video_playing",
                    return_value={"found": True, "ended": False, "currentTime": 10.0, "duration": 60.0, "paused": False},
                )
            )
            state = {}
            ok = video.study_video_in_browser(
                Mock(),
                Mock(),
                {"courseId": "a", "clazzId": "b", "cpi": "c"},
                {"name": "人脸等待测试.mp4"},
                {"knowledgeid": "k"},
                course_enc="enc1",
                headless=False,
                face_auto_capture=False,
                face_wait_timeout=300,
                estimated_duration=60,
                out_state=state,
            )
        self.assertTrue(ok)
        self.assertEqual(state.get("reason"), "finished")
        page.reload.assert_not_called()

    def test_auto_mode_stops_on_face_timeout_and_page_error_without_protocol_fallback(self):
        for reason in ("face_timeout", "page_error"):
            client = main.Chaoxing.__new__(main.Chaoxing)
            client.kwargs = {"video_mode": "auto", "browser_headless": True, "face_auto_capture": False}
            client.rate_limiter = Mock()
            session = Mock()
            session.get.return_value.status_code = 200
            session.get.return_value.json.return_value = dict(
                status="success", duration=60, dtoken="dt1", crc="c1", key="k1", playTime=0
            )

            def fake_browser(*_a, **kw):
                if isinstance(kw.get("out_state"), dict):
                    kw["out_state"]["reason"] = reason
                return False

            with patch.object(main.SessionManager, "get_session", return_value=session), \
                    patch.object(client, "get_fid", return_value="1"), \
                    patch.object(video, "study_video_in_browser", side_effect=fake_browser), \
                    patch.object(client, "video_progress_log") as log_mock:
                with self.assertRaises(BrowserStudyStopped):
                    client.study_video(
                        {"courseId": "1", "clazzId": "2", "cpi": "3"},
                        {"objectid": "obj1", "jobid": "j1", "name": "人脸阻断测试.mp4", "playTime": 0},
                        {"playingCapture": "1", "knowledgeid": "k1"},
                    )
                log_mock.assert_not_called()

    def test_auto_mode_start_face_failure_does_not_bypass_into_protocol(self):
        client = main.Chaoxing.__new__(main.Chaoxing)
        client.kwargs = {"video_mode": "auto", "browser_headless": True, "face_auto_capture": False}
        client.rate_limiter = Mock()
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = dict(
            status="success", duration=60, dtoken="dt1", crc="c1", key="k1", playTime=0
        )
        with patch.object(main.SessionManager, "get_session", return_value=session), \
                patch.object(client, "get_fid", return_value="1"), \
                patch.object(video, "verify_start_face_and_handoff", return_value="failed"), \
                patch.object(client, "video_progress_log") as log_mock:
            with self.assertRaises(BrowserStudyStopped):
                client.study_video(
                    {"courseId": "1", "clazzId": "2", "cpi": "3"},
                    {"objectid": "obj1", "jobid": "j1", "name": "起播人脸阻断.mp4", "playTime": 0},
                    {"startCapture": "1", "knowledgeid": "k1"},
                )
            log_mock.assert_not_called()

    def test_direct_net_reuses_worker_doh_session_and_closes_after_batch(self):
        saved = (
            direct_net._INITIALIZED,
            direct_net._INSTALLED_HOOK,
            direct_net._RETRY_AFTER,
            direct_net._LAN_IP,
            dict(direct_net._HOST_IP_MAP),
            direct_net.urllib3_conn.create_connection,
        )
        created = []

        def make_sess():
            s = Mock()
            resp = Mock(status_code=200)
            resp.json.return_value = {"Answer": [{"type": 1, "data": "42.202.130.10"}]}
            s.get.return_value = resp
            created.append(s)
            return s

        try:
            direct_net._INITIALIZED = False
            direct_net._INSTALLED_HOOK = False
            direct_net._RETRY_AFTER = 0.0
            direct_net._LAN_IP = None
            direct_net._HOST_IP_MAP.clear()
            with patch.object(direct_net, "_system_dns_is_fake_ip", return_value=True), \
                    patch.object(direct_net, "_detect_physical_lan_ipv4", return_value="192.168.1.50"), \
                    patch.object(direct_net.requests, "Session", side_effect=make_sess):
                lan_ip, cnt = direct_net.ensure_direct_bypass_ready()
            self.assertEqual(lan_ip, "192.168.1.50")
            self.assertEqual(cnt, len(direct_net._CHAOXING_DIRECT_HOSTS))
            self.assertLess(len(created), len(direct_net._CHAOXING_DIRECT_HOSTS))
            for s in created:
                s.close.assert_called_once()
        finally:
            (
                direct_net._INITIALIZED,
                direct_net._INSTALLED_HOOK,
                direct_net._RETRY_AFTER,
                direct_net._LAN_IP,
                old_map,
                old_conn,
            ) = saved
            direct_net._HOST_IP_MAP.clear()
            direct_net._HOST_IP_MAP.update(old_map)
            direct_net.urllib3_conn.create_connection = old_conn

    def test_logger_ellipsis_width_and_multithread_inline_progress_safety(self):
        long_line = "[静默后台进度] " + ("一二三四五六七八九十" * 6) + " |##########----------| 50.0% (05:00/10:00)"
        fitted = logger_mod._fit_terminal_width(long_line, 80)
        # 即使终端将 "…" 视作 2 列宽，总宽也不得超过 80
        wide_ellipsis_len = logger_mod._display_width(fitted) + fitted.count("…")
        self.assertLessEqual(wide_ellipsis_len, 80)

        fake_stream = Mock()
        fake_stream.isatty.return_value = True
        errors = []

        def worker(idx):
            try:
                for step in range(20):
                    logger_mod.emit_inline_progress(f"[进度] 任务{idx} |###---| {step}%")
                    logger_mod.clear_inline_progress()
            except Exception as exc:
                errors.append(exc)

        with patch.object(logger_mod, "tqdm_stream", fake_stream), \
                patch.object(logger_mod, "_INLINE_VT_ENABLED", True):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(errors, [])

    def test_enter_exam_reports_examcheck_block_on_first_attempt_after_captcha_pass(self):
        handlers = {}
        page = Mock()
        page.url = "https://mooc1.chaoxing.com/exam-ans/exam/test/examcode/examnotes"
        page.locator.return_value.count.return_value = 0

        def on_ev(name, fn):
            handlers[name] = fn

        page.on.side_effect = on_ev

        auto = exam_mod.ExamAutomator(Mock(), {"captcha_max_attempts": 9, "headless": True})

        def fake_drag(_p, _target):
            on_resp = handlers.get("response")
            self.assertIsNotNone(on_resp)
            r1 = Mock()
            r1.url = "https://captcha.chaoxing.com/captcha/v1/check/verification/result?callback=cb"
            r1.text.return_value = 'cb({"error":0,"msg":"ok","result":true})'
            on_resp(r1)
            r2 = Mock()
            r2.url = "https://mooc1.chaoxing.com/exam-ans/exam/test/examcheck?view=json"
            r2.text.return_value = json.dumps(
                {"status": False, "msg": "该考试教师已设置章节任务点未完成100%，不能参加考试"},
                ensure_ascii=False,
            )
            on_resp(r2)

        with patch.object(auto, "_begin_exam"), \
                patch.object(auto, "_dismiss_continue", return_value=False), \
                patch.object(auto, "_detect_exam_face_prompt", return_value=False), \
                patch.object(auto, "_body_text", return_value="考试说明"), \
                patch.object(auto, "_solve_captcha", return_value=(110, (110, 0.97, 0.9, 110, 4, 22, 320, 160, "opencv"))) as solve_mock, \
                patch.object(auto, "_drag_to", side_effect=fake_drag) as drag_mock:
            ok, reason = auto._enter_exam(page, page.url)

        self.assertFalse(ok)
        self.assertIn("章节任务点未完成100%", reason)
        solve_mock.assert_called_once()
        drag_mock.assert_called_once()
        removed_events = [c.args[0] for c in page.remove_listener.call_args_list]
        self.assertIn("dialog", removed_events)
        self.assertIn("response", removed_events)

    def test_enter_exam_accepts_string_false_status_from_examcheck(self):
        handlers = {}
        page = Mock()
        page.url = "https://mooc1.chaoxing.com/exam-ans/exam/test/examcode/examnotes"
        page.locator.return_value.count.return_value = 0
        page.on.side_effect = lambda name, fn: handlers.__setitem__(name, fn)
        auto = exam_mod.ExamAutomator(Mock(), {"captcha_max_attempts": 3, "headless": True})

        def fake_drag(_p, _target):
            r = Mock()
            r.url = "https://mooc1.chaoxing.com/exam-ans/exam/test/examcheck"
            r.text.return_value = json.dumps({"status": "false", "msg": "任务点未完成100%，不能参加考试"}, ensure_ascii=False)
            handlers["response"](r)

        with patch.object(auto, "_begin_exam"), \
                patch.object(auto, "_dismiss_continue", return_value=False), \
                patch.object(auto, "_detect_exam_face_prompt", return_value=False), \
                patch.object(auto, "_body_text", return_value="考试说明"), \
                patch.object(auto, "_solve_captcha", return_value=(110, (110, 0.97, 0.9, 110, 4, 22, 320, 160, "opencv"))), \
                patch.object(auto, "_drag_to", side_effect=fake_drag):
            ok, reason = auto._enter_exam(page, page.url)

        self.assertFalse(ok)
        self.assertIn("任务点未完成100%", reason)
        self.assertEqual(page.remove_listener.call_count, 2)


if __name__ == "__main__":
    unittest.main()
