# -*- coding: utf-8 -*-
"""纯命令行模式、静默后台浏览器（可选）与自动顺序解锁识别回归测试。"""
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import main as main_mod
from api.base import Account, Chaoxing, StudyResult
from api.browser_video import study_video_in_browser, verify_start_face_and_handoff
from api.cookies import SessionManager
from api.decode import decode_course_point


class CliSilentUnlockTests(unittest.TestCase):
    def tearDown(self):
        SessionManager.clear()

    def test_decode_detects_lock_icon_and_unlock_tip(self):
        html = """
        <div class="chapter_unit">
          <ul>
            <li><div id="cur101"><a class="clicktitle">1.1 第一节</a><input class="knowledgeJobCount" value="2"/><span class="bntHoverTips">已完成</span></div></li>
            <li><div id="cur102"><a class="clicktitle">1.2 第二节</a><span class="bntHoverTips">完成上一章节解锁</span></div></li>
            <li><div id="cur103"><a class="clicktitle">1.3 第三节</a><em class="icon_lock"></em></div></li>
          </ul>
        </div>
        """
        res = decode_course_point(html)
        self.assertTrue(res["hasLocked"])
        pts = res["points"]
        self.assertEqual(len(pts), 3)
        self.assertFalse(pts[0]["need_unlock"])
        self.assertTrue(pts[0]["has_finished"])
        self.assertTrue(pts[1]["need_unlock"])
        self.assertTrue(pts[2]["need_unlock"])

    def test_process_courses_auto_switches_to_sequential_unlock_even_with_jobs_gt_1(self):
        course = {"courseId": "100", "clazzId": "200", "cpi": "300", "title": "顺序闯关课"}
        cx = Mock()
        cx.get_course_point.return_value = {
            "hasLocked": True,
            "points": [
                {"id": "1", "title": "第1节", "need_unlock": False},
                {"id": "2", "title": "第2节", "need_unlock": True},
                {"id": "3", "title": "第3节", "need_unlock": True},
            ],
        }
        unlocked = {"1"}
        order = []

        def fake_chapter(_cx, _course, point, _speed):
            pid = point["id"]
            if pid not in unlocked:
                return main_mod.ChapterResult.NOT_OPEN
            order.append(pid)
            if pid == "1":
                unlocked.add("2")
            elif pid == "2":
                unlocked.add("3")
            return main_mod.ChapterResult.SUCCESS

        with patch.object(main_mod, "process_chapter", side_effect=fake_chapter):
            ok = main_mod.process_courses(
                cx,
                [course],
                {
                    "speed": 1.0,
                    "jobs": 4,  # 即使指定 4 并发，也必须自动切为顺序逐节解锁
                    "notopen_action": "continue",  # 即使是 continue，前置推进后也不应提前跳过
                    "retry_interval": 0.0,
                    "auto_sequential_unlock": True,
                },
            )
        self.assertTrue(ok)
        self.assertEqual(order, ["1", "2", "3"])

    def test_process_courses_runtime_detects_not_open_and_recovers_sequentially(self):
        course = {"courseId": "101", "clazzId": "201", "cpi": "301", "title": "隐藏顺序锁课"}
        cx = Mock()
        cx.get_course_point.return_value = {
            "hasLocked": False,
            "points": [
                {"id": "1", "title": "第1节", "need_unlock": False},
                {"id": "2", "title": "第2节", "need_unlock": False},
            ],
        }
        unlocked = {"1"}
        done = []

        def fake_chapter(_cx, _course, point, _speed):
            pid = point["id"]
            if pid not in unlocked:
                return main_mod.ChapterResult.NOT_OPEN
            done.append(pid)
            if pid == "1":
                unlocked.add("2")
            return main_mod.ChapterResult.SUCCESS

        with patch.object(main_mod, "process_chapter", side_effect=fake_chapter):
            ok = main_mod.process_courses(
                cx,
                [course],
                {
                    "speed": 1.0,
                    "jobs": 2,
                    "notopen_action": "continue",
                    "retry_interval": 0.0,
                    "auto_sequential_unlock": True,
                },
            )
        self.assertTrue(ok)
        self.assertIn("1", done)
        self.assertIn("2", done)

    def test_browser_video_defaults_to_silent_headless_and_allows_visible_override(self):
        cx = Chaoxing(account=Account("u", "p"))
        cx._course_enc_cache[("1", "2")] = "enc1234567890123456"
        fake_page = Mock()
        fake_page.goto.return_value = Mock(ok=True)
        fake_context = Mock()
        fake_context.new_page.return_value = fake_page
        fake_browser = Mock()
        fake_pw = Mock()

        with patch("playwright.sync_api.sync_playwright", return_value=nullcontext(fake_pw)), \
                patch("api.browser_stealth.launch_browser_with_fallback", return_value=fake_browser) as mock_launch, \
                patch("api.browser_stealth.create_stealth_context", return_value=fake_context) as mock_ctx, \
                patch("api.exam.cookies_from_session", return_value=[{"name": "_uid", "value": "1"}]), \
                patch("api.browser_video._detect_study_page_error", return_value=""), \
                patch("api.browser_video._switch_to_job_card_tab"), \
                patch("api.browser_video._find_face_prompt", return_value=None), \
                patch("api.browser_video._is_job_finished_in_dom", return_value=True), \
                patch("api.browser_video.wait_or_cancel"):
            ok = study_video_in_browser(
                cx,
                Mock(),
                {"courseId": "1", "clazzId": "2", "cpi": "3"},
                {"name": "静默测试视频", "objectid": "o1", "jobid": "j1"},
                {"knowledgeid": "k1", "cpi": "3"},
            )
        self.assertTrue(ok)
        self.assertTrue(mock_launch.call_args.kwargs["headless"])
        self.assertTrue(mock_ctx.call_args.kwargs["headless"])

    def test_browser_silent_mode_forces_headless_true(self):
        cx = Chaoxing(account=Account("u", "p"), video_mode="browser_silent", browser_headless=False)
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = {
            "status": "success",
            "duration": 60,
            "dtoken": "dt1",
            "key": "",
            "crc": "",
        }
        with patch.object(SessionManager, "get_session", return_value=session), \
                patch.object(cx, "get_fid", return_value="2469"), \
                patch("api.browser_video.study_video_in_browser", return_value=True) as mock_browser:
            res = cx.study_video(
                {"courseId": "1"},
                {"name": "v", "objectid": "o", "playTime": 0},
                {"knowledgeid": "1"},
            )
        self.assertEqual(res, StudyResult.SUCCESS)
        self.assertTrue(mock_browser.call_args.kwargs["headless"])

    def test_cli_flags_video_mode_and_browser_visibility(self):
        with patch("sys.argv", ["main.py", "--video-mode", "protocol", "--browser-headless"]):
            common, _, _, _, _ = main_mod.init_config()
            self.assertEqual(common["video_mode"], "protocol")
            self.assertTrue(common["browser_headless"])
        with patch("sys.argv", ["main.py", "--video-mode", "browser", "--browser-visible"]):
            common, _, _, _, _ = main_mod.init_config()
            self.assertEqual(common["video_mode"], "browser")
            self.assertFalse(common["browser_headless"])

    def test_process_chapter_discovers_newly_unlocked_jobs_after_prereq(self):
        """同章节内看完前置视频后动态解锁出后续栏位（如测验）时，应自动探测并顺次完成。"""
        course = {"courseId": "100", "clazzId": "200", "cpi": "300", "title": "动态解锁课"}
        point = {"id": "p1", "title": "第1章", "has_finished": False}
        cx = Mock()
        cx.rate_limiter = Mock()
        done_jobs = []

        def fake_get_job_list(_c, _p):
            if "vid-1" not in done_jobs:
                return [{"type": "video", "jobid": "vid-1", "objectid": "o1"}], {"knowledgeid": "p1"}
            if "work-1" not in done_jobs:
                return [{"type": "workid", "jobid": "work-1", "objectid": ""}], {"knowledgeid": "p1"}
            return [], {"knowledgeid": "p1"}

        def fake_process_job(_cx, _c, job, _ji, _spd):
            done_jobs.append(job["jobid"])
            return StudyResult.SUCCESS

        cx.get_job_list.side_effect = fake_get_job_list
        with patch.object(main_mod, "process_job", side_effect=fake_process_job):
            res = main_mod.process_chapter(cx, course, point, 1.0)
        self.assertEqual(res, main_mod.ChapterResult.SUCCESS)
        self.assertEqual(done_jobs, ["vid-1", "work-1"])


if __name__ == "__main__":
    unittest.main()
