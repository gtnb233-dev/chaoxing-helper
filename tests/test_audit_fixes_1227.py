# -*- coding: utf-8 -*-
"""2026-12-27 代码审查 10 项修复回归测试。"""
import configparser
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

import main as main_mod
from api.answer import TikuLocal, normalize_title, strip_question_number
from api.base import Account, Chaoxing, StudyResult
from api.exam import ExamAutomator, ExamBank


class AuditFixesTests(unittest.TestCase):
    def setUp(self):
        fd, self.bank_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        with open(self.bank_path, "w", encoding="utf-8") as f:
            json.dump({"by_title": {}}, f)
        self.bank = ExamBank(self.bank_path)

    def tearDown(self):
        try:
            os.remove(self.bank_path)
        except OSError:
            pass

    def test_exam_mode_blocks_quiz_letter_only_answers(self):
        t = TikuLocal.__new__(TikuLocal)
        t.DISABLE = False
        t.by_id = {"q1": "B", "q2": "A,C", "q3": "对", "q4": "具体答案原文"}
        t.by_title = {}
        t.exam_entries = {}
        # 乱序考试绝不能套用章节题库的纯字母答案
        self.assertIsNone(t._query({"id": "q1", "title": "单选", "type": "single", "exam_mode": True}))
        self.assertIsNone(t._query({"id": "q2", "title": "多选", "type": "multiple", "exam_mode": True}))
        # 判断题和文本答案允许回退
        self.assertEqual(t._query({"id": "q3", "title": "判断", "type": "judgement", "exam_mode": True}), "对")
        self.assertEqual(t._query({"id": "q4", "title": "文本", "type": "single", "exam_mode": True}), "具体答案原文")
        # 章节测验正常模式不受影响
        self.assertEqual(t._query({"id": "q1", "title": "单选", "type": "single", "exam_mode": False}), "B")
        self.assertEqual(t._query({"id": "q2", "title": "多选", "type": "multiple", "exam_mode": False}), "A,C")

    def test_labels_from_tiku_answer_prefers_option_text_over_prefix_letter(self):
        q = {
            "type": "单选题",
            "options": [
                {"label": "A", "text": "干扰项甲"},
                {"label": "B", "text": "正确项乙"},
            ],
        }
        a = ExamAutomator(self.bank, {})
        # 返回 "A. 正确项乙" 时应按原文映射到当前页的 B，而不是盲选 A
        self.assertEqual(a._labels_from_tiku_answer(q, "A. 正确项乙"), ["B"])

    def test_exam_automator_zero_config_not_overridden(self):
        a = ExamAutomator(
            self.bank,
            {"retake_max_times": 0, "retake_pass_score": 0, "min_cover_rate": 0},
        )
        self.assertEqual(a.retake_max_times, 0)
        self.assertEqual(a.retake_pass_score, 0.0)
        self.assertEqual(a.min_cover, 0.0)

    def test_guess_labels_avoids_previous_guesses(self):
        q_judge = {
            "type": "判断题",
            "options": [{"label": "A", "text": "对"}, {"label": "B", "text": "错"}],
        }
        sig_a = ExamAutomator._option_signature(q_judge, ["A"])
        for _ in range(10):
            self.assertEqual(ExamAutomator._guess_labels(q_judge, avoid=[sig_a]), ["B"])

        q_single = {
            "type": "单选题",
            "options": [
                {"label": "A", "text": "甲"},
                {"label": "B", "text": "乙"},
                {"label": "C", "text": "丙"},
            ],
        }
        avoid = [
            ExamAutomator._option_signature(q_single, ["A"]),
            ExamAutomator._option_signature(q_single, ["B"]),
        ]
        self.assertEqual(ExamAutomator._guess_labels(q_single, avoid=avoid), ["C"])

    def test_strip_question_number_preserves_year(self):
        self.assertEqual(strip_question_number("2020年疫情期间（2.0分）"), "2020年疫情期间")
        self.assertEqual(strip_question_number("12. 35岁以上人群（1.5分）"), "35岁以上人群")
        self.assertEqual(strip_question_number("3【单选题】测试题"), "【单选题】测试题")

    def test_local_tiku_inherits_submit_low_cover(self):
        with tempfile.TemporaryDirectory() as td:
            qp = os.path.join(td, "quiz_answers.json")
            with open(qp, "w", encoding="utf-8") as f:
                json.dump({"by_id": {"1": "A"}, "by_title": {}}, f)
            local = TikuLocal()
            local.config_set({
                "submit": "true",
                "submit_low_cover": "true",
                "cover_rate": "0.8",
                "true_list": "对",
                "false_list": "错",
                "local_bank": qp,
            })
            local.init_tiku()
            self.assertTrue(local.SUBMIT_LOW_COVER)

    def test_video_status_errors_do_not_crash(self):
        cx = Chaoxing(account=Account("u", "p"))
        cx.get_fid = Mock(return_value="1024")
        bad_resp = Mock(status_code=502)
        bad_resp.json.side_effect = ValueError("not json")
        fake_session = Mock()
        fake_session.get.return_value = bad_resp

        # _refresh_video_status 不应因日志格式化抛 TypeError
        self.assertIsNone(cx._refresh_video_status(fake_session, {"objectid": "obj1"}, "Video"))
        # study_video 遇到 502 / 非 JSON 应安全返回 ERROR
        with patch("api.base.SessionManager.get_session", return_value=fake_session):
            res = cx.study_video({"courseId": "1"}, {"objectid": "obj1", "playTime": 0, "name": "v"}, {})
        self.assertEqual(res, StudyResult.ERROR)

    def test_special_read_skips_duplicate_within_same_run(self):
        cx = Chaoxing(account=Account("u", "p"))
        course = {"courseId": "1", "clazzId": "2"}
        job = {"special": True, "title": "专题", "djobid": "read-1", "jobid": "read-1"}
        job_info = {"knowledgeid": "3"}
        with patch("api.base.SessionManager.get_session", return_value=Mock()), \
                patch("api.special_read.open_special_read", return_value=True) as mock_open:
            r1 = cx.study_read(course, job, job_info)
            r2 = cx.study_read(course, job, job_info)
        self.assertEqual(r1, StudyResult.SUCCESS)
        self.assertEqual(r2, StudyResult.SUCCESS)
        self.assertEqual(mock_open.call_count, 1)

    def test_run_exam_phase_treats_unknown_as_failure(self):
        with patch("api.exam.run_exams", return_value=[{"status": "unknown", "title": "考1"}]):
            res = main_mod._run_exam_phase([{"title": "课1"}], {"enabled": True})
        self.assertIsNone(res)

    def test_default_configs_have_allow_retake_false(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for name in ("config.ini", "config_template.ini"):
            cp = configparser.ConfigParser(interpolation=None)
            cp.read(os.path.join(root, name), encoding="utf-8-sig")
            self.assertEqual(cp.get("exam", "allow_retake").strip().lower(), "false", name)

    def test_ddddocr_slider_fallback_alignment_and_bounds(self):
        import numpy as np
        a = ExamAutomator(self.bank, {})
        fake_ocr = Mock()
        fake_ocr.slide_match.return_value = {"target": [180, 40, 230, 90]}
        a._slide_ocr = fake_ocr
        big = np.zeros((160, 320, 3), dtype=np.uint8)
        sm = np.zeros((160, 60, 4), dtype=np.uint8)
        # x0=10, x1=55, w=320 -> gap_x=180 应换算为 left = 180 - 10 = 170
        self.assertEqual(a._solve_captcha_ddddocr(big, sm, 10, 55, 20, 70, 320), 170)
        # 越界坐标应返回 None
        fake_ocr.slide_match.return_value = {"target": [310, 40, 350, 90]}
        self.assertIsNone(a._solve_captcha_ddddocr(big, sm, 10, 55, 20, 70, 320))
        # 不可用时静默返回 None
        a._slide_ocr = False
        self.assertIsNone(a._solve_captcha_ddddocr(big, sm, 10, 55, 20, 70, 320))

    def test_cx_captcha_submit_disables_redirects_and_closes(self):
        from api.captcha import CxCaptcha
        with CxCaptcha("UA", "k=v", ocr=None) as cap:
            fake_sess = Mock()
            fake_sess.get.side_effect = [
                Mock(status_code=200, headers={"Content-Type": "image/png;charset=utf-8"}, content=b"PNG"),
                Mock(status_code=302),
                Mock(status_code=200),
            ]
            cap.s = fake_sess
            self.assertEqual(cap.getCaptcha(), b"PNG")
            self.assertTrue(cap.submitCaptcha("abcd"))
            self.assertFalse(cap.submitCaptcha("wrong"))
            # 确认 submitCaptcha 传入 allow_redirects=False
            _, submit_kwargs = fake_sess.get.call_args_list[1]
            self.assertFalse(submit_kwargs.get("allow_redirects"))
            self.assertIn("timeout", submit_kwargs)
        fake_sess.close.assert_called_once()

    def test_video_quiz_radical_cache_and_multiple_order(self):
        from api import video_quiz
        self.assertEqual(video_quiz.normalize_stem("⻛⻋测试"), video_quiz.normalize_stem("风车测试"))
        cands = video_quiz._candidate_answers(["A", "B", "C"], "多选题")
        # 多选题优先 2 项组合，最后才补单项兜底
        self.assertEqual(cands[:4], ["A,B", "A,C", "B,C", "A,B,C"])
        self.assertEqual(cands[4:], ["A", "B", "C"])
        b1 = video_quiz._get_cached_bank()
        b2 = video_quiz._get_cached_bank()
        self.assertIs(b1, b2)

    def test_filter_courses_accepts_chinese_comma_and_spaces(self):
        import io
        from contextlib import redirect_stdout
        all_courses = [
            {"courseId": "101", "clazzId": "1", "cpi": "1", "title": "课A"},
            {"courseId": "102", "clazzId": "2", "cpi": "1", "title": "课B"},
        ]
        for raw in ("101，102", "101 102", "101；102"):
            with redirect_stdout(io.StringIO()):
                with patch("builtins.input", return_value=raw):
                    picked = main_mod.filter_courses(all_courses, [])
            self.assertEqual([c["courseId"] for c in picked], ["101", "102"])


if __name__ == "__main__":
    unittest.main()
