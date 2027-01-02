# -*- coding: utf-8 -*-
"""自动补全交卷 + 自动重考闭环 + 缺题沉淀 单元测试（2026-12-27 晚）。"""
import json
import os
import tempfile
import unittest

from api.exam import ExamAutomator, parse_retake_info
import main as main_mod


def _tmp_bank():
    fd, path = tempfile.mkstemp(suffix=".json")
    os.close(fd)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"by_title": {}}, f)
    return path


class _SeqAutomator(ExamAutomator):
    def __init__(self, sequence, cfg=None):
        super().__init__(
            bank=None,
            config=cfg or {"auto_retake": "true", "retake_max_times": "1"},
            tiku=None,
        )
        self.seq = list(sequence)
        self.resets = []

    def _run_attempt(self, context, course, item, reset=False):
        self.resets.append(reset)
        return dict(self.seq.pop(0))


def _submitted(score="80", guessed=None, left=1, policy=True):
    return {
        "course": "测试课", "title": "测试考试", "status": "submitted",
        "score": score, "final_score": score, "guessed": guessed or [],
        "retake_left": left, "best_score_policy": policy,
        "cover": 0.8, "message": "交卷成功",
    }


class RetakeTests(unittest.TestCase):
    def test_parse_retake_info(self):
        txt = "本次成绩 98.0 分 最终成绩 98.0 分 本次考试允许重考 1 次，已重考 0 次 教师已设置取最高成绩为最终成绩"
        info = parse_retake_info(txt)
        self.assertEqual(info["retake_allowed"], 1)
        self.assertEqual(info["retake_used"], 0)
        self.assertEqual(info["retake_left"], 1)
        self.assertTrue(info["best_score_policy"])
        info2 = parse_retake_info("允许重考2次，已重考2次，不覆盖最高成绩")
        self.assertEqual(info2["retake_left"], 0)
        self.assertFalse(info2["best_score_policy"])
        # 计数来自可见 inner_text，取最高策略位于隐藏弹窗 HTML，二者合并解析
        info3 = parse_retake_info(
            "本次考试允许重考1次，已重考0次\n"
            "<div id='confirmRetestWin' style='display:none'>本次考试教师已设置取最高成绩为最终成绩</div>"
        )
        self.assertEqual(info3["retake_left"], 1)
        self.assertTrue(info3["best_score_policy"])

    def test_config_defaults_and_loader(self):
        cfg = main_mod.default_exam_config()
        self.assertTrue(cfg["auto_retake"])
        self.assertEqual(cfg["retake_max_times"], 1)
        self.assertEqual(cfg["retake_pass_score"], 60.0)
        fd, path = tempfile.mkstemp(suffix=".ini")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            f.write("[exam]\nauto_retake = true\nretake_max_times = 2\nretake_pass_score = 75\nfill_missing = true\n")
        loaded = main_mod.load_exam_config(path)
        os.remove(path)
        self.assertTrue(loaded["auto_retake"])
        self.assertEqual(loaded["retake_max_times"], 2)
        self.assertEqual(loaded["retake_pass_score"], 75.0)

    def test_should_auto_retake_rules(self):
        a = _SeqAutomator([])
        self.assertTrue(a._should_auto_retake(_submitted(score="80", guessed=[3])))
        self.assertTrue(a._should_auto_retake(_submitted(score="55", guessed=[])))
        self.assertFalse(a._should_auto_retake(_submitted(score="80", guessed=[])))
        self.assertFalse(a._should_auto_retake(_submitted(score="100", guessed=[3])))
        self.assertFalse(a._should_auto_retake(_submitted(score="80", guessed=[3], left=0)))
        self.assertFalse(a._should_auto_retake(_submitted(score="80", guessed=[3], policy=False)))
        self.assertFalse(a._should_auto_retake({**_submitted(), "status": "unknown"}))

    def test_auto_retake_happens_once_when_guessed(self):
        a = _SeqAutomator([_submitted(score="80", guessed=[1, 2]),
                           _submitted(score="96", guessed=[])])
        res = a.process_exam(None, {"title": "测试课"}, {"title": "测试考试"})
        self.assertEqual(a.resets, [False, True])
        self.assertEqual(res["retake_count"], 1)
        self.assertEqual(res["score"], "96")
        self.assertEqual(len(res["retake_history"]), 2)

    def test_no_retake_when_all_known_but_below_pass(self):
        a = _SeqAutomator([_submitted(score="90", guessed=[]),
                           _submitted(score="100", guessed=[])])
        res = a.process_exam(None, {"title": "测试课"}, {"title": "测试考试"})
        self.assertEqual(a.resets, [False])
        self.assertEqual(res["retake_count"], 0)

    def test_retake_stops_when_new_attempt_not_submitted(self):
        a = _SeqAutomator([_submitted(score="70", guessed=[1]),
                           {"status": "error", "message": "验证码失败", "guessed": []}])
        res = a.process_exam(None, {"title": "测试课"}, {"title": "测试考试"})
        self.assertEqual(res["retake_count"], 1)
        self.assertEqual(res["status"], "submitted")
        self.assertIn("retake_error", res)

    def test_record_missing_dedupe(self):
        a = _SeqAutomator([])
        fd, path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.remove(path)
        course = {"courseId": "270000000", "title": "测试课"}
        item = {"exam_id": "999", "title": "测试考试"}
        q1 = {"num": 1, "type": "单选题", "stem": "题目一（ ）", "options": [{"label": "A", "text": "甲", "data": "x"}, {"label": "B", "text": "乙"}]}
        q2 = {"num": 2, "type": "判断题", "stem": "题目二", "options": [{"label": "A", "text": "对"}, {"label": "B", "text": "错"}]}
        a._record_missing(course, item, [q1, q2], path=path)
        a._record_missing(course, item, [q1], path=path)
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        os.remove(path)
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["items"][0]["seen_count"], 2)
        self.assertEqual(data["items"][0]["options"], [{"label": "A", "text": "甲"}, {"label": "B", "text": "乙"}])
        self.assertEqual(data["items"][1]["stem"], "题目二")


if __name__ == "__main__":
    unittest.main()
