"""离线验证配置隔离、默认入口与跨入口进度口径。"""
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import main
from api.progress import Status, course_progress, exit_code, parse_progress


class StartupTests(unittest.TestCase):
    def test_cli_does_not_preload_optional_modules(self):
        # 其他测试会加载这些模块，必须用独立解释器检查启动路径。
        code = """
import sys
sys.path.insert(0, sys.argv[1])
import main
heavy = {'api.exam', 'api.font_decoder', 'cv2', 'numpy', 'openai', 'fontTools'}
print(sorted(heavy.intersection(sys.modules)))
"""
        with tempfile.TemporaryDirectory() as tmp:
            result = subprocess.run(
                [sys.executable, "-c", code, str(main.DEFAULT_CONFIG.parent)],
                cwd=tmp, capture_output=True, text=True, timeout=30, check=True,
            )
        self.assertEqual(result.stdout.strip(), "[]")


class ConfigTests(unittest.TestCase):
    def test_config_read_only_percent_supported_and_plaintext_creds_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.ini"
            original = b"\xef\xbb\xbf[common]\nusername=fixture\npassword=a%bc\nproxy_url=http://127.0.0.1:7890/p%20x\n"
            path.write_bytes(original)
            common = main.load_config_from_file(path)[0]
            self.assertEqual(common["proxy_url"], "http://127.0.0.1:7890/p%20x")
            self.assertNotIn("username", common)
            self.assertNotIn("password", common)
            self.assertEqual(path.read_bytes(), original)
            with self.assertRaises(FileNotFoundError):
                main.load_config_from_file(path.with_name("missing.ini"))

    def test_disabled_exam_stops_before_login(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.ini"
            path.write_text("[exam]\nenabled=false\n", encoding="utf8")
            with patch.object(sys, "argv", ["main.py", "-c", str(path), "--exam-only"]), \
                    patch.object(main, "init_chaoxing") as init:
                self.assertEqual(main.main(), 2)
                init.assert_not_called()


class ExamExitTests(unittest.TestCase):
    def setUp(self):
        from api import exam
        self.exam = exam
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bank = Path(self.temp.name) / "bank.json"
        self.bank.write_text('{"by_title": {}}', encoding="utf8")
        self.settings = {"enabled": True, "exam_only": True, "bank": str(self.bank)}
        self.cx = Mock()
        self.cx.login.return_value = {"status": True}
        self.cx.get_course_list.return_value = [
            {"courseId": "1", "clazzId": "2", "cpi": "3", "title": "示例"}
        ]
        self.cx.get_course_point.return_value = {"points": []}
        self.cx.get_platform_job_progress.return_value = {"2": {"jobFinishCount": 1, "jobCount": 1}}
        self.playwright = Mock()
        for p in (
            patch.dict(sys.modules, {"playwright.sync_api": self.playwright}),
            patch.object(exam, "cv2", object()),
            patch.object(exam, "np", object()),
            patch.object(exam, "_fetch_course_progress", return_value={}),
            patch.object(main, "init_config", return_value=({"course_list": ["all"]}, {}, {}, self.settings, None)),
            patch.object(main, "init_chaoxing", return_value=self.cx),
        ):
            p.start()
            self.addCleanup(p.stop)

    def test_missing_bank_fails_both_entry_points(self):
        self.settings["bank"] = str(self.bank.with_name("missing.json"))
        for only in (True, False):
            with self.subTest(exam_only=only):
                self.settings["exam_only"] = only
                self.assertEqual(main.main(), 2)
        self.playwright.sync_playwright.assert_not_called()

    def test_invalid_bank_is_not_an_empty_exam_list(self):
        for content in ("{", '{"by_title": []}'):
            with self.subTest(content=content):
                self.bank.write_text(content, encoding="utf8")
                self.assertEqual(main.main(), 2)
        self.playwright.sync_playwright.assert_not_called()

    def test_missing_dependencies_fail_before_browser_start(self):
        with self.subTest(module="playwright"), patch.dict(sys.modules, {"playwright.sync_api": None}):
            self.assertEqual(main.main(), 2)
        for name in ("cv2", "np"):
            with self.subTest(module=name), patch.object(self.exam, name, None):
                self.assertEqual(main.main(), 2)
        self.playwright.sync_playwright.assert_not_called()

    def test_visible_exam_context_has_no_camera_pregrant(self):
        from contextlib import nullcontext
        self.settings["headless"] = False
        self.playwright.sync_playwright.return_value = nullcontext()
        with patch.object(self.exam, "cookies_from_session", return_value=[{}]), \
                patch.object(self.exam, "ExamAutomator") as automator, \
                patch("api.browser_stealth.create_stealth_context") as create_context:
            automator.return_value.discover.return_value = []
            self.assertEqual(main.main(), 0)
            self.assertIs(create_context.call_args.kwargs["grant_camera"], False)
            automator.return_value.process_exam.assert_not_called()

    def test_missing_session_is_an_error(self):
        with patch.object(self.exam, "cookies_from_session", return_value=[]):
            self.assertEqual(main.main(), 2)
        self.playwright.sync_playwright.assert_not_called()

    def test_list_timeout_preserves_later_courses_and_returns_error(self):
        from contextlib import nullcontext
        self.cx.get_course_list.return_value.append(
            {"courseId": "4", "clazzId": "5", "cpi": "6", "title": "another"}
        )
        self.cx.get_platform_job_progress.return_value["5"] = {"jobFinishCount": 2, "jobCount": 2}
        for only in (True, False):
            self.settings["exam_only"] = only
            self.playwright.sync_playwright.return_value = nullcontext()
            with self.subTest(exam_only=only), \
                    patch.object(self.exam, "cookies_from_session", return_value=[{}]), \
                    patch.object(self.exam, "ExamAutomator") as automator:
                client = automator.return_value
                client.discover.side_effect = [TimeoutError(), []]
                self.assertEqual(main.main(), 2)
                self.assertEqual(client.discover.call_count, 2)
                client.process_exam.assert_not_called()
                client.launch.return_value.close.assert_called_once()

    def test_explicit_error_wins_over_other_results(self):
        for only in (True, False):
            self.settings["exam_only"] = only
            for results, code in [
                ([{"status": "error"}], 2),
                ([{"status": "submitted"}, {"status": "error"}], 2),
                ([{"status": "skipped"}, {"status": "answered"}], 0),
            ]:
                with self.subTest(exam_only=only, results=results), \
                        patch.object(self.exam, "run_exams", return_value=results):
                    self.assertEqual(main.main(), code)

    def test_no_pending_exams_preserves_success_and_progress_codes(self):
        from contextlib import nullcontext
        self.playwright.sync_playwright.return_value = nullcontext()
        with patch.object(self.exam, "cookies_from_session", return_value=[{}]), \
                patch.object(self.exam, "ExamAutomator") as automator:
            automator.return_value.discover.return_value = []
            self.assertEqual(main.main(), 0)
            self.settings["exam_only"] = False
            self.cx.get_platform_job_progress.return_value["2"]["jobFinishCount"] = 0
            self.assertEqual(main.main(), 1)
            automator.return_value.discover.assert_called_once()  # 进度未完成不得再次进入考试
            automator.return_value.process_exam.assert_not_called()


class ProgressTests(unittest.TestCase):
    def test_counts(self):
        for done, total, expected in [
            ("4", "4", Status.COMPLETED), (3, 4, Status.IN_PROGRESS),
            (0, 1, Status.NOT_STARTED), (0, 0, Status.NO_TASKS),
            (1, 0, Status.UNKNOWN), (-1, 5, Status.UNKNOWN),
            (6, 5, Status.UNKNOWN), ("abc", 2, Status.UNKNOWN),
            (True, 1, Status.UNKNOWN), (1.5, 1, Status.UNKNOWN),
        ]:
            with self.subTest(done=done, total=total):
                record = {"jobFinishCount": done, "jobCount": total}
                self.assertIs(parse_progress(record).status, expected)
        for record in (None, [], {}, {"jobCount": 5}, {"jobFinishCount": 0}):
            self.assertIs(parse_progress(record).status, Status.UNKNOWN)

    def test_partial_count_never_displays_100_percent(self):
        row = parse_progress({"jobFinishCount": 9999, "jobCount": 10000})
        self.assertNotIn("100.0%", row.describe())

    def test_missing_course_cannot_be_hidden_by_total(self):
        courses = [{"clazzId": "a"}, {"clazzId": "b"}]
        records = {"a": {"jobFinishCount": 4, "jobCount": 4}}
        self.assertEqual(exit_code(course_progress(courses, records)), 2)
        self.assertEqual(exit_code([]), 2)

    def test_query_counts_each_course_class_pair_once(self):
        first = {"courseId": "1", "clazzId": "2", "title": "sample"}
        second = dict(first, clazzId="3")
        cx = Mock()
        cx.login.return_value = {"status": True}
        cx.get_course_list.return_value = [first, dict(first), second]
        cx.get_platform_job_progress.return_value = {
            "2": {"jobFinishCount": 2, "jobCount": 2},
            "3": {"jobFinishCount": 1, "jobCount": 3},
        }
        with patch.object(main, "init_chaoxing", return_value=cx), \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main.run_status_command({}), 1)
        cx.get_platform_job_progress.assert_called_once_with([first, second])
        self.assertEqual(output.getvalue().splitlines()[-1], "TOTAL 3/5")

    def test_both_entry_points_agree_when_exam_disabled(self):
        course = {"courseId": "1", "clazzId": 22, "cpi": "3", "title": "示例"}
        cx = Mock()
        cx.login.return_value = {"status": True}
        cx.get_course_list.return_value = [course]
        cx.get_course_point.return_value = {"points": []}
        settings = {"enabled": False, "auto_submit": False, "exam_only": False}
        config = ({"course_list": ["all"]}, {}, {}, settings, None)
        with patch.object(main, "init_config", return_value=config), \
                patch.object(main, "init_chaoxing", return_value=cx), \
                patch.object(main, "_run_exam_phase") as exam:
            for done, total, code in [(3, 3, 0), (1, 3, 1), (0, 0, 1), (4, 3, 2), (None, 0, 2)]:
                with self.subTest(done=done, total=total):
                    cx.get_platform_job_progress.return_value = {
                        "22": {"jobFinishCount": done, "jobCount": total}
                    }
                    self.assertEqual(main.main(), code)
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(main.run_status_command({}), code)
            cx.get_platform_job_progress.side_effect = TimeoutError
            self.assertEqual(main.main(), 2)
            self.assertEqual(main.run_status_command({}), 2)
            exam.assert_not_called()
