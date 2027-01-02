# -*- coding: utf-8 -*-
"""2026-12-28 防风控清零、终端去特征、人脸联动与严格单课串行回归测试。"""
import configparser
import os
import unittest
from unittest.mock import Mock, patch

import main as main_mod
from api import base
from api.base import Account, Chaoxing, StudyResult
from api.browser_video import (
    build_study_navigation_url,
    detect_face_prompt,
    study_video_in_browser,
)
from api.config import GlobalConst as gc
from api.cookies import SessionManager
from api.decode import _extract_job_info, decode_course_point, extract_course_enc
from api.video_quiz import VideoQuizSolver


class AntiDetectTests(unittest.TestCase):
    def tearDown(self):
        SessionManager.set_use_env_proxy(False)
        SessionManager.clear()

    def test_session_manager_blocks_env_proxy_by_default(self):
        SessionManager.clear()
        s = SessionManager.get_session()
        self.assertFalse(s.trust_env)
        SessionManager.set_use_env_proxy(True)
        self.assertTrue(SessionManager.get_session().trust_env)
        SessionManager.set_use_env_proxy(False)
        self.assertFalse(SessionManager.get_session().trust_env)

    def test_decode_extracts_school_control_and_face_flags(self):
        cards_data = {
            "defaults": {
                "ktoken": "k",
                "reportTimeInterval": 60,
                "schooldoublespeed": 0,
                "ignoreVideoCtrl": 0,
                "videoAutoPlay": 0,
                "startCapture": 1,
                "playingCapture": 1,
                "captureInterval": 10,
                "silentFaceCapture": 0,
                "chapterCapture": 0,
            }
        }
        info = _extract_job_info(cards_data)
        self.assertEqual(info["schooldoublespeed"], 0)
        self.assertEqual(info["ignoreVideoCtrl"], 0)
        self.assertEqual(info["startCapture"], 1)
        self.assertEqual(info["playingCapture"], 1)
        self.assertEqual(info["captureInterval"], 10)
        self.assertEqual(info["reportTimeInterval"], 60)

    def test_study_video_disables_instant_skip_and_uses_isdrag_sequence(self):
        cx = Chaoxing(account=Account("u", "p"), video_mode="protocol", fast_skip_probe=False)
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {
            "status": "success",
            "duration": 120,
            "dtoken": "dt",
            "key": "",
            "crc": "",
        }
        calls = []

        def fake_log(_sess, _course, _job, _ji, _dt, _dur, _pt, _type, headers=None, _isdrag=3):
            calls.append((_pt, _isdrag))
            return (_pt >= _dur and _isdrag == 4), 200

        clock = [0.0]

        def advance(sec):
            clock[0] += sec

        job_info = {
            "schooldoublespeed": 0,
            "ignoreVideoCtrl": 0,
            "reportTimeInterval": 60,
            "knowledgeid": "123",
        }
        job = {"name": "v", "objectid": "obj1", "playTime": 0}
        with patch.object(SessionManager, "get_session", return_value=session), \
                patch.object(cx, "get_fid", return_value="2469"), \
                patch.object(cx, "video_progress_log", side_effect=fake_log), \
                patch.object(cx, "_send_monitor_heartbeat") as mock_hb, \
                patch("api.video_quiz.VideoQuizSolver"), \
                patch.object(base, "tqdm"), \
                patch.object(base.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(base.time, "time", side_effect=lambda: clock[0]), \
                patch.object(base.time, "sleep", side_effect=advance):
            res = cx.study_video({"courseId": "1"}, job, job_info, _speed=2.0)

        self.assertEqual(res, StudyResult.SUCCESS)
        # 首包必须是 playTime=0, isdrag=0（严禁第 0 秒直接发 duration, isdrag=4）
        self.assertEqual(calls[0], (0, 0))
        # 末包必须是 duration, isdrag=4
        self.assertEqual(calls[-1], (120, 4))
        # 期间至少有常规心跳 isdrag=3 与 monitor 心跳
        self.assertTrue(any(d == 3 for _, d in calls))
        self.assertGreaterEqual(mock_hb.call_count, 1)
        # 学校禁倍速 schooldoublespeed=0 时，120s 视频不能在 60s（2x）就结束
        self.assertGreaterEqual(clock[0], 119.0)

    def test_video_quiz_prepare_does_not_submit_before_start_time(self):
        solver = VideoQuizSolver(None, Mock(), {"clazzId": "1", "courseId": "2"}, {"objectid": "o"})
        quizzes = [{"resourceId": "r1", "startTime": 120, "description": "q", "options": [{"name": "A"}]}]
        with patch.object(solver, "_fetch", return_value=quizzes), \
                patch.object(solver, "_solve") as mock_solve:
            solver.prepare(solve_immediately=False)
            mock_solve.assert_not_called()
            with patch("api.video_quiz.wait_or_cancel"):
                solver.check_due(10)
                mock_solve.assert_not_called()
                solver.check_due(120)
                mock_solve.assert_called_once()

    def test_process_courses_runs_strictly_sequentially(self):
        c1 = {"courseId": "1", "clazzId": "11", "cpi": "1", "title": "课程A"}
        c2 = {"courseId": "2", "clazzId": "22", "cpi": "1", "title": "课程B"}
        order = []

        cx = Mock()

        def fake_points(cid, clazz, cpi):
            return {"points": [{"id": f"{cid}-1", "title": f"C{cid}-1"}, {"id": f"{cid}-2", "title": f"C{cid}-2"}]}

        cx.get_course_point.side_effect = fake_points

        def fake_chapter(_cx, course, point, _speed):
            order.append((course["courseId"], point["id"]))
            return main_mod.ChapterResult.SUCCESS

        with patch.object(main_mod, "process_chapter", side_effect=fake_chapter):
            ok = main_mod.process_courses(cx, [c1, c2], {"speed": 1.0, "jobs": 1, "retry_interval": 0.0, "notopen_action": "continue"})

        self.assertTrue(ok)
        self.assertEqual(order, [("1", "1-1"), ("1", "1-2"), ("2", "2-1"), ("2", "2-2")])

    def test_skip_completed_courses_only_learns_remaining(self):
        c_done = {"courseId": "1", "clazzId": "11", "cpi": "1", "title": "已完成课"}
        c_todo = {"courseId": "2", "clazzId": "22", "cpi": "1", "title": "未完成课"}
        cx = Mock()
        cx.login.return_value = {"status": True}
        cx.get_course_list.return_value = [c_done, c_todo]
        cx.get_platform_job_progress.side_effect = [
            {"11": {"jobFinishCount": 10, "jobCount": 10}, "22": {"jobFinishCount": 3, "jobCount": 10}},
            {"11": {"jobFinishCount": 10, "jobCount": 10}, "22": {"jobFinishCount": 10, "jobCount": 10}},
        ]
        cfg = (
            {"course_list": ["all"], "skip_completed_courses": True, "remedy_rounds": "0"},
            {},
            {},
            {"enabled": False, "exam_only": False},
            None,
        )
        with patch.object(main_mod, "init_config", return_value=cfg), \
                patch.object(main_mod, "init_chaoxing", return_value=cx), \
                patch.object(main_mod, "process_courses", return_value=True) as proc:
            self.assertEqual(main_mod.main(), 0)
        proc.assert_called_once()
        self.assertEqual(proc.call_args.args[1], [c_todo])

    def test_study_work_uses_unified_headers_ua(self):
        cx = Chaoxing(account=Account("u", "p"))
        tiku = Mock(DISABLE=False, COVER_RATE=0.8, SUBMIT_LOW_COVER=False)
        tiku.query_all.return_value = ["A"]
        tiku.get_submit_params.return_value = ""
        cx.tiku = tiku
        fake_resp_get = Mock(status_code=200, url="https://mooc1.chaoxing.com/mooc-ans/api/work", text="<html></html>")
        fake_resp_post = Mock(status_code=200)
        fake_resp_post.json.return_value = {"status": True, "msg": "ok"}
        sess = Mock()
        sess.get.return_value = fake_resp_get
        sess.post.return_value = fake_resp_post
        questions = {
            "questions": [{
                "id": "q1",
                "title": "测试题",
                "type": "single",
                "options": "A 选项1\nB 选项2",
                "answerField": {"answerq1": "", "answertypeq1": "0"},
            }],
        }
        with patch.object(SessionManager, "get_session", return_value=sess), \
                patch("api.base.decode_questions_info", return_value=questions), \
                patch.object(cx, "_check_work_result", return_value=None):
            res = cx.study_work({"courseId": "1", "clazzId": "2"}, {"jobid": "work-1", "enc": "e"}, {"knowledgeid": "3", "ktoken": "k", "cpi": "4"})
        self.assertEqual(res, StudyResult.SUCCESS)
        posted_headers = sess.post.call_args.kwargs["headers"]
        self.assertEqual(posted_headers["User-Agent"], gc.HEADERS["User-Agent"])
        self.assertEqual(posted_headers["sec-ch-ua"], gc.HEADERS["sec-ch-ua"])

    def test_detect_face_prompt_keywords(self):
        self.assertTrue(detect_face_prompt("请正对摄像头进行人脸识别"))
        self.assertTrue(detect_face_prompt("开始采集"))
        self.assertFalse(detect_face_prompt("正在播放章节视频"))

    def test_extract_course_enc_variants(self):
        html_input = '<input type="hidden" id="enc" value="d3edfca24b872cb3cd9e2bb081ca1318"/>'
        html_swapped = '<input value="abcdef0123456789abcdef0123456789" id="enc" type="hidden"/>'
        html_js = '<script>function toOld(){ var enc = "7d50355c0939c590fcdaf79033523c08"; }</script>'
        self.assertEqual(extract_course_enc(html_input), "d3edfca24b872cb3cd9e2bb081ca1318")
        self.assertEqual(extract_course_enc(html_swapped), "abcdef0123456789abcdef0123456789")
        self.assertEqual(extract_course_enc(html_js), "7d50355c0939c590fcdaf79033523c08")
        self.assertEqual(extract_course_enc("<html><body>no enc</body></html>"), "")

    def test_decode_course_point_and_cache_enc(self):
        html = (
            '<html><body>'
            '<input type="hidden" id="enc" value="d3edfca24b872cb3cd9e2bb081ca1318"/>'
            '</body></html>'
        )
        parsed = decode_course_point(html)
        self.assertEqual(parsed["enc"], "d3edfca24b872cb3cd9e2bb081ca1318")
        self.assertEqual(parsed["points"], [])
        self.assertFalse(parsed["hasLocked"])

        cx = Chaoxing(account=Account("u", "p"))
        sess = Mock()
        sess.get.return_value = Mock(status_code=200, text=html)
        with patch.object(SessionManager, "get_session", return_value=sess):
            res = cx.get_course_point("270025338", "161666441", "605196774")
        self.assertEqual(res["enc"], "d3edfca24b872cb3cd9e2bb081ca1318")
        self.assertEqual(
            cx._course_enc_cache.get(("270025338", "161666441")),
            "d3edfca24b872cb3cd9e2bb081ca1318",
        )

    def test_build_study_navigation_url_matches_to_old(self):
        from urllib.parse import parse_qs, urlparse

        url = build_study_navigation_url(
            "1296290246",
            "270025338",
            "161666441",
            "605196774",
            "d3edfca24b872cb3cd9e2bb081ca1318",
            link_time_ms=1700000000000,
        )
        parsed = urlparse(url)
        self.assertEqual(parsed.netloc, "mooc1.chaoxing.com")
        self.assertEqual(parsed.path, "/mycourse/transfer")
        qs = parse_qs(parsed.query)
        self.assertEqual(qs["moocId"], ["270025338"])
        self.assertEqual(qs["clazzid"], ["161666441"])
        self.assertEqual(qs["linkTime"], ["1700000000000"])
        self.assertEqual(qs["ut"], ["s"])
        refer = qs["refer"][0]
        self.assertIn("chapterId=1296290246", refer)
        self.assertIn("courseId=270025338", refer)
        self.assertIn("clazzid=161666441", refer)
        self.assertIn("cpi=605196774", refer)
        self.assertIn("enc=d3edfca24b872cb3cd9e2bb081ca1318", refer)
        self.assertIn("mooc2=1", refer)
        self.assertIn("hidetype=0", refer)
        self.assertIn("fanyaVersion=0", refer)

    def test_study_video_in_browser_fails_fast_on_enc_error(self):
        from contextlib import nullcontext

        cx = Chaoxing(account=Account("u", "p"))
        cx._course_enc_cache[("270025338", "161666441")] = "badenc1234567890"
        fake_page = Mock()
        fake_context = Mock()
        fake_context.new_page.return_value = fake_page
        fake_browser = Mock()
        fake_pw = Mock()

        with patch("playwright.sync_api.sync_playwright", return_value=nullcontext(fake_pw)), \
                patch("api.browser_stealth.launch_browser_with_fallback", return_value=fake_browser), \
                patch("api.browser_stealth.create_stealth_context", return_value=fake_context), \
                patch("api.exam.cookies_from_session", return_value=[{"name": "_uid", "value": "1"}]), \
                patch("api.browser_video._detect_study_page_error", return_value="enc校验失败"), \
                patch("api.browser_video._open_study_via_course_page", return_value=False) as mock_fb, \
                patch("api.browser_video.wait_or_cancel"):
            ok = study_video_in_browser(
                cx,
                Mock(),
                {"courseId": "270025338", "clazzId": "161666441", "cpi": "605196774"},
                {"name": "测试视频", "objectid": "obj1", "jobid": "j1"},
                {"knowledgeid": "1296290246", "cpi": "605196774"},
            )
        self.assertFalse(ok)
        fake_page.goto.assert_called_once()
        goto_url = fake_page.goto.call_args.args[0]
        self.assertIn("/mycourse/transfer?", goto_url)
        self.assertIn("enc%3Dbadenc1234567890", goto_url)
        mock_fb.assert_not_called()  # 拒绝页不得继续跳转

    def test_config_anti_detect_defaults(self):
        """校验 Plan A（jobs=4, video_mode=protocol）速度优先默认配置与核心防风控开关。"""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cp = configparser.ConfigParser(interpolation=None)
        cp.read(os.path.join(root, "config.ini"), encoding="utf-8-sig")
        self.assertEqual(cp.get("common", "speed").strip(), "1")
        self.assertEqual(cp.get("common", "jobs").strip(), "4")
        self.assertEqual(cp.get("common", "use_env_proxy").strip().lower(), "false")
        self.assertEqual(cp.get("common", "skip_completed_courses").strip().lower(), "true")
        self.assertEqual(cp.get("common", "video_mode").strip().lower(), "protocol")
        self.assertEqual(cp.get("common", "browser_headless").strip().lower(), "true")
        self.assertEqual(cp.get("common", "auto_sequential_unlock").strip().lower(), "true")
        self.assertEqual(cp.get("common", "face_auto_capture").strip().lower(), "false")
        self.assertEqual(cp.get("common", "fast_skip_probe").strip().lower(), "false")
        self.assertEqual(cp.get("exam", "exam_min_seconds").strip(), "180")
        self.assertEqual(cp.get("exam", "face_auto_capture").strip().lower(), "false")

    def test_start_capture_only_hands_off_back_to_protocol_after_face(self):
        """仅开启 startCapture 且无 playingCapture 时，应先走起播过脸并切回命令行协议继续播完。"""
        cx = Chaoxing(account=Account("u", "p"), video_mode="auto", fast_skip_probe=False)
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {
            "status": "success",
            "duration": 60,
            "dtoken": "dt1",
            "key": "",
            "crc": "",
        }
        calls = []

        def fake_log(_sess, _course, _job, _ji, _dt, _dur, _pt, _type, headers=None, _isdrag=3):
            calls.append((_pt, _isdrag))
            return (_pt >= _dur and _isdrag == 4), 200

        clock = [0.0]

        def advance(sec):
            clock[0] += sec

        job_info = {
            "startCapture": 1,
            "playingCapture": 0,
            "silentFaceCapture": 0,
            "reportTimeInterval": 60,
            "knowledgeid": "123",
        }
        job = {"name": "起播人脸视频", "objectid": "obj1", "playTime": 0}
        with patch.object(SessionManager, "get_session", return_value=session), \
                patch.object(cx, "get_fid", return_value="2469"), \
                patch.object(cx, "video_progress_log", side_effect=fake_log), \
                patch.object(cx, "_send_monitor_heartbeat"), \
                patch("api.browser_video.verify_start_face_and_handoff", return_value="handoff") as mock_handoff, \
                patch("api.browser_video.study_video_in_browser") as mock_full_browser, \
                patch("api.video_quiz.VideoQuizSolver"), \
                patch.object(base, "tqdm"), \
                patch.object(base.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(base.time, "time", side_effect=lambda: clock[0]), \
                patch.object(base.time, "sleep", side_effect=advance):
            res = cx.study_video({"courseId": "1"}, job, job_info, _speed=1.0)

        self.assertEqual(res, StudyResult.SUCCESS)
        mock_handoff.assert_called_once()
        mock_full_browser.assert_not_called()
        self.assertEqual(calls[0], (0, 0))
        self.assertEqual(calls[-1], (60, 4))

    def test_playing_capture_uses_full_browser_playback(self):
        """开启 playingCapture 播中随机抓拍时，必须走完整浏览器托管播完防清零。"""
        cx = Chaoxing(account=Account("u", "p"), video_mode="auto", fast_skip_probe=False)
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {
            "status": "success",
            "duration": 60,
            "dtoken": "dt1",
            "key": "",
            "crc": "",
        }
        job_info = {
            "startCapture": 1,
            "playingCapture": 1,
            "knowledgeid": "123",
        }
        job = {"name": "播中抓拍视频", "objectid": "obj2", "playTime": 0}
        with patch.object(SessionManager, "get_session", return_value=session), \
                patch.object(cx, "get_fid", return_value="2469"), \
                patch("api.browser_video.study_video_in_browser", return_value=True) as mock_full_browser, \
                patch("api.browser_video.verify_start_face_and_handoff") as mock_handoff:
            res = cx.study_video({"courseId": "1"}, job, job_info, _speed=1.0)

        self.assertEqual(res, StudyResult.SUCCESS)
        mock_full_browser.assert_called_once()
        mock_handoff.assert_not_called()

    def test_sync_cookies_dedupes_domains_filters_expired_and_avoids_conflict_error(self):
        import time as _t
        import requests
        from api.browser_video import _sync_cookies_to_session

        sess = requests.Session()
        # 预置旧同名多域冲突条目
        sess.cookies.set("fid", "100", domain="mooc1.chaoxing.com", path="/")
        sess.cookies.set("fid", "200", domain=".chaoxing.com", path="/")
        sess.cookies.set("_uid", "old_u", domain="", path="/")

        fake_ctx = Mock()
        fake_ctx.cookies.return_value = [
            {"name": "fid", "value": "2469", "domain": ".chaoxing.com", "path": "/", "expires": _t.time() + 3600},
            {"name": "fid", "value": "9999", "domain": "mooc1.chaoxing.com", "path": "/sub", "expires": _t.time() + 3600},
            {"name": "_uid", "value": "u12345", "domain": ".chaoxing.com", "path": "/", "expires": -1},
            {"name": "expired_ck", "value": "bad", "domain": ".chaoxing.com", "path": "/", "expires": _t.time() - 10},
            {"name": "third_party", "value": "evil", "domain": ".example.com", "path": "/", "expires": _t.time() + 3600},
        ]
        _sync_cookies_to_session(fake_ctx, sess)

        # 验证已去重并同步到 SessionManager，调用 get_fid/get_uid 绝不抛 CookieConflictError
        cx = Chaoxing(account=Account("u", "p"))
        self.assertEqual(cx.get_fid(), "2469")
        self.assertEqual(cx.get_uid(), "u12345")
        self.assertIsNone(SessionManager.get_session().cookies.get("expired_ck"))
        self.assertIsNone(SessionManager.get_session().cookies.get("third_party"))

    def test_start_face_handoff_switches_headless_to_headful_and_carries_play_time(self):
        from contextlib import nullcontext
        import requests
        from api.browser_video import verify_start_face_and_handoff

        cx = Chaoxing(account=Account("u", "p"), video_mode="auto", fast_skip_probe=False)
        cx._course_enc_cache[("1", "11")] = "validenc123"
        launched_headless_flags = []
        fake_page = Mock()
        fake_page.goto.return_value = Mock(ok=True)
        fake_ctx = Mock()
        fake_ctx.new_page.return_value = fake_page
        fake_ctx.cookies.return_value = []
        fake_browser = Mock()
        fake_pw = Mock()

        def fake_launch(_p, preferred_channel="msedge", headless=False):
            launched_headless_flags.append(bool(headless))
            return fake_browser

        # 第 1 次在无头模式发现人脸 -> 切有头 -> 第 2 次看到人脸 -> 随后人脸消失并读到 18s 进度
        face_seq = iter([Mock(), Mock(), None, None, None, None])
        clock = [0.0]

        def advance(sec):
            clock[0] += float(sec)

        out_state = {}
        with patch("playwright.sync_api.sync_playwright", return_value=nullcontext(fake_pw)), \
                patch("api.browser_stealth.launch_browser_with_fallback", side_effect=fake_launch), \
                patch("api.browser_stealth.create_stealth_context", return_value=fake_ctx), \
                patch("api.exam.cookies_from_session", return_value=[]), \
                patch("api.browser_video._detect_study_page_error", return_value=""), \
                patch("api.browser_video._switch_to_job_card_tab"), \
                patch("api.browser_video._is_job_finished_in_dom", return_value=False), \
                patch("api.browser_video._find_face_prompt", side_effect=lambda _p: next(face_seq, None)), \
                patch("api.browser_video._ensure_video_playing", return_value={"found": True, "currentTime": 18.4}), \
                patch("api.browser_video._beep_alert"), \
                patch("api.browser_video.wait_or_cancel", side_effect=advance), \
                patch("api.browser_video.time.monotonic", side_effect=lambda: clock[0]):
            res = verify_start_face_and_handoff(
                cx,
                Mock(cookies=requests.cookies.RequestsCookieJar()),
                {"courseId": "1", "clazzId": "11", "cpi": "99"},
                {"name": "起播课", "objectid": "o1", "jobid": "j1"},
                {"knowledgeid": "k1", "cpi": "99"},
                headless=True,
                out_state=out_state,
            )

        self.assertEqual(res, "handoff")
        self.assertEqual(launched_headless_flags, [True, False])
        self.assertGreaterEqual(out_state.get("current_time", 0), 18.0)

        # 同时验证 study_video 会按 out_state["current_time"] 衔接续播而非回退到 0
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {
            "status": "success",
            "duration": 60,
            "dtoken": "dt1",
            "key": "",
            "crc": "",
        }
        calls = []

        def fake_handoff(*_a, **kw):
            if isinstance(kw.get("out_state"), dict):
                kw["out_state"]["current_time"] = 22.0
            return "handoff"

        def fake_log(_sess, _course, _job, _ji, _dt, _dur, _pt, _type, headers=None, _isdrag=3):
            calls.append((_pt, _isdrag))
            return (_pt >= _dur and _isdrag == 4), 200

        clock2 = [0.0]
        with patch.object(SessionManager, "get_session", return_value=session), \
                patch.object(cx, "get_fid", return_value="2469"), \
                patch.object(cx, "video_progress_log", side_effect=fake_log), \
                patch.object(cx, "_send_monitor_heartbeat"), \
                patch("api.browser_video.verify_start_face_and_handoff", side_effect=fake_handoff), \
                patch("api.video_quiz.VideoQuizSolver"), \
                patch.object(base, "tqdm"), \
                patch.object(base.time, "monotonic", side_effect=lambda: clock2[0]), \
                patch.object(base.time, "time", side_effect=lambda: clock2[0]), \
                patch.object(base.time, "sleep", side_effect=lambda s: clock2.__setitem__(0, clock2[0] + s)):
            r2 = cx.study_video({"courseId": "1"}, {"name": "v", "objectid": "o1", "playTime": 0}, {"startCapture": 1, "playingCapture": 0, "knowledgeid": "k1"}, _speed=1.0)
        self.assertEqual(r2, StudyResult.SUCCESS)
        self.assertEqual(calls[0], (22, 0))


if __name__ == "__main__":
    unittest.main()
