# -*- coding: utf-8 -*-
"""在线考试模块单元测试：题库匹配、预览解析、考试列表解析。"""
import json
import os
import sys
import tempfile
import unittest
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.bank_store import resolve_bank_dir
from api.exam import (
    ExamBank,
    cookies_from_session,
    is_pending_exam,
    normalize_option,
    normalize_stem,
    parse_exam_list_html,
    parse_go_test_args,
    parse_preview_html,
    parse_view_exam_args,
    pick_captcha_target,
)


class ExamBankTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bank = ExamBank(os.path.join(resolve_bank_dir(), "exam_answers.json"))

    @staticmethod
    def _q(stem, qtype, options):
        return {
            "stem": stem,
            "type": qtype,
            "options": [{"label": l, "text": t} for l, t in options],
        }

    def test_bank_loaded_with_reasonable_size(self):
        self.assertGreaterEqual(len(self.bank.by_title), 500)

    def test_single_choice_exact_match(self):
        q = self._q(
            "六顶思考帽法中代表希望、创意 创新的思考方式的颜色是()。",
            "单选题",
            [("A", "绿色"), ("B", "黄色"), ("C", "白色"), ("D", "红色")],
        )
        m = self.bank.match_question(q)
        self.assertIsNotNone(m)
        self.assertEqual(m["labels"], ["A"])
        self.assertTrue(m["match"].startswith("exact"))

    def test_numeric_option_text_preserved(self):
        q = self._q(
            "根据《2020中国整理行业白皮书》显示，时下流行的整理收纳师，处于婚育年龄的26-40岁女性占比为（）。",
            "单选题",
            [("A", "0.5"), ("B", "0.8"), ("C", "0.7"), ("D", "0.95")],
        )
        m = self.bank.match_question(q)
        self.assertIsNotNone(m)
        self.assertEqual(m["labels"], ["B"])

    def test_judgement_maps_by_text_not_letter(self):
        q = self._q(
            "劳动是光荣的，劳动从来都是受到尊重的，劳动者也都享有应有的尊严。（）",
            "判断题",
            [("A", "对"), ("B", "错")],
        )
        m = self.bank.match_question(q)
        self.assertIsNotNone(m)
        self.assertEqual(m["labels"], ["B"])
        # 交换对/错的显示顺序，答案应映射到交换后的标签
        q2 = self._q(
            "劳动是光荣的，劳动从来都是受到尊重的，劳动者也都享有应有的尊严。（）",
            "判断题",
            [("A", "错"), ("B", "对")],
        )
        self.assertEqual(self.bank.match_question(q2)["labels"], ["A"])

    def test_unknown_question_returns_none(self):
        q = self._q("这是一道题库里完全不存在的陌生题目。", "单选题", [("A", "甲"), ("B", "乙")])
        self.assertIsNone(self.bank.match_question(q))

    def test_normalize_helpers(self):
        self.assertEqual(normalize_stem("1.【单选题】下列关于创新的说法"), normalize_stem("下列关于创新的说法"))
        # 选项文本不能去掉前导数字，否则 70/80 会被误判成空
        self.assertEqual(normalize_option("70"), "70")
        self.assertEqual(normalize_option("0.8"), "08")
        self.assertEqual(normalize_option(" 0.8 "), "08")

    def test_bank_numeric_answer_text_not_dropped(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bank.json")
            data = {
                "_meta": {"count": 2},
                "by_title": {
                    "某道数字选项题": {"type": "单选题", "answer_texts": ["70"]},
                    "某道判断题": {"type": "判断题", "answer_texts": ["错"]},
                },
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            b = ExamBank(path)
            q = self._q("某道数字选项题", "单选题", [("A", "60"), ("B", "70"), ("C", "80")])
            self.assertEqual(b.match_question(q)["labels"], ["B"])
            qj = self._q("某道判断题", "判断题", [("A", "对"), ("B", "错")])
            self.assertEqual(b.match_question(qj)["labels"], ["B"])


class ExamListParserTests(unittest.TestCase):
    HTML = """
    <div class="bottomList">
      <li>
        <p class="overHidden2">创新思维训练</p>
        <p class="status">待做</p>
        <div onclick="goTest('270025338','11628981','172302421','2027-01-10 23:59','589761255','false','enc123','0');">进入考试</div>
      </li>
      <li>
        <p class="overHidden2">已完成的考试</p>
        <p class="status">已完成</p>
        <div onclick="goTest('270025338','11628982','172302422','2027-01-10 23:59','589761256','false','enc456','1');">查看</div>
      </li>
      <li>
        <p class="overHidden2">重考考试</p>
        <p class="status">待做</p>
        <div onclick="goTest('270025338','11628983','172302423','2027-01-10 23:59','589761257','true','enc789','0');">重考</div>
      </li>
    </div>
    """

    def test_parse_go_test_args(self):
        args = parse_go_test_args("goTest('270025338','11628981','172302421','2027-01-10 23:59','589761255','false','enc123','0');")
        self.assertEqual(len(args), 8)
        self.assertEqual(args[0], "270025338")
        self.assertEqual(args[1], "11628981")
        self.assertEqual(args[4], "589761255")
        self.assertEqual(args[5], "false")
        self.assertEqual(args[6], "enc123")
        self.assertEqual(args[7], "0")
        self.assertEqual(parse_go_test_args("not-a-call"), [])

    def test_parse_go_test_args_tolerates_prefix_and_whitespace(self):
        onclick = " return goTest( '270025338' , '11628981', '172302421', '2027-01-10 23:59', '589761255', 'true', 'enc123', '0' ) ; "
        args = parse_go_test_args(onclick)
        self.assertEqual(len(args), 8)
        self.assertEqual(args[0], "270025338")
        self.assertEqual(args[5], "true")
        self.assertEqual(args[6], "enc123")

    def test_parse_view_exam_answer_item(self):
        html = """<div class="bottomList"><li>
          <p class="overHidden2">形势与政策2026年秋</p>
          <p class="status">已完成</p>
          <div onclick="viewExamAnswer('11485674','172128809')">查看</div>
        </li></div>"""
        items = parse_exam_list_html(html)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item["title"], "形势与政策2026年秋")
        self.assertEqual(item["status"], "已完成")
        self.assertTrue(item["view_answer"])
        self.assertEqual(item["exam_id"], "11485674")
        self.assertEqual(item["answer_id"], "172128809")
        self.assertFalse(is_pending_exam(item))
        self.assertEqual(parse_view_exam_args("viewExamAnswer('1','2')"), ["1", "2"])

    def test_parse_exam_list_html(self):
        items = parse_exam_list_html(self.HTML)
        self.assertEqual(len(items), 3)
        first = items[0]
        self.assertEqual(first["title"], "创新思维训练")
        self.assertEqual(first["status"], "待做")
        self.assertEqual(first["course_id"], "270025338")
        self.assertEqual(first["exam_id"], "11628981")
        self.assertEqual(first["answer_id"], "172302421")
        self.assertEqual(first["paper_id"], "589761255")
        self.assertFalse(first["is_retest"])
        self.assertEqual(first["enc"], "enc123")
        self.assertEqual(first["status_code"], "0")
        self.assertTrue(is_pending_exam(first))

    def test_is_pending_exam_rules(self):
        items = parse_exam_list_html(self.HTML)
        self.assertFalse(is_pending_exam(items[1]))  # 已完成
        # 重考且待做：is_pending 为 True，是否执行由 run_exams 的 allow_retake 决定
        self.assertTrue(is_pending_exam(items[2]))
        self.assertTrue(is_pending_exam({"status": "未开始"}))
        self.assertTrue(is_pending_exam({"status": ""}))
        self.assertFalse(is_pending_exam({"status": "已批阅"}))
        self.assertFalse(is_pending_exam({"status": "", "is_retest": "true"}))
        self.assertTrue(is_pending_exam({"status": "待提交"}))
        self.assertFalse(is_pending_exam({"status": "已过期"}))
        self.assertTrue(is_pending_exam({"status": ""}))
        self.assertFalse(is_pending_exam({"status": "", "view_answer": True}))

    def test_pick_captcha_target_guards_large_edge_shift(self):
        # NCC 峰值正确时，Canny 精修轻微偏移可以接受；偏移过大则回退 NCC 峰值
        self.assertEqual(pick_captcha_target(112, 0.972, 105), 112)
        self.assertEqual(pick_captcha_target(255, 0.973, 259), 259)
        self.assertEqual(pick_captcha_target(170, 0.977, 173), 173)
        self.assertEqual(pick_captcha_target(100, 0.99, None), 100)


class PreviewParserTests(unittest.TestCase):
    HTML = """
    <html><body>
    <div class="questionLi" data="111">
      <h3 class="mark_name">
        <span class="qnoText">1.</span>
        <div class="qnoRow">标记</div>
        <div style="overflow:hidden;">六顶思考帽法中代表希望、创意 创新的思考方式的颜色是()。</div>
      </h3>
      <input type="hidden" name="typeName111" value="单选题">
      <div class="answerBg" aria-checked="true"><span class="num_option check_answer" data="a1">A</span><div class="answer_p">绿色</div></div>
      <div class="answerBg"><span class="num_option" data="a2">B</span><div class="answer_p">黄色</div></div>
    </div>
    <div class="questionLi" data="222">
      <h3 class="mark_name"><span class="qnoText">2.</span><div style="overflow:hidden;">多选题干（）</div></h3>
      <input type="hidden" name="typeName222" value="多选题">
      <div class="answerBg"><span class="num_option_dx check_answer" data="b1">A</span><div class="answer_p">选项甲</div></div>
      <div class="answerBg" aria-checked="true"><span class="num_option_dx" data="b2">B</span><div class="answer_p">选项乙</div></div>
      <div class="answerBg"><span class="num_option_dx" data="b3">C</span><div class="answer_p">选项丙</div></div>
    </div>
    <div class="questionLi" data="333">
      <h3 class="mark_name"><span class="qnoText">3.</span><div style="overflow:hidden;">判断干（）</div></h3>
      <input type="hidden" name="typeName333" value="判断题">
      <div class="answerBg"><span class="num_option" data="c1">A</span><div class="answer_p">对</div></div>
      <div class="answerBg"><span class="num_option" data="c2">B</span><div class="answer_p">错</div></div>
    </div>
    </body></html>
    """

    def test_parse_preview_html(self):
        qs = parse_preview_html(self.HTML)
        self.assertEqual(len(qs), 3)
        q1, q2, q3 = qs
        self.assertEqual((q1["num"], q1["qid"], q1["type"]), (1, "111", "单选题"))
        self.assertIn("六顶思考帽", q1["stem"])
        self.assertEqual([o["label"] for o in q1["options"]], ["A", "B"])
        self.assertEqual(q1["options"][0]["text"], "绿色")
        self.assertEqual(q1["selected_labels"], ["A"])
        self.assertEqual((q2["num"], q2["qid"], q2["type"]), (2, "222", "多选题"))
        self.assertEqual([o["label"] for o in q2["options"]], ["A", "B", "C"])
        self.assertEqual(q2["selected_labels"], ["A", "B"])
        self.assertEqual(q3["selected_labels"], [])


class CookieConversionTests(unittest.TestCase):
    def test_domainless_cookies_are_kept(self):
        # cookies.txt 读入的 Cookie 往往没有 Domain，必须保留并挂到 .chaoxing.com
        session = requests.Session()
        session.cookies.set("JSESSIONID", "abc")
        session.cookies.set("_uid", "123")
        session.cookies.set("chaoxing_only", "yes", domain=".chaoxing.com")
        session.cookies.set("other_site", "x", domain="example.com")
        got = cookies_from_session(session)
        names = {c["name"] for c in got}
        self.assertIn("JSESSIONID", names)
        self.assertIn("_uid", names)
        self.assertIn("chaoxing_only", names)
        self.assertNotIn("other_site", names)
        self.assertTrue(all(c["domain"] == ".chaoxing.com" for c in got))


if __name__ == "__main__":
    unittest.main()
