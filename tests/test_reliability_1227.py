# -*- coding: utf-8 -*-
"""考试可靠性回归测试：列表 iframe、滑块目标、自动补漏。"""
import os
import sys
import unittest
from unittest.mock import Mock, patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.exam import ExamAutomator, is_pending_exam, pick_captcha_target
from api.progress import Status, Progress
import main as app_main


LIST_HTML = """<div class="bottomList">
  <li><p class="overHidden2">待做考试</p><p class="status">待做</p>
      <div onclick="return goTest('1','2','3','2027-01-10','4','false','e','0');">进入</div></li>
  <li><p class="overHidden2">已完成考试</p><p class="status">已完成</p>
      <div onclick="viewExamAnswer('2','9')">查看</div></li>
</div>"""


class _FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    def count(self):
        return 1 if self.selector == 'a[data-url*="/exam/exam-list"]:visible' else 0

    @property
    def first(self):
        return self

    def click(self, timeout=None):
        self.page.clicked += 1
        if self.page.frame_on_click and self.page.goto_count >= self.page.frame_on_click:
            self.page.frames = [self.page.frame]


class _FakeBody:
    def inner_text(self, timeout=None):
        return "考试列表"


class _FakeFrame:
    def __init__(self, html):
        self.url = "https://mooc1.chaoxing.com/exam-ans/mooc2/exam/exam-list?x=1"
        self.html = html
        self.waited = []

    def wait_for_selector(self, selector, timeout=None):
        self.waited.append(selector)

    def content(self):
        return self.html

    def locator(self, selector):
        return _FakeBody()


class _FakePage:
    def __init__(self, frame_on_click=1, frame_html=LIST_HTML):
        self.frame = _FakeFrame(frame_html)
        self.frame_on_click = frame_on_click
        self.clicked = 0
        self.frames = []
        self.goto_urls = []
        self.goto_count = 0

    def goto(self, url, wait_until=None, timeout=None):
        self.goto_urls.append(url)
        self.goto_count += 1
        self.frames = []
        self.clicked = 0

    def wait_for_timeout(self, ms):
        pass

    def locator(self, selector):
        return _FakeLocator(self, selector)

    def get_by_text(self, text, exact=False):
        return _FakeLocator(self, "get_by_text")

    def get_attribute(self, selector, name):
        return ""


class DiscoverReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.automator = ExamAutomator(Mock(), {})
        self.course = {"courseId": "1", "clazzId": "2", "cpi": "3", "title": "课程"}

    def test_discover_reads_loaded_exam_frame(self):
        page = _FakePage(frame_on_click=1)
        items = self.automator.discover(page, self.course)
        self.assertEqual(len(items), 2)
        self.assertTrue(is_pending_exam(items[0]))
        self.assertTrue(items[1].get("view_answer"))
        self.assertIn(".bottomList", page.frame.waited)
        self.assertEqual(page.clicked, 1)
        # 拿到 iframe 内容后不应再多跳一次 iframe URL
        self.assertEqual(len(page.goto_urls), 1)

    def test_discover_retries_until_exam_frame_appears(self):
        page = _FakePage(frame_on_click=2)
        items = self.automator.discover(page, self.course)
        self.assertEqual(len(items), 2)
        self.assertEqual(len(page.goto_urls), 2)

    def test_discover_raises_instead_of_silent_empty(self):
        page = _FakePage(frame_on_click=99)
        with self.assertRaises(RuntimeError):
            self.automator.discover(page, self.course)
        self.assertEqual(len(page.goto_urls), 3)


class RemediationTests(unittest.TestCase):
    def test_rework_courses_selection(self):
        c1 = {"title": "c1", "clazzId": "1"}
        c2 = {"title": "c2", "clazzId": "2"}
        c3 = {"title": "c3", "clazzId": "3"}
        rows = [
            (c1, Progress(Status.IN_PROGRESS, 1, 2)),
            (c2, Progress(Status.NO_TASKS, 0, 0)),
            (c3, Progress(Status.UNKNOWN)),
        ]
        self.assertEqual(app_main._rework_courses([c1, c2, c3], rows, True), [])
        rows[-1] = (c3, Progress(Status.COMPLETED, 2, 2))
        self.assertEqual(app_main._rework_courses([c1, c2, c3], rows, False), [])
        self.assertEqual(app_main._rework_courses([c1, c2, c3], rows, True), [c1])
        self.assertEqual(app_main._rework_courses([c2, c3], rows, True), [])

    def test_main_reruns_incomplete_course_and_rechecks(self):
        course = {"courseId": "1", "clazzId": "2", "cpi": "3", "title": "示例"}
        cx = Mock()
        cx.login.return_value = {"status": True}
        cx.get_course_list.return_value = [course]
        cx.get_course_point.return_value = {"points": []}
        cx.get_platform_job_progress.side_effect = [
            {"2": {"jobFinishCount": 0, "jobCount": 1}},
            {"2": {"jobFinishCount": 1, "jobCount": 1}},
        ]
        cfg = ({"course_list": ["all"], "remedy_rounds": "1"}, {}, {},
               {"enabled": False, "exam_only": False}, None)
        with patch.object(app_main, "init_config", return_value=cfg), \
                patch.object(app_main, "init_chaoxing", return_value=cx), \
                patch.object(app_main, "process_courses", return_value=True) as proc:
            self.assertEqual(app_main.main(), 0)
        self.assertEqual(proc.call_count, 2)
        self.assertEqual(proc.call_args_list[1].args[1], [course])
        self.assertEqual(cx.get_platform_job_progress.call_count, 2)

    def test_main_stops_rework_when_progress_does_not_change(self):
        course = {"courseId": "1", "clazzId": "2", "cpi": "3", "title": "示例"}
        cx = Mock()
        cx.login.return_value = {"status": True}
        cx.get_course_list.return_value = [course]
        cx.get_course_point.return_value = {"points": []}
        cx.get_platform_job_progress.return_value = {"2": {"jobFinishCount": 0, "jobCount": 1}}
        cfg = ({"course_list": ["all"], "remedy_rounds": "2"}, {}, {},
               {"enabled": False, "exam_only": False}, None)
        with patch.object(app_main, "init_config", return_value=cfg), \
                patch.object(app_main, "init_chaoxing", return_value=cx), \
                patch.object(app_main, "process_courses", return_value=True) as proc:
            self.assertEqual(app_main.main(), 1)
        # 首轮 + 一次无进展补漏后停止，不会空跑满 2 轮
        self.assertEqual(proc.call_count, 2)


if __name__ == "__main__":
    unittest.main()
