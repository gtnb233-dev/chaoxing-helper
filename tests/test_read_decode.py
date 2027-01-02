# -*- coding: utf-8 -*-
"""阅读任务卡片解析回归测试：read 卡片带 job=true / property.read=true 时也必须生成任务。"""
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.decode import _process_attachment_cards, _process_read_task, decode_course_card


READ_CARD = {
    "type": "read",
    "jobid": "read-249705972",
    "job": True,
    "jtoken": "bf78ec78feb5f0779afba9d0f75a639e",
    "mid": "854608879501788158382537",
    "isPassed": None,
    "otherInfo": "nodeId_1296290341-cpi_605196782",
    "property": {
        "read": True,
        "id": "249705972",
        "title": "习近平法治思想学习纲要",
        "jobid": "read-249705972",
        "_jobid": "read-249705972",
    },
}


class ReadTaskDecodeTests(unittest.TestCase):
    def test_read_card_with_job_and_property_read_true(self):
        jobs = _process_attachment_cards([dict(READ_CARD)])
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        self.assertEqual(job["type"], "read")
        self.assertEqual(job["jobid"], "read-249705972")
        self.assertEqual(job["jtoken"], "bf78ec78feb5f0779afba9d0f75a639e")
        self.assertEqual(job["title"], "习近平法治思想学习纲要")
        self.assertEqual(job["id"], "249705972")

    def test_read_card_without_job_still_parsed(self):
        card = dict(READ_CARD)
        card.pop("job")
        jobs = _process_attachment_cards([card])
        self.assertEqual([(j["type"], j["jobid"]) for j in jobs], [("read", "read-249705972")])

    def test_passed_read_card_is_skipped(self):
        card = dict(READ_CARD)
        card["isPassed"] = True
        self.assertEqual(_process_attachment_cards([card]), [])

    def test_jobid_falls_back_to_property(self):
        card = dict(READ_CARD)
        card.pop("jobid")
        card["property"] = dict(READ_CARD["property"])
        job = _process_read_task(card)
        self.assertIsNotNone(job)
        self.assertEqual(job["jobid"], "read-249705972")

    def test_decode_course_card_read_from_marg_html(self):
        m_arg = {
            "attachments": [dict(READ_CARD)],
            "defaults": {"knowledgeid": "1296290341", "ktoken": "k", "cpi": "605196782"},
        }
        html = '<script>mArg=' + json.dumps(m_arg, ensure_ascii=False) + ';</script>'
        jobs, info = decode_course_card(html)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["type"], "read")
        self.assertEqual(info["knowledgeid"], "1296290341")


if __name__ == "__main__":
    unittest.main()
