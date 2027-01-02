# -*- coding: utf-8 -*-
"""私有版修复单元测试：题干规范化、考试题库兜底、submit_low_cover、考试前任务点校验。"""
import json
import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.answer import TikuLocal, normalize_title
from api.exam import _fetch_course_progress, normalize_option, normalize_stem


class NormalizeTests(unittest.TestCase):
    def test_radical_variants_are_equivalent(self):
        self.assertEqual(normalize_title("⻛格"), normalize_title("风格"))
        self.assertEqual(normalize_title("1【判断题】⻛格⻋辆⻝品"), normalize_title("风格车辆食品"))
        self.assertEqual(normalize_stem("1【单选题】⻛格"), normalize_stem("风格"))
        self.assertEqual(normalize_option("⻋辆"), normalize_option("车辆"))

    def test_year_and_number_prefix_preserved(self):
        self.assertTrue(normalize_title("2024年政府工作报告").startswith("2024年"))
        self.assertTrue(normalize_title("35岁以下的青年").startswith("35岁"))
        self.assertTrue(normalize_stem("2023年1月1日").startswith("2023年"))
        # 小数开头的题干不能被当成“题号.”删掉
        # 归一化会去标点（"." 被删），这里只验证前缀数字未被当成题号删掉
        self.assertFalse(normalize_title("1.5倍体细胞").startswith("5倍"))
        self.assertFalse(normalize_stem("3.14是圆周率").startswith("14是"))
        # 选项文本中的前导数字同样不能被当成题号删掉
        self.assertEqual(normalize_option("70"), "70")
        self.assertEqual(normalize_option("0.8"), "08")


class LocalTikuTests(unittest.TestCase):
    def _make_tiku(self, td, quiz, exam):
        qp = os.path.join(td, "quiz.json")
        ep = os.path.join(td, "exam_answers.json")
        with open(qp, "w", encoding="utf-8") as f:
            json.dump(quiz, f, ensure_ascii=False)
        with open(ep, "w", encoding="utf-8") as f:
            json.dump(exam, f, ensure_ascii=False)
        t = TikuLocal()
        t.config_set({"local_bank": qp, "submit_low_cover": "true"})
        t._init_tiku()
        return t

    def test_exam_bank_fallback_and_low_cover_flag(self):
        with tempfile.TemporaryDirectory() as td:
            quiz = {"by_id": {"1": "A"}, "by_title": {"已有题目": "B"}}
            exam = {
                "by_title": {
                    "需要兜底的单选": {"type": "单选题", "answer_texts": ["正确答案文本"]},
                    "需要兜底的多选": {"type": "多选题", "answer_texts": ["甲", "乙"]},
                    "需要兜底的判断": {"type": "判断题", "answer_texts": ["错"]},
                }
            }
            t = self._make_tiku(td, quiz, exam)
            self.assertFalse(t.DISABLE)
            self.assertTrue(t.SUBMIT_LOW_COVER)
            self.assertEqual(len(t.exam_entries), 3)
            self.assertEqual(t.query({"title": "需要兜底的单选", "type": "single"}), "正确答案文本")
            self.assertEqual(t.query({"title": "需要兜底的多选", "type": "multiple"}), "甲|乙")
            self.assertEqual(t.query({"title": "需要兜底的判断", "type": "judgement"}), "错")
            # 本地章节题库仍优先
            self.assertEqual(t.query({"id": "1", "title": "已有题目", "type": "single"}), "A")

    def test_low_cover_flag_false_by_default(self):
        with tempfile.TemporaryDirectory() as td:
            t = TikuLocal()
            qp = os.path.join(td, "quiz.json")
            with open(qp, "w", encoding="utf-8") as f:
                json.dump({"by_id": {"1": "A"}, "by_title": {}}, f, ensure_ascii=False)
            t.config_set({"local_bank": qp})
            t._init_tiku()
            self.assertFalse(t.SUBMIT_LOW_COVER)


class ProgressPrecheckTests(unittest.TestCase):
    class _Resp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            return None

        def json(self):
            return self._payload

    class _Session:
        def __init__(self, payload=None, exc=None):
            self.payload = payload
            self.exc = exc
            self.params = None

        def get(self, url, params=None, headers=None, timeout=None):
            self.params = params
            if self.exc:
                raise self.exc
            return ProgressPrecheckTests._Resp(self.payload)

    def test_parses_job_progress(self):
        s = self._Session({"jobArray": [{"clazzId": 161666343, "jobCount": 62, "jobFinishCount": 52}]})
        res = _fetch_course_progress(s, [{"clazzId": "161666343", "cpi": "605196765"}])
        self.assertEqual(res, {"161666343": {"jobCount": 62, "jobFinishCount": 52}})
        self.assertEqual(s.params, {"clazzPersonStr": "161666343_605196765"})

    def test_failure_returns_empty(self):
        s = self._Session(exc=RuntimeError("network"))
        self.assertEqual(_fetch_course_progress(s, [{"clazzId": "1", "cpi": "2"}]), {})
        s2 = self._Session({"jobArray": []})
        self.assertEqual(_fetch_course_progress(s2, [{"clazzId": "", "cpi": ""}]), {})


if __name__ == "__main__":
    unittest.main()
