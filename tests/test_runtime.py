"""离线验证线程退出、资源边界和错误状态传播。"""
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import main
from api import base, scheduler
from api.base import Chaoxing, StudyResult
from api.cookies import SessionManager
from api.live import LiveProcessor
from api.scheduler import ChapterResult, ChapterTask, run_tasks


class RuntimeTests(unittest.TestCase):
    def test_numeric_library_default_and_explicit_override(self):
        script = "import os, main, api.exam; print(os.getenv('OPENBLAS_NUM_THREADS'))"
        env = os.environ.copy()
        for key in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS"):
            env.pop(key, None)
        for setting, expected in [(None, "1"), ("2", "2")]:
            with self.subTest(setting=setting):
                if setting:
                    env["OPENBLAS_NUM_THREADS"] = setting
                out = subprocess.check_output(
                    [sys.executable, "-B", "-c", script], env=env,
                    cwd=Path(main.__file__).parent, timeout=30, text=True,
                )
                self.assertEqual(out.strip(), expected)

    def test_peer_failure_interrupts_long_wait(self):
        entered = threading.Event()
        continued = []

        def work(task):
            if task.index == 0:
                entered.set()
                scheduler.wait_or_cancel(2)
                continued.append(task.index)
            else:
                self.assertTrue(entered.wait(2))
                raise RuntimeError("first failure")

        start = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "first failure"):
            run_tasks([ChapterTask(i, {}, {}) for i in range(2)], work, 2, 1)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(continued, [])
        self.assertFalse(any(t.name.startswith("chapter_") for t in threading.enumerate()))

    def test_user_interrupt_during_live_wait(self):
        live = Mock()
        live.get_status.return_value = {"temp": {"data": {"duration": 60}}}
        entered = threading.Event()
        live.do_finish.side_effect = lambda: entered.set() or True

        def interrupt(*args, **kwargs):
            self.assertTrue(entered.wait(2))
            raise KeyboardInterrupt

        start = time.monotonic()
        with patch("concurrent.futures.Future.result", side_effect=interrupt), \
                patch("time.sleep", side_effect=lambda _: threading.Event().wait(2)):
            with self.assertRaises(KeyboardInterrupt):
                run_tasks([ChapterTask(0, {}, {})], lambda task: LiveProcessor.run_live(live) and False, 1, 1)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertFalse(any(t.name.startswith("chapter_") for t in threading.enumerate()))

    def test_manual_prompt_runs_on_caller_and_interrupt_joins_pool(self):
        caller = threading.get_ident()
        seen = []

        def prompt(text):
            seen.append(threading.get_ident())
            raise KeyboardInterrupt

        with patch("builtins.input", side_effect=prompt), self.assertRaises(KeyboardInterrupt):
            run_tasks([ChapterTask(0, {}, {})], lambda task: scheduler.read_input("sample"), 1, 0)
        self.assertEqual(seen, [caller])
        self.assertFalse(any(t.name.startswith("chapter_") for t in threading.enumerate()))

    def test_manual_prompt_returns_value(self):
        values = []
        with patch("builtins.input", return_value="example"):
            run_tasks([ChapterTask(0, {}, {})], lambda task: values.append(scheduler.read_input("sample")), 1, 0)
        self.assertEqual(values, ["example"])

    def test_independent_runs_and_real_timeout_exception(self):
        def fail(task):
            raise TimeoutError("actual task timeout")

        with self.assertRaisesRegex(TimeoutError, "actual task timeout"):
            run_tasks([ChapterTask(0, {}, {})], fail, 1, 0)
        seen = []
        run_tasks([ChapterTask(0, {}, {})], lambda task: seen.append(task.index), 1, 0)
        self.assertEqual(seen, [0])


class ResultTests(unittest.TestCase):
    def setUp(self):
        self.course = {"courseId": "1", "clazzId": "2", "cpi": "3", "title": "sample"}
        self.point = {"id": "1", "title": "sample"}
        self.cx = Chaoxing()
        self.cx.rate_limiter = Mock()

    def test_incomplete_course_lists_fail(self):
        for stage in ("root", "folders", "folder"):
            with self.subTest(stage=stage), patch.object(SessionManager, "get_session") as session, \
                    patch.object(base, "decode_course_list", return_value=[self.course]), \
                    patch.object(base, "decode_course_folder", return_value=[{"id": "f"}]):
                good, bad = Mock(status_code=200), Mock(status_code=503)
                session.return_value.get.return_value = bad if stage == "folders" else good
                session.return_value.post.side_effect = [bad if stage == "root" else good,
                                                         bad if stage == "folder" else good]
                with self.assertRaises(base.RequestException):
                    self.cx.get_course_list()

    def test_chapter_list_http_error(self):
        with patch.object(SessionManager, "get_session") as session:
            session.return_value.get.return_value = Mock(status_code=503, text="")
            with self.assertRaises(base.RequestException):
                self.cx.get_course_point("1", "2", "3")

    def test_chapter_card_http_error_is_not_empty_success(self):
        with patch.object(SessionManager, "get_session") as session:
            session.return_value.get.return_value.status_code = 503
            self.assertEqual(main.process_chapter(self.cx, self.course, self.point, 1), ChapterResult.ERROR)

    def test_failed_empty_page_is_not_completed(self):
        with patch.object(SessionManager, "get_session") as session, \
                patch.object(self.cx, "study_emptypage", return_value=StudyResult.ERROR):
            session.return_value.get.return_value = Mock(status_code=200, text="")
            self.assertEqual(main.process_chapter(self.cx, self.course, self.point, 1), ChapterResult.ERROR)

    def test_live_retry_result(self):
        for outcomes, expected in [([False, False], False), ([False, True], True), ([True], True)]:
            live = Mock()
            live.get_status.return_value = {"temp": {"data": {"duration": 60}}}
            live.do_finish.side_effect = outcomes
            with self.subTest(outcomes=outcomes), patch("time.sleep"):
                self.assertIs(LiveProcessor.run_live(live), expected)
                self.assertEqual(live.do_finish.call_count, len(outcomes))

    def test_final_progress_does_not_hide_failures(self):
        for stage in ("chapter", "count", "ok", "recovered"):
            cx = Mock()
            cx.login.return_value = {"status": True}
            cx.get_course_list.return_value = [self.course]
            cx.get_course_point.return_value = {"points": [self.point]}
            cx.get_platform_job_progress.return_value = {"2": {"jobFinishCount": 1, "jobCount": 1}}
            cx.increase_chapter_learning_count.return_value = (
                StudyResult.ERROR if stage == "count" else StudyResult.SUCCESS
            )
            config = ({"course_list": ["all"], "retry_interval": 0, "add_learning_count": True},
                      {}, {}, {"exam_only": False, "enabled": False}, "custom.ini")
            with self.subTest(stage=stage), patch.object(main, "init_config", return_value=config), \
                    patch.object(main, "init_chaoxing", return_value=cx), \
                    patch.object(main, "process_chapter") as chapter:
                chapter.return_value = ChapterResult.ERROR if stage == "chapter" else ChapterResult.SUCCESS
                if stage == "recovered":
                    chapter.side_effect = [ChapterResult.ERROR, ChapterResult.SUCCESS]
                self.assertEqual(main.main(), 2 if stage in ("chapter", "count") else 0)
                self.assertEqual(cx.increase_chapter_learning_count.called, stage != "chapter")
                if stage == "recovered":
                    self.assertEqual(chapter.call_count, 2)

    def run_media(self, passed_at=None, duration=1, elapsed=1):
        session = Mock()
        session.get.return_value.json.return_value = dict(status="success", duration=duration,
                                                            dtoken="", key="", crc="")
        ticks = [0]

        def report(*args, **kwargs):
            ticks[0] += 1
            if ticks[0] > 200:
                self.fail("unbounded wait")
            return ticks[0] == passed_at, 200

        clock = [0.0]
        def advance(seconds):
            clock[0] += seconds

        job = dict(name="sample", objectid="sample", playTime=elapsed * 1000)
        with patch.object(SessionManager, "get_session", return_value=session), \
                patch.object(self.cx, "get_fid", return_value=None), \
                patch.object(self.cx, "video_progress_log", side_effect=report), \
                patch("api.video_quiz.VideoQuizSolver"), patch.object(base, "tqdm") as bar, \
                patch.object(base.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(base.time, "time", side_effect=lambda: clock[0]), \
                patch.object(base.time, "sleep", side_effect=advance):
            result = self.cx.study_video(self.course, job, {})
            bar.return_value.close.assert_called_once()
            return result

    def test_stalled_final_state_times_out(self):
        self.assertEqual(self.run_media(), StudyResult.TIMEOUT)

    def test_normal_confirmation_and_long_media(self):
        self.assertEqual(self.run_media(4), StudyResult.SUCCESS)
        self.assertEqual(self.run_media(8, 3600, 0), StudyResult.SUCCESS)

    def test_timeout_does_not_restart_as_audio(self):
        cx = Mock()
        cx.study_video.return_value = StudyResult.TIMEOUT
        job = {"type": "video", "jobid": "sample"}
        self.assertEqual(main.process_job(cx, self.course, job, {}, 1), StudyResult.TIMEOUT)
        cx.study_video.assert_called_once()
