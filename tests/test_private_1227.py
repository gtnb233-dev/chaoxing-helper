# -*- coding: utf-8 -*-
"""2026-12-27 修复单元测试：直播 JSON 兼容/完成判定、专题阅读参数与识别、劳动考试 4 题。"""
import os
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.decode import _process_read_task
from api.exam import ExamBank
from api.live import Live, LiveProcessor
from api.special_read import build_preview_params, extract_portal


def _json_response(text, status=200):
    r = Mock()
    r.text = text
    r.status_code = status
    r.raise_for_status.return_value = None
    return r


class LiveFinishTests(unittest.TestCase):
    def _live(self):
        att = {"property": {"title": "t", "streamName": "s", "vdoid": "v"}}
        return Live(att, {"userid": "100", "clazzId": "2", "knowledgeid": "3"}, "4")

    def test_do_finish_accepts_json_result_1(self):
        live = self._live()
        body = '{"result":1,"msg":"","legacy":"@success","data":{"accepted":true}}'
        with patch("api.live.SessionManager.get_session", return_value=Mock(get=Mock(return_value=_json_response(body)))):
            self.assertTrue(live.do_finish())

    def test_do_finish_accepts_legacy_plain_success(self):
        live = self._live()
        with patch("api.live.SessionManager.get_session", return_value=Mock(get=Mock(return_value=_json_response("@success")))):
            self.assertTrue(live.do_finish())

    def test_do_finish_rejects_failure_json(self):
        live = self._live()
        body = '{"result":0,"msg":"fail","data":{"accepted":false}}'
        with patch("api.live.SessionManager.get_session", return_value=Mock(get=Mock(return_value=_json_response(body)))):
            self.assertFalse(live.do_finish())

    def test_is_finished_by_percent_or_time(self):
        class Dummy:
            def __init__(self, data):
                self.data = data
            def get_status(self):
                return {"temp": {"data": self.data}}

        self.assertTrue(LiveProcessor.is_finished(Dummy({"percentValue": 100, "timeLong": 0, "duration": 100}))[0])
        self.assertTrue(LiveProcessor.is_finished(Dummy({"percentValue": 50, "timeLong": 100000, "duration": 100}))[0])
        self.assertFalse(LiveProcessor.is_finished(Dummy({"percentValue": 50, "timeLong": 50000, "duration": 100}))[0])
        self.assertFalse(LiveProcessor.is_finished(Dummy(None))[0])


class SpecialReadTests(unittest.TestCase):
    def test_build_preview_params_for_special(self):
        job = {"read_jobid": "", "djobid": "read-227637426", "jobid": "read-227637426", "enc": "ENC"}
        course = {"clazzId": "161656490", "courseId": "270025337"}
        p = build_preview_params(course, job, {"knowledgeid": "1296290409"})
        self.assertEqual(p["jobid"], "")
        self.assertEqual(p["djobid"], "read-227637426")
        self.assertEqual(p["knowledgeid"], "1296290409")
        self.assertEqual(p["clazzId"], "161656490")
        self.assertEqual(p["courseid"], "270025337")
        self.assertEqual(p["enc"], "ENC")
        self.assertEqual(p["type"], "read")

    def test_build_preview_params_for_normal(self):
        job = {"read_jobid": "read-249705972", "djobid": "", "jobid": "read-249705972", "enc": "E"}
        p = build_preview_params({"clazzId": "1", "courseId": "2"}, job, {"knowledgeid": "3"})
        self.assertEqual(p["jobid"], "read-249705972")
        self.assertEqual(p["djobid"], "read-249705972")

    def test_extract_portal(self):
        html = (
            'var id="OphkTest==";'
            'lookUrl = _HOST_CP2_ + "/zt/portal/" + id + "?_from_=" + from + "&rtag=" + rtag;'
            'var from="270_1_2_hash"; var rtag=""; var _fromV2_="";'
        )
        p = extract_portal(html)
        self.assertIsNotNone(p)
        self.assertEqual(p["portal_id"], "OphkTest==")
        self.assertEqual(p["from"], "270_1_2_hash")
        self.assertTrue(p["url"].endswith("/zt/portal/OphkTest==?_from_=270_1_2_hash&rtag=&_fromV2_="))
        self.assertIsNone(extract_portal("<html></html>"))


    def test_live_card_with_job_none_is_kept(self):
        from api.decode import _process_attachment_cards
        cards = [{
            "type": "live", "job": None, "isPassed": False,
            "property": {"title": "直播", "liveId": "1", "streamName": "s", "vdoid": "v"},
        }]
        jobs = _process_attachment_cards(cards)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["type"], "live")
        self.assertEqual(jobs[0]["name"], "直播")

    def test_decode_read_special_flag(self):
        card = {
            "type": "read",
            "jtoken": "T",
            "enc": "E",
            "otherInfo": "nodeId_1-cpi_2",
            "property": {"_jobid": "read-227637426", "id": "227637426", "title": "书", "module": "insertreadV2"},
        }
        job = _process_read_task(card)
        self.assertTrue(job["special"])
        self.assertEqual(job["read_jobid"], "")
        self.assertEqual(job["djobid"], "read-227637426")
        self.assertEqual(job["jobid"], "read-227637426")

    def test_decode_read_normal_flag(self):
        card = {
            "type": "read", "jobid": "read-249705972", "jtoken": "T",
            "property": {"_jobid": "read-249705972", "id": "249705972", "title": "书", "jobid": "read-249705972"},
        }
        job = _process_read_task(card)
        self.assertFalse(job["special"])
        self.assertEqual(job["read_jobid"], "read-249705972")


class LaborExamBank1227Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from api.bank_store import resolve_bank_dir
        cls.bank = ExamBank(os.path.join(resolve_bank_dir(), "exam_answers.json"))

    @staticmethod
    def _q(stem, qtype, options):
        return {"stem": stem, "type": qtype, "options": [{"label": l, "text": t} for l, t in options]}

    def test_four_new_labor_exam_questions(self):
        cases = [
            ("下列寓言故事中，暗含了按照人类的意愿，重新安排世界的意思的是哪一个？（）", "单选题",
             [("A", "滥竽充数"), ("B", "画蛇添足"), ("C", "愚公移山"), ("D", "守株待兔")], ["C"]),
            ("我们应该如何参与社区社会服务？（）", "多选题",
             [("A", "选择适合自己的社会服务内容"), ("B", "保持事不关己的态度"),
              ("C", "具备相应的社会服务能力"), ("D", "确保社区社会服务的质量")], ["A", "C", "D"]),
            ("石器时代通常包括哪几个阶段？（）", "多选题",
             [("A", "旧石器时代"), ("B", "新石器时代"), ("C", "史前石器时代"), ("D", "中石器时代")], ["A", "B", "D"]),
            ("子女对老人按月给付生活费用属于伦理孝。（）", "判断题", [("A", "对"), ("B", "错")], ["B"]),
        ]
        for stem, qtype, opts, expected in cases:
            with self.subTest(stem=stem):
                m = self.bank.match_question(self._q(stem, qtype, opts))
                self.assertIsNotNone(m)
                self.assertEqual(m["labels"], expected)
                self.assertTrue(m["match"].startswith("exact"))


if __name__ == "__main__":
    unittest.main()
