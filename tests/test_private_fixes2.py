# -*- coding: utf-8 -*-
"""2026-12-27 晚：在线考试 Tiku 回退/缺题补全、浏览器通道回退、专题阅读时长单元测试。"""
import inspect
import json
import os
import tempfile
import unittest

from api import exam as exam_mod
from api.exam import ExamAutomator, ExamBank, run_exams
from api import special_read
import main as main_mod


def _make_bank():
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"by_title": {}}, f)
    return path


class _FakeChromium:
    def __init__(self, fail_channels):
        self.fail = set(fail_channels)
        self.calls = []

    def launch(self, **kwargs):
        ch = kwargs.get("channel")
        self.calls.append(ch)
        if ch in self.fail:
            raise RuntimeError("channel missing: %s" % ch)
        return {"channel": ch}


class _FakePW:
    def __init__(self, fail_channels):
        self.chromium = _FakeChromium(fail_channels)


class _FakeTiku:
    def __init__(self, answers):
        self.answers = answers
        self.infos = None

    def query_all(self, q_infos, query_delay=0):
        self.infos = q_infos
        return list(self.answers)


class PrivateFixes2Test(unittest.TestCase):
    def setUp(self):
        self.path = _make_bank()
        self.bank = ExamBank(self.path)

    def tearDown(self):
        try:
            os.remove(self.path)
        except OSError:
            pass

    def test_exam_automator_defaults(self):
        a = ExamAutomator(self.bank, {})
        self.assertAlmostEqual(a.min_cover, 0.5)
        self.assertTrue(a.fill_missing)
        a2 = ExamAutomator(self.bank, {"fill_missing": "false", "min_cover_rate": "0.8"})
        self.assertFalse(a2.fill_missing)
        self.assertAlmostEqual(a2.min_cover, 0.8)

    def test_labels_from_tiku_answer(self):
        q_single = {"type": "单选题", "options": [
            {"label": "A", "text": "甲"}, {"label": "B", "text": "乙"}, {"label": "C", "text": "丙"}]}
        q_multi = {"type": "多选题", "options": [
            {"label": "A", "text": "甲"}, {"label": "B", "text": "乙"}, {"label": "C", "text": "丙"}]}
        q_judge = {"type": "判断题", "options": [
            {"label": "A", "text": "对"}, {"label": "B", "text": "错"}]}
        a = ExamAutomator(self.bank, {})
        self.assertEqual(a._labels_from_tiku_answer(q_single, "B"), ["B"])
        self.assertEqual(a._labels_from_tiku_answer(q_multi, "A,C"), ["A", "C"])
        self.assertEqual(a._labels_from_tiku_answer(q_multi, "甲|丙"), ["A", "C"])
        self.assertEqual(a._labels_from_tiku_answer(q_judge, "对"), ["A"])
        self.assertEqual(a._labels_from_tiku_answer(q_judge, "错"), ["B"])
        self.assertIsNone(a._labels_from_tiku_answer(q_single, ""))

    def test_guess_labels(self):
        single = {"type": "单选题", "options": [{"label": "A"}, {"label": "B"}, {"label": "C"}]}
        multi = {"type": "多选题", "options": [{"label": "A"}, {"label": "B"}, {"label": "C"}, {"label": "D"}]}
        judge = {"type": "判断题", "options": [{"label": "A"}, {"label": "B"}]}
        labs = ExamAutomator._guess_labels(single)
        self.assertEqual(len(labs), 1)
        labs = ExamAutomator._guess_labels(multi)
        self.assertEqual(len(labs), 2)
        self.assertEqual(len(set(labs)), 2)
        self.assertEqual(len(ExamAutomator._guess_labels(judge)), 1)

    def test_tiku_fallback_maps_answers_and_passes_exam_mode(self):
        q1 = {"qid": "q1", "num": 1, "type": "单选题", "stem": "题一", "options": [
            {"label": "A", "text": "甲"}, {"label": "B", "text": "乙"}]}
        q2 = {"qid": "q2", "num": 2, "type": "判断题", "stem": "题二", "options": [
            {"label": "A", "text": "对"}, {"label": "B", "text": "错"}]}
        fake = _FakeTiku(["A", "错"])
        a = ExamAutomator(self.bank, {}, tiku=fake)
        out = a._tiku_fallback([q1, q2])
        self.assertEqual(out, {"q1": ["A"], "q2": ["B"]})
        self.assertTrue(all(info.get("exam_mode") is True for info in fake.infos))

    def test_launch_channel_fallback_order(self):
        pw = _FakePW(fail_channels={"msedge"})
        a = ExamAutomator(self.bank, {"browser_channel": "msedge", "headless": "true"})
        res = a.launch(pw)
        self.assertEqual(res, {"channel": "chrome"})
        self.assertEqual(pw.chromium.calls, ["msedge", "chrome"])

        pw2 = _FakePW(fail_channels={"chrome"})
        a2 = ExamAutomator(self.bank, {"browser_channel": "chrome", "headless": "true"})
        res2 = a2.launch(pw2)
        self.assertEqual(res2, {"channel": "msedge"})
        self.assertEqual(pw2.chromium.calls, ["chrome", "msedge"])

    def test_run_exams_accepts_tiku_and_precheck_is_warning(self):
        self.assertIn("tiku", inspect.signature(run_exams).parameters)
        src = inspect.getsource(run_exams)
        self.assertIn("仍尝试进入考试", src)
        self.assertNotIn("暂不进入考试", src)

    def test_main_exam_defaults_and_loader(self):
        cfg = main_mod.default_exam_config()
        self.assertAlmostEqual(cfg["min_cover_rate"], 0.5)
        self.assertTrue(cfg["fill_missing"])
        fd, path = tempfile.mkstemp(suffix=".ini")
        os.close(fd)
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("[exam]\nfill_missing = false\nmin_cover_rate = 0.7\n")
            loaded = main_mod.load_exam_config(path)
            self.assertFalse(loaded["fill_missing"])
            self.assertAlmostEqual(loaded["min_cover_rate"], 0.7)
        finally:
            os.remove(path)
        sig = inspect.signature(main_mod._run_exam_phase)
        self.assertIn("tiku", sig.parameters)

    def test_special_read_default_wait(self):
        self.assertGreaterEqual(special_read.DEFAULT_WAIT_SECONDS, 60)

    def test_tiku_exam_mode_prefers_exam_bank_text(self):
        from api.answer import TikuLocal, normalize_title
        t = TikuLocal.__new__(TikuLocal)
        t.DISABLE = False
        t.by_id = {"q1": "BCD"}
        t.by_title = {}
        title = "示例多选题"
        t.exam_entries = {normalize_title(title): {"type": "多选题", "answer_texts": ["甲", "乙", "丙", "丁"]}}
        info = {"id": "q1", "title": title, "type": "multiple"}
        self.assertEqual(t._query(dict(info, exam_mode=True)), "甲|乙|丙|丁")
        self.assertEqual(t._query(dict(info, exam_mode=False)), "B,C,D")


if __name__ == "__main__":
    unittest.main()
