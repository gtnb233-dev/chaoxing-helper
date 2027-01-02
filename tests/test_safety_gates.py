"""失败关闭、进度复核与权限边界。所有外部交互均模拟。"""
import unittest
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main
from api import browser_video as video
from api.exceptions import BrowserStudyStopped


class SafetyGateTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.courses = [
            {"title": name, "courseId": name, "clazzId": name, "cpi": name}
            for name in ("A", "B")
        ]
        self.cfg = {"course_list": ["all"], "skip_completed_courses": True,
                    "remedy_rounds": 2, "add_learning_count": True, "jobs": 1}
        settings = (self.cfg, {}, {}, {"enabled": True, "exam_only": False}, None)
        self.cx = Mock()
        self.cx.login.return_value = {"status": True}
        self.cx.get_course_list.return_value = self.courses
        self.done = {"jobFinishCount": 1, "jobCount": 1}
        self.open = {"jobFinishCount": 0, "jobCount": 1}
        self.cx.get_platform_job_progress.return_value = {"A": self.done, "B": self.open}
        stack.enter_context(patch.object(main, "init_config", return_value=settings))
        stack.enter_context(patch.object(main, "init_chaoxing", return_value=self.cx))
        self.exam = stack.enter_context(patch.object(main, "_run_exam_phase"))
        self.count = stack.enter_context(patch.object(main, "increase_learning_count_for_course"))
        self.clear = stack.enter_context(patch.object(main.SessionManager, "clear"))

    def assert_stopped(self, code):
        self.assertEqual(main.main(), code)
        self.exam.assert_not_called()
        self.count.assert_not_called()
        self.clear.assert_called_once()

    def test_chapter_failure_excludes_completed_and_stops(self):
        with patch.object(main, "process_courses", return_value=False) as process:
            self.assert_stopped(2)
            process.assert_called_once_with(self.cx, self.courses[1:], self.cfg)

    def test_failed_review_blocks_exams_even_if_counts_say_complete(self):
        self.cx.get_platform_job_progress.side_effect = [
            {"A": self.done, "B": self.open}, {"A": self.done, "B": self.done}]
        with patch.object(main, "process_courses", return_value=False) as process:
            self.assert_stopped(2)
            process.assert_called_once()

    def test_pending_progress_blocks_followup_writes(self):
        with patch.object(main, "process_courses", return_value=True) as process:
            self.assert_stopped(1)
            self.assertTrue(process.called)
            for call in process.call_args_list:
                self.assertEqual(call.args[1], self.courses[1:])

    def test_initial_progress_unavailable(self):
        self.cx.get_platform_job_progress.side_effect = OSError("offline")
        with patch.object(main, "process_courses") as process:
            self.assert_stopped(2)
            process.assert_not_called()

    def test_missing_course_record_is_not_permission_to_run(self):
        self.cx.get_platform_job_progress.return_value = {"A": self.done}
        with patch.object(main, "process_courses") as process:
            self.assert_stopped(2)
            process.assert_not_called()

    def test_unknown_after_first_pass_is_not_retried(self):
        self.cx.get_platform_job_progress.side_effect = [
            {"A": self.done, "B": self.open}, {}]
        with patch.object(main, "process_courses", return_value=True) as process:
            self.assert_stopped(2)
            process.assert_called_once()

    def test_count_failure_stops_before_exam(self):
        self.cx.get_platform_job_progress.return_value = {"A": self.done, "B": self.done}
        self.count.return_value = False
        self.assertEqual(main.main(), 2)
        self.exam.assert_not_called()

    def test_worker_stop_does_not_retry_or_start_next_job(self):
        self.cx.get_course_point.return_value = {"points": [{"title": "p1"}, {"title": "p2"}]}
        self.cx.get_job_list.return_value = ([{"type": "video", "jobid": "test"}] * 2, {})
        self.cx.study_video.side_effect = BrowserStudyStopped("测试中止")
        self.assert_stopped(2)
        self.cx.study_video.assert_called_once()
        self.cx.get_job_list.assert_called_once()
        self.cx.get_platform_job_progress.assert_called_once()


class BrowserStopTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.clock = 0.0
        self.page = Mock()
        self.ctx = Mock()
        self.ctx.new_page.return_value = self.page
        self.browser = Mock()
        def wait(seconds=0):
            self.clock += seconds
            if self.clock > 2300:
                self.fail("超时保护没有生效")
        def stub(name, **kwargs):
            return stack.enter_context(patch(name, **kwargs))
        stub("playwright.sync_api.sync_playwright", return_value=nullcontext(Mock()))
        stub("api.browser_stealth.launch_browser_with_fallback", return_value=self.browser)
        self.factory = stub("api.browser_stealth.create_stealth_context", return_value=self.ctx)
        stub("api.exam.cookies_from_session", return_value=[{}])
        stub("api.browser_video.time", new=SimpleNamespace(monotonic=lambda: self.clock))
        stub("api.browser_video.wait_or_cancel", side_effect=wait)
        stub("api.browser_video.build_study_navigation_url", return_value="about:blank")
        stub("api.browser_video._switch_to_job_card_tab")
        stub("api.browser_video._beep_alert")
        self.error = stub("api.browser_video._detect_study_page_error", return_value="")
        self.face = stub("api.browser_video._find_face_prompt", return_value=None)
        self.confirm = stub("api.browser_video._is_job_finished_in_dom", return_value=False)
        self.click = stub("api.browser_video._try_auto_click_face")
        self.quiz = stub("api.browser_video._try_solve_inline_quiz")
        self.state = stub("api.browser_video._ensure_video_playing", return_value={"ended": True})
        self.log = stub("api.browser_video.logger")

    def run_page(self):
        return video.study_video_in_browser(
            Mock(), Mock(), {"courseId": "a", "clazzId": "b", "cpi": "c"},
            {"name": "offline"}, {"knowledgeid": "test"},
            course_enc="offline", face_auto_capture=False, face_wait_timeout=600)

    def test_http_denial_does_not_enter_poll(self):
        self.page.goto.return_value = SimpleNamespace(ok=False, status=403)
        self.assertFalse(self.run_page())
        self.assertEqual(self.clock, 0)
        self.page.goto.assert_called_once()
        self.error.assert_not_called()
        self.state.assert_not_called()

    def test_denial_during_poll_stops_without_any_action(self):
        self.error.side_effect = ["", "无权限"]
        self.assertFalse(self.run_page())
        self.log.error.assert_called_once()
        self.quiz.assert_not_called()
        self.state.assert_not_called()
        self.page.goto.assert_called_once()

    def test_face_timeout_includes_poll_intervals_and_no_camera(self):
        self.face.return_value = self.page
        self.assertFalse(self.run_page())
        self.assertEqual(self.clock, 3.5 + 2 + 600)
        self.assertIn("人脸识别等待超时", self.log.error.call_args.args[0])
        self.click.assert_not_called()
        self.assertIs(self.factory.call_args.kwargs["grant_camera"], False)
        self.state.assert_not_called()

    def test_media_end_is_not_confirmation(self):
        self.assertFalse(self.run_page())
        self.assertIn("未确认完成", self.log.warning.call_args.args[0])
        self.assertLess(self.clock, 30)
        self.assertIs(self.factory.call_args.kwargs["grant_camera"], False)

    def test_explicit_confirmation_is_distinct(self):
        self.confirm.return_value = True
        self.assertTrue(self.run_page())
        self.state.assert_not_called()

    def test_unconfirmed_browser_does_not_fall_back(self):
        client = main.Chaoxing.__new__(main.Chaoxing)
        client.kwargs = {"video_mode": "browser"}
        session = Mock()
        session.get.return_value.status_code = 200
        session.get.return_value.json.return_value = dict(
            status="success", duration=1, dtoken="", crc="", key="")
        with patch.object(main.SessionManager, "get_session", return_value=session), \
                patch.object(client, "get_fid", return_value=0), \
                patch.object(video, "study_video_in_browser", return_value=False) as browser, \
                patch.object(client, "video_progress_log") as log:
            with self.assertRaises(BrowserStudyStopped):
                client.study_video({}, {"objectid": "fake", "playTime": 0}, {})
            browser.assert_called_once()
            log.assert_not_called()
            session.get.assert_called_once()
            session.post.assert_not_called()


class ErrorPageTests(unittest.TestCase):
    def test_denial_takes_precedence_over_stale_player_without_logging_page_text(self):
        page = Mock()
        page.locator.return_value.count.return_value = 1
        page.locator.return_value.first.inner_text.return_value = "private text\nenc校验失败"
        self.assertEqual(video._detect_study_page_error(page), "enc校验失败")
