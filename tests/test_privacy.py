"""所有登录响应均由测试构造，不连接平台，不读取真实账号。"""
import io
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import requests

import main
from api.base import Account, Chaoxing, SessionManager
from api.exceptions import LoginError


ROOT = Path(__file__).resolve().parents[1]


def fake_login(session, url, **kwargs):
    session.cookies.set("demo", "memory-only", domain=".chaoxing.com")
    response = Mock()
    response.json.return_value = {"status": True}
    return response


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.addCleanup(SessionManager.clear)
        SessionManager.clear()
        self.config = Path(tmp.name) / "config.ini"
        self.content = (
            "[common]\nusername=\npassword=\ncourse_list=all\n"
            "[tiku]\nprovider=Local\nsubmit=false\ncover_rate=1\n"
            "true_list=true\nfalse_list=false\n[exam]\nenabled=false\n"
        )
        self.config.write_text(self.content, encoding="utf8")

    def test_login_ignores_stale_file_and_never_writes_it(self):
        stale = Path("cookies.txt")
        stale.write_bytes(b"stale=unrelated")
        with patch.object(requests.Session, "post", fake_login), \
                patch("api.base.use_cookies") as old, patch.object(Chaoxing, "get_name") as names:
            cx = Chaoxing(Account("fixture", "demo"))
            self.assertTrue(cx.login()["status"])
            old.assert_not_called()
            names.assert_not_called()
            self.assertEqual(SessionManager.get_session().cookies.get_dict(), {"demo": "memory-only"})
        self.assertEqual(stale.read_bytes(), b"stale=unrelated")

    def test_legacy_file_only_used_on_explicit_request(self):
        old = Path("cookies.txt")
        old.write_bytes(b"demo=existing==")
        with patch.object(Chaoxing, "_validate_cookie_session", return_value=True):
            self.assertTrue(Chaoxing(Account("", "")).login(True)["status"])
            self.assertEqual(SessionManager.get_session().cookies.get("demo"), "existing==")
        self.assertEqual(old.read_bytes(), b"demo=existing==")

    def test_failed_switch_discards_both_old_and_partial_state(self):
        SessionManager.replace({"old": "previous"})
        session = SessionManager.get_session()
        def failure(client, url, **kwargs):
            response = fake_login(client, url, **kwargs)
            response.json.return_value = {"status": False, "msg2": "sensitive-server-echo"}
            return response
        with patch.object(requests.Session, "post", failure):
            result = Chaoxing(Account("fixture", "demo")).login()
        self.assertFalse(result["status"])
        self.assertNotIn("sensitive-server-echo", str(result))
        self.assertFalse(session.cookies)
        self.assertFalse(SessionManager.get_session().cookies)
        self.assertFalse(Path("cookies.txt").exists())

    def test_timeout_does_not_keep_previous_login(self):
        SessionManager.replace({"old": "previous"})
        with patch.object(requests.Session, "post", side_effect=requests.Timeout("private")):
            result = Chaoxing(Account("fixture", "demo")).login()
        self.assertFalse(result["status"])
        self.assertNotIn("private", str(result))
        self.assertFalse(SessionManager.get_session().cookies)

    def test_worker_sessions_refresh_after_switch(self):
        barrier = threading.Barrier(4, timeout=5)
        def snapshot():
            client = SessionManager.get_session()
            barrier.wait()
            return id(client), client.cookies.get_dict()
        with ThreadPoolExecutor(max_workers=4) as pool:
            for state in ({"one": "first"}, {"two": "second"}, {}):
                SessionManager.replace(state)
                results = [pool.submit(snapshot) for _ in range(4)]
                clients = [f.result(timeout=6) for f in results]
                self.assertEqual(len({i for i, _ in clients}), 4)
                self.assertTrue(all(c == state for _, c in clients))

    def test_prompt_is_hidden_and_does_not_change_config(self):
        config = {}
        with patch.object(sys.stdin, "isatty", return_value=True), \
                patch("api.cred_store.load_credential", return_value=None), \
                patch.object(main.getpass, "getpass", side_effect=["demo-user", "fixture%value"]) as prompt, \
                patch("builtins.input", side_effect=AssertionError("visible input")):
            client = main.init_chaoxing(config, {}, query_only=True)
            self.assertEqual(prompt.call_count, 2)
            self.assertEqual(client.account.password, "fixture%value")
            self.assertEqual(config, {})

    def test_insecure_prompt_is_not_used(self):
        with patch.object(sys.stdin, "isatty", return_value=False), \
                patch.object(main.getpass, "getpass") as prompt:
            with self.assertRaises(LoginError):
                main.prompt_login()
            prompt.assert_not_called()

    def test_every_entry_clears_session(self):
        course = {"courseId": "11", "clazzId": "2", "cpi": "3", "title": "sample"}
        records = {"2": {"jobFinishCount": 3, "jobCount": 3}}
        for program, func, flags in [
            ("main.py", main.main, ["status"]),
            ("main.py", main.main, ["--no-exam"]),
            ("main.py", main.main, ["--exam-only"]),
        ]:
            with self.subTest(program=program, flags=flags):
                self.config.write_text(self.content.replace("enabled=false", "enabled=true"), encoding="utf8")
                with patch.object(sys, "argv", [program, "-c", str(self.config), *flags]), \
                        patch("api.cred_store.load_credential", return_value=None), \
                        patch.object(main, "prompt_login", return_value=("fixture-user", "fixture-pass")), \
                        patch.object(requests.Session, "post", fake_login), \
                        patch.object(Chaoxing, "get_course_list", return_value=[course]), \
                        patch.object(Chaoxing, "get_course_point", return_value={"points": []}), \
                        patch.object(Chaoxing, "get_platform_job_progress", return_value=records), \
                        patch.object(main, "_run_exam_phase", return_value=[]) as exam, \
                        patch.object(os, "chdir"), \
                        redirect_stdout(io.StringIO()):
                    before = self.config.read_bytes()
                    self.assertIn(func(), (None, 0))
                    self.assertEqual(exam.call_count, int("--exam-only" in flags))
                    self.assertEqual(self.config.read_bytes(), before)
                    self.assertFalse(SessionManager.get_session().cookies)
                    self.assertFalse(Path("cookies.txt").exists())
                    self.assertFalse(Path("chaoxing.log").exists())

    def test_keyboard_interrupt_clears_session(self):
        with patch.object(sys, "argv", ["main.py", "-c", str(self.config)]), \
                patch("api.cred_store.load_credential", return_value=None), \
                patch.object(main, "prompt_login", return_value=("fixture", "demo")), \
                patch.object(requests.Session, "post", fake_login), \
                patch.object(Chaoxing, "get_course_list", side_effect=KeyboardInterrupt):
            self.assertEqual(main.main(), 130)
            self.assertFalse(SessionManager.get_session().cookies)

    def test_process_does_not_create_login_files_even_on_abrupt_exit(self):
        code = """
import os, sys
from unittest.mock import Mock, patch
sys.path.insert(0, sys.argv[1])
import main, requests
def respond(session, url, **kwargs):
    session.cookies.set('dummy', 'test-session-marker')
    response = Mock()
    response.json.return_value = {'status': sys.argv[2] != 'failure', 'msg2': 'test-server-marker'}
    return response
with patch.object(requests.Session, 'post', respond):
    result = main.Chaoxing(main.Account('test-name-marker', 'test-pass-marker')).login()
    print(result['msg'], flush=True)
    if result['status'] != (sys.argv[2] != 'failure'):
        sys.exit(90)
    if sys.argv[2] == 'abrupt':
        os._exit(17)
"""
        for mode in ("success", "failure", "abrupt"):
            with self.subTest(mode=mode):
                run = subprocess.run(
                    [sys.executable, "-B", "-X", "utf8", "-c", code, str(ROOT), mode],
                    capture_output=True, timeout=30, encoding="utf8",
                )
                self.assertEqual(run.returncode, 17 if mode == "abrupt" else 0, run.stderr)
                for tag in ("test-name-marker", "test-pass-marker", "test-session-marker", "test-server-marker"):
                    self.assertNotIn(tag, run.stdout + run.stderr)
                self.assertEqual(set(os.listdir()), {"config.ini"})

    def test_failed_live_task_does_not_report_success(self):
        with patch.object(main.LiveProcessor, "run_live", return_value=False):
            result = main.process_job(Mock(), {"title": "demo"}, {"type": "live", "jobid": "1"}, {}, 1.0)
        self.assertIs(result, main.StudyResult.ERROR)

