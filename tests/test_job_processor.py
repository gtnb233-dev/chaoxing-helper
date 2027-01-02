# -*- coding: utf-8 -*-
"""Issue #612 的回归测试：未开放章节不再无限重试."""
import os
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import main  # noqa: E402


class DummyChaoxing:
    """仅提供 process_chapter 所需的最小接口，不发任何网络请求."""

    def __init__(self, job_info):
        """初始化测试替身，保存固定的任务点数据."""
        self.job_info = job_info
        self.rate_limiter = _NoopRateLimiter()

    def get_job_list(self, course, point):
        return self.job_info["jobs"], self.job_info["job_info"]


class _NoopRateLimiter:
    def limit_rate(self, *args, **kwargs):
        return None


class JobProcessorTestCase(unittest.TestCase):
    def setUp(self):
        main.logger.remove()  # 关闭所有 handler，避免测试日志刷屏

    def _make_processor(self, job_info, notopen_action="retry", max_tries=3):
        course = {"title": "课程"}
        point = {"title": "章节", "has_finished": False}
        task = main.ChapterTask(index=0, point=point, course=course)
        config = {
            "speed": 1.0,
            "jobs": 1,
            "notopen_action": notopen_action,
            "retry_interval": 0.01,
        }
        processor = main.JobProcessor(DummyChaoxing(job_info), [task], config)
        processor.max_tries = max_tries
        return processor, task

    def _run_with_timeout(self, processor, timeout=5.0):
        """在独立线程中运行 run()，超时抛出异常，避免旧代码无限重试导致测试永久卡死."""
        exception = {}

        def target():
            try:
                processor.run()
            except BaseException as exc:  # noqa: BLE001 - 子线程异常需在主线程重新抛出
                exception["exc"] = exc

        thread = threading.Thread(target=target)
        thread.daemon = True
        thread.start()
        thread.join(timeout)
        if thread.is_alive():
            self.fail(
                f"JobProcessor.run() 超过 {timeout}s 未返回，疑似无限重试（Issue #612）"
            )
        if exception:
            raise exception["exc"]

    def _not_open_job_info(self):
        return {"jobs": [], "job_info": {"notOpen": True}}

    def _error_job_info(self):
        # 未知任务类型会走 ERROR 分支，不依赖网络。
        return {"jobs": [{"type": "unknown"}], "job_info": {}}

    def test_empty_run_creates_no_threads(self):
        processor, _ = self._make_processor(self._not_open_job_info())
        processor.tasks.clear()
        with patch("api.scheduler.ThreadPoolExecutor") as pool:
            processor.run()
            pool.assert_not_called()

    def assert_pool_closed(self):
        self.assertFalse([t.name for t in threading.enumerate() if t.name.startswith("chapter_")])

    def test_repeated_runs_join_workers_and_reset_state(self):
        processor, task = self._make_processor(self._error_job_info())
        for _ in range(20):
            self._run_with_timeout(processor)
            self.assert_pool_closed()
            self.assertEqual(processor.failed_tasks, [task])
            self.assertEqual(task.tries, 3)

    def test_parallel_workers_respect_limit_and_run_each_task_once(self):
        processor, task = self._make_processor(self._error_job_info())
        processor.worker_num = 3
        processor.tasks = [main.ChapterTask(i, {"id": i}, task.course) for i in range(30)]
        barrier = threading.Barrier(3, timeout=2)
        seen = []

        def attempt(cx, course, point, speed):
            seen.append((point["id"], threading.get_ident()))
            if point["id"] < 3:
                barrier.wait()
            return main.ChapterResult.SUCCESS

        with patch.object(main, "process_chapter", attempt):
            self._run_with_timeout(processor)
        self.assertEqual(sorted(i for i, _ in seen), list(range(30)))
        self.assertEqual(len({worker for _, worker in seen}), 3)
        self.assert_pool_closed()

    def test_worker_exception_wakes_delayed_retry(self):
        processor, task = self._make_processor(self._error_job_info())
        processor.worker_num = 2
        processor.retry_interval = 60
        processor.tasks.append(main.ChapterTask(1, {"title": "other"}, task.course))
        retrying = threading.Event()

        def attempt(cx, course, point, speed):
            if point is task.point:
                if task.tries:
                    retrying.set()
                return main.ChapterResult.ERROR
            self.assertTrue(retrying.wait(1))
            raise RuntimeError("stop waiting")

        with patch.object(main, "process_chapter", attempt):
            with self.assertRaisesRegex(RuntimeError, "stop waiting"):
                self._run_with_timeout(processor, timeout=3)
        self.assert_pool_closed()

    def test_worker_error_propagates_without_hanging(self):
        processor, _ = self._make_processor(self._error_job_info())
        with patch.object(main, "process_chapter", side_effect=RuntimeError("worker failed")):
            with self.assertRaisesRegex(RuntimeError, "worker failed"):
                self._run_with_timeout(processor)
        self.assert_pool_closed()

    def test_retry_delay_is_interruptible(self):
        processor, _ = self._make_processor(self._error_job_info(), max_tries=2)
        processor.retry_interval = 60
        self._run_with_timeout(processor, timeout=2)
        self.assert_pool_closed()

    def test_cancel_restores_formatter_and_joins_threads(self):
        processor, _ = self._make_processor(self._error_job_info())
        original = main.tqdm.format_sizeof
        with patch("concurrent.futures.Future.result", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                main.run_processor(processor)
        self.assert_pool_closed()
        self.assertIs(main.tqdm.format_sizeof, original)

    def test_invalid_settings_do_not_hang(self):
        for bad in ({"jobs": -1}, {"jobs": 0}, {"jobs": True}, {"jobs": 1.5},
                    {"retry_interval": -1}, {"retry_interval": float("nan")}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                main.JobProcessor(None, [], {"speed": 1, **bad})

    def test_failure_does_not_skip_remaining_jobs(self):
        jobs = [{"type": "first"}, {"type": "second"}]
        processor, task = self._make_processor({"jobs": jobs, "job_info": {}}, max_tries=1)
        with patch.object(main, "process_job", side_effect=[main.StudyResult.ERROR, main.StudyResult.SUCCESS]) as run:
            self._run_with_timeout(processor)
        self.assertEqual([c.args[2] for c in run.call_args_list], jobs)
        self.assertEqual(processor.failed_tasks, [task])

    def test_not_open_does_not_retry_forever(self):
        processor, _ = self._make_processor(self._not_open_job_info(), max_tries=3)
        self._run_with_timeout(processor)

    def test_not_open_tries_increment(self):
        processor, task = self._make_processor(self._not_open_job_info(), max_tries=3)
        self._run_with_timeout(processor)
        self.assertEqual(task.tries, 3)

    def test_not_open_stops_after_max_tries(self):
        processor, task = self._make_processor(self._not_open_job_info(), max_tries=3)
        self._run_with_timeout(processor)
        self.assertEqual(task.tries, 3)

    def test_not_open_releases_pool(self):
        for _ in range(3):
            processor, _ = self._make_processor(self._not_open_job_info(), max_tries=3)
            self._run_with_timeout(processor)
            self.assert_pool_closed()

    def test_not_open_continue_skips_without_retry(self):
        processor, task = self._make_processor(
            self._not_open_job_info(), notopen_action="continue", max_tries=3
        )
        self._run_with_timeout(processor)
        self.assertEqual(task.tries, 0)

    def test_error_retry_behavior_unchanged(self):
        processor, task = self._make_processor(self._error_job_info(), max_tries=3)
        self._run_with_timeout(processor)
        self.assertEqual(task.tries, 3)
        self.assertIn(task, processor.failed_tasks)

    def test_success_does_not_retry(self):
        # 已完成章节直接 SUCCESS，不应有任何重试。
        # 用"任务列表为空、非未开放"的替身，模拟所有任务 isPassed 的场景。
        course = {"title": "课程"}
        point = {"title": "章节", "has_finished": True}
        task = main.ChapterTask(index=0, point=point, course=course)
        config = {
            "speed": 1.0,
            "jobs": 1,
            "notopen_action": "retry",
            "retry_interval": 0.01,
        }
        finished_job_info = {"jobs": [], "job_info": {}}
        processor = main.JobProcessor(DummyChaoxing(finished_job_info), [task], config)
        processor.max_tries = 3
        self._run_with_timeout(processor)
        self.assertEqual(task.tries, 0)

    def test_has_finished_but_jobs_exist_still_processed(self):
        """has_finished=True 但仍有未完成任务时，必须继续处理而非跳过（防止假完成）."""
        course = {"title": "课程"}
        point = {"title": "章节", "has_finished": True}
        task = main.ChapterTask(index=0, point=point, course=course)
        config = {
            "speed": 1.0,
            "jobs": 1,
            "notopen_action": "retry",
            "retry_interval": 0.01,
        }
        # 任务列表非空（有 unknown 任务会走 ERROR 分支）
        processor = main.JobProcessor(DummyChaoxing(self._error_job_info()), [task], config)
        processor.max_tries = 1
        self._run_with_timeout(processor)
        # 如果该章节被错误跳过，task.tries 会是 0；现在应被处理走 ERROR 重试
        self.assertGreaterEqual(task.tries, 1)


if __name__ == "__main__":
    unittest.main()