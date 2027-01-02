# -*- coding: utf-8 -*-
"""Windows 原生凭据管理器、防串号、统一子命令、cli_menu 容错与隔离写路径回归单测。"""
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import cli_menu
import main as main_mod
from api import cred_store
from api.answer import TikuLocal
from api.exam import ExamAutomator, ExamBank
from api.exceptions import LoginError
from api.video_quiz import VideoQuizSolver


class WindowsCredentialStoreTests(unittest.TestCase):
    PROBE_TARGET = "ChaoxingHelper:__unittest_probe__"

    def tearDown(self):
        if cred_store.is_supported():
            cred_store.delete_credential(target=self.PROBE_TARGET)

    @unittest.skipUnless(os.name == "nt", "仅在 Windows 验证原生凭据管理器")
    def test_win_cred_roundtrip_overwrite_and_delete(self):
        cred_store.delete_credential(target=self.PROBE_TARGET)
        self.assertIsNone(cred_store.load_credential(target=self.PROBE_TARGET))
        self.assertTrue(cred_store.save_credential("13800138000", "P@ss%word!中文", target=self.PROBE_TARGET))
        self.assertEqual(cred_store.load_credential(target=self.PROBE_TARGET), ("13800138000", "P@ss%word!中文"))
        self.assertTrue(cred_store.save_credential("13900139000", "New#Pass99", target=self.PROBE_TARGET))
        self.assertEqual(cred_store.load_credential(target=self.PROBE_TARGET), ("13900139000", "New#Pass99"))
        self.assertTrue(cred_store.delete_credential(target=self.PROBE_TARGET))
        self.assertIsNone(cred_store.load_credential(target=self.PROBE_TARGET))
        self.assertFalse(cred_store.delete_credential(target=self.PROBE_TARGET))

    def test_mask_and_non_ascii_target_names_never_collide(self):
        self.assertEqual(cred_store.mask_username("13812345678"), "138****5678")
        t_default = cred_store.build_target_name("")
        t_ascii = cred_store.build_target_name("acc1")
        t_cn1 = cred_store.build_target_name("主号")
        t_cn2 = cred_store.build_target_name("小号")
        self.assertEqual(t_default, "ChaoxingHelper:default")
        self.assertEqual(t_ascii, "ChaoxingHelper:acc1")
        self.assertEqual(len({t_default, t_ascii, t_cn1, t_cn2}), 4)


class CredentialPrecedenceAndSubcommandTests(unittest.TestCase):
    def test_config_plaintext_credentials_are_stripped(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.ini"
            cfg.write_text("[common]\nusername=13800001111\npassword=secret123\nspeed=1.0\n", encoding="utf-8")
            common, _, _ = main_mod.load_config_from_file(cfg)
            self.assertNotIn("username", common)
            self.assertNotIn("password", common)
            self.assertEqual(common["speed"], 1.0)

    def test_half_credentials_reject_without_falling_back_to_saved_cred(self):
        # 1. CLI 仅传 -u 漏 -p：必须抛 LoginError，严禁串号读取已保存凭据
        with patch.object(sys, "argv", ["main.py", "status", "-u", "13900001111"]), \
                patch("api.cred_store.load_credential", return_value=("13800000000", "saved-p")) as mock_load:
            with self.assertRaises(LoginError):
                main_mod.init_config()
            mock_load.assert_not_called()

        # 2. 仅设 CX_RUN_USER 漏 CX_RUN_PASS：必须抛 LoginError 且清空残余变量
        os.environ["CX_RUN_USER"] = "13900001111"
        os.environ.pop("CX_RUN_PASS", None)
        try:
            with patch("api.cred_store.load_credential", return_value=("13800000000", "saved-p")) as mock_load:
                with self.assertRaises(LoginError):
                    main_mod.init_chaoxing({}, {}, query_only=True)
                mock_load.assert_not_called()
            self.assertNotIn("CX_RUN_USER", os.environ)
        finally:
            os.environ.pop("CX_RUN_USER", None)
            os.environ.pop("CX_RUN_PASS", None)

    def test_init_chaoxing_uses_windows_cred_store_without_prompt(self):
        with patch("api.cred_store.load_credential", return_value=("13800138000", "win-secret")) as mock_load, \
                patch.object(main_mod, "prompt_login", side_effect=AssertionError("不应触发交互输入")):
            cx = main_mod.init_chaoxing({}, {}, query_only=True)
        mock_load.assert_called_once()
        self.assertEqual(cx.account.username, "13800138000")
        self.assertEqual(cx.account.password, "win-secret")

    def test_init_chaoxing_env_overrides_win_cred_and_pops(self):
        os.environ["CX_RUN_USER"] = "env_u"
        os.environ["CX_RUN_PASS"] = "env_p"
        try:
            with patch("api.cred_store.load_credential", return_value=("win_u", "win_p")):
                cx = main_mod.init_chaoxing({}, {}, query_only=True)
            self.assertEqual((cx.account.username, cx.account.password), ("env_u", "env_p"))
            self.assertNotIn("CX_RUN_USER", os.environ)
            self.assertNotIn("CX_RUN_PASS", os.environ)
        finally:
            os.environ.pop("CX_RUN_USER", None)
            os.environ.pop("CX_RUN_PASS", None)

    def test_profile_consistency_across_auth_and_menu(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.ini"
            cfg.write_text("[common]\nprofile = acc1\nuse_cookies = false\n", encoding="utf-8")
            with patch.object(sys, "argv", ["main.py", "-c", str(cfg), "auth", "status"]), \
                    patch("api.cred_store.load_credential", return_value=None) as mock_load, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(main_mod.main(), 0)
            mock_load.assert_called_once_with(profile="acc1")

            with patch("api.cred_store.load_credential", return_value=("13812345678", "p")) as mock_menu_load:
                badge = cli_menu._cred_badge(str(cfg))
            mock_menu_load.assert_called_once_with(profile="acc1")
            self.assertIn("138****5678", badge)

    def test_unified_subcommands_and_interleaved_options(self):
        a_status = main_mod.parse_args(["status", "-l", "101,102"])
        self.assertEqual(a_status.subcommand, "status")
        self.assertEqual(a_status.list, "101,102")

        # 位置课程 ID 不得静默忽略扩大成 all
        a_study_pos = main_mod.parse_args(["study", "270025337"])
        self.assertEqual(a_study_pos.subcommand, "study")
        self.assertEqual(a_study_pos.list, "270025337")

        a_status_pos = main_mod.parse_args(["status", "270025337", "270025338"])
        self.assertEqual(a_status_pos.list, "270025337,270025338")

        # 选项穿插在子命令与动作之间必须正常解析
        a_inter = main_mod.parse_args(["exam", "--force-submit", "retake", "270025337"])
        self.assertEqual(a_inter.subcommand, "exam")
        self.assertEqual(a_inter.exam_action, "retake")
        self.assertEqual(a_inter.course, "270025337")
        self.assertTrue(a_inter.force_submit)

        a_exam_list = main_mod.parse_args(["exam", "pending", "-l", "270025337"])
        self.assertEqual(a_exam_list.exam_action, "pending")
        self.assertEqual(a_exam_list.list, "270025337")

        a_exam_all = main_mod.parse_args(["exam"])
        self.assertTrue(a_exam_all.exam_only)

        a_bank = main_mod.parse_args(["bank", "search", "思考帽"])
        self.assertEqual(a_bank.subcommand, "bank")
        self.assertEqual(a_bank.sub_args, ["search", "思考帽"])

        a_menu = main_mod.parse_args(["menu"])
        self.assertTrue(a_menu.menu)

    def test_bank_stats_and_search_isolated_fixture_and_corrupt_json_tolerance(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "exam_answers.json").write_text(
                json.dumps({"by_title": {"六顶思考帽代表创新的是": {"type": "单选题", "answer_texts": ["绿色"]}}}, ensure_ascii=False),
                encoding="utf-8",
            )
            # 故意损坏章节库 JSON，搜索仍应容错返回考试库命中而不崩溃
            (Path(td) / "quiz_answers.json").write_text("{corrupt json", encoding="utf-8")
            (Path(td) / "answers.json").write_text(
                json.dumps({"questions": {"视频弹题六顶思考帽": "A"}}, ensure_ascii=False),
                encoding="utf-8",
            )

            buf = io.StringIO()
            with redirect_stdout(buf):
                code = main_mod.run_bank_offline_command("stats", [], {"bank_dir": td})
            self.assertEqual(code, 0)
            self.assertIn("考试题库: 1 题", buf.getvalue())
            self.assertIn("视频弹题: 1 题", buf.getvalue())

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                code2 = main_mod.run_bank_offline_command("search", ["六顶思考帽"], {"bank_dir": td})
            self.assertEqual(code2, 0)
            out2 = buf2.getvalue()
            self.assertIn("命中 2 条", out2)
            self.assertIn("绿色", out2)
            self.assertIn("视频弹题六顶思考帽", out2)

    def test_status_only_filters_when_cli_list_explicit(self):
        courses = [
            {"courseId": "101", "clazzId": "1", "title": "课程A"},
            {"courseId": "102", "clazzId": "2", "title": "课程B"},
        ]
        cx = Mock()
        cx.login.return_value = {"status": True}
        cx.get_course_list.return_value = courses
        cx.get_platform_job_progress.return_value = {
            "1": {"jobFinishCount": 1, "jobCount": 1},
            "2": {"jobFinishCount": 1, "jobCount": 1},
        }
        buf = io.StringIO()
        with patch.object(main_mod, "init_chaoxing", return_value=cx), redirect_stdout(buf):
            code = main_mod.run_status_command({"course_list": ["101"]})
        self.assertEqual(code, 0)
        self.assertIn("101", buf.getvalue())
        self.assertIn("102", buf.getvalue())

        buf_filtered = io.StringIO()
        with patch.object(main_mod, "init_chaoxing", return_value=cx), redirect_stdout(buf_filtered):
            code2 = main_mod.run_status_command({"course_list": ["101"], "_cli_list": ["102"]})
        self.assertEqual(code2, 0)
        self.assertNotIn("101", buf_filtered.getvalue())
        self.assertIn("102", buf_filtered.getvalue())


class CliMenuResilienceAndBankIsolationTests(unittest.TestCase):
    def test_menu_skips_cred_prompt_when_use_cookies_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.ini"
            cfg.write_text("[common]\nuse_cookies = true\n", encoding="utf-8")
            with patch("builtins.input", side_effect=AssertionError("use_cookies=true 不应弹凭据提示")):
                self.assertTrue(cli_menu._ensure_saved_credential(str(cfg)))
            self.assertIn("Cookie", cli_menu._cred_badge(str(cfg)))

    def test_menu_handles_login_error_and_keyboard_interrupt_gracefully(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.ini"
            cfg.write_text("[common]\nuse_cookies = false\n", encoding="utf-8")
            with patch("api.cred_store.is_supported", return_value=True), \
                    patch("api.cred_store.has_credential", return_value=False), \
                    patch("builtins.input", return_value="y"), \
                    patch.object(main_mod, "run_auth_command", side_effect=LoginError("密码不能为空")), \
                    redirect_stdout(io.StringIO()):
                self.assertFalse(cli_menu._ensure_saved_credential(str(cfg)))

            with patch("cli_menu.subprocess.call", side_effect=KeyboardInterrupt), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(cli_menu._run_cli(["status"], str(cfg)), 130)

    def test_isolated_nonexistent_bank_dir_never_writes_production_bank(self):
        with tempfile.TemporaryDirectory() as td:
            iso_dir = os.path.join(td, "new_isolated_bank")
            self.assertFalse(os.path.exists(iso_dir))

            # 1. ExamAutomator._record_missing 写入新隔离目录
            eb = ExamBank.__new__(ExamBank)
            eb.by_title = {}
            eb._keys = []
            auto = ExamAutomator(eb, {"bank_dir": iso_dir})
            auto._record_missing(
                {"courseId": "1", "title": "测试课"},
                {"exam_id": "99", "title": "测试考"},
                [{"num": 1, "type": "单选题", "stem": "隔离目录缺题测试", "options": []}],
            )
            self.assertTrue(os.path.isfile(os.path.join(iso_dir, "exam_missing.json")))

            # 2. VideoQuizSolver._persist_video_answer 写入新隔离目录
            iso_dir2 = os.path.join(td, "new_video_bank")
            cx = Mock()
            cx.kwargs = {"bank_dir": iso_dir2, "auto_harvest_bank": True}
            cx.tiku = None
            solver = VideoQuizSolver(cx, Mock(), {"courseId": "1", "clazzId": "2"}, {"objectid": "o"})
            solver._persist_video_answer("隔离弹题测试", "A", {"A": "答案甲"}, "单选题")
            self.assertTrue(os.path.isfile(os.path.join(iso_dir2, "answers.json")))
            self.assertTrue(os.path.isfile(os.path.join(iso_dir2, "exam_answers.json")))

    def test_local_tiku_works_when_only_exam_bank_exists(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "exam_answers.json").write_text(
                json.dumps({"by_title": {"仅考试库存在题": {"type": "单选题", "answer_texts": ["唯一答案"]}}}, ensure_ascii=False),
                encoding="utf-8",
            )
            t = TikuLocal()
            t.config_set({"bank_dir": td, "submit": "true", "cover_rate": "0.8"})
            t.init_tiku()
            self.assertFalse(t.DISABLE)
            self.assertEqual(t.query({"title": "仅考试库存在题", "type": "single"}), "唯一答案")


if __name__ == "__main__":
    unittest.main()
