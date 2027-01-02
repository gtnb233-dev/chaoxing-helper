"""章节并发调度。调用方负责处理单次尝试并决定是否重试。"""
import enum
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from queue import Empty, SimpleQueue
from dataclasses import dataclass
from heapq import heapify, heappop, heappush
from time import monotonic
from typing import Any, Callable


_worker = threading.local()


class TaskCancelled(BaseException):
    """仅在工作线程内部传播，避免被业务层的 except Exception 当成可重试错误。"""


def wait_or_cancel(seconds=0):
    """普通调用保留原等待行为，章节线程可由本轮调度器唤醒。"""
    stop = getattr(_worker, "stop", None)
    if stop is None:
        if seconds:
            time.sleep(seconds)
    elif stop.is_set() or (seconds and stop.wait(seconds)):
        raise TaskCancelled()


def read_input(prompt):
    # 由调度调用方读取终端，使 Ctrl+C 能直接中断输入并唤醒工作线程。
    if not hasattr(_worker, "prompts"):
        return input(prompt)
    wait_or_cancel()
    reply = Future()
    _worker.prompts.put((prompt, reply))
    while not reply.done():
        wait_or_cancel(0.05)
    return reply.result()


class ChapterResult(enum.Enum):
    SUCCESS = 0,
    ERROR = 1,
    NOT_OPEN = 2,
    PENDING = 3


@dataclass(slots=True)
class ChapterTask:
    index: int
    point: dict[str, Any]
    course: dict[str, Any]
    result: ChapterResult = ChapterResult.PENDING
    tries: int = 0

    def __lt__(self, other):
        """比较两个任务的索引大小，用于优先级队列排序."""
        if not isinstance(other, ChapterTask):
            return NotImplemented
        return self.index < other.index


def validate_concurrency(jobs, interval):
    if type(jobs) is not int or jobs < 1:
        raise ValueError("jobs 必须为正整数")
    if type(interval) not in (int, float) or not 0 <= interval <= threading.TIMEOUT_MAX:
        raise ValueError("retry_interval 超出有效范围")


def run_tasks(tasks: list[ChapterTask], attempt: Callable[[ChapterTask], bool],
              jobs: int, retry_interval: float) -> None:
    if not tasks:
        return

    ready = list(tasks)
    heapify(ready)
    retries: list[ChapterTask] = []
    next_retry = 0.0
    lock = threading.Lock()
    stopped = threading.Event()
    prompts = SimpleQueue()

    def take():
        nonlocal next_retry
        while True:
            with lock:
                if stopped.is_set():
                    return None
                now = monotonic()
                # 保留首个重试立即入队、后续重试按全局间隔入队的语义。
                if retries and now >= next_retry:
                    heappush(ready, heappop(retries))
                    next_retry = now + retry_interval
                if ready:
                    return heappop(ready)
                if not retries:
                    return None
                delay = next_retry - now
            stopped.wait(delay)

    def worker():
        _worker.stop = stopped
        _worker.prompts = prompts
        try:
            while (task := take()) is not None:
                if attempt(task):
                    with lock:
                        heappush(retries, task)
        except TaskCancelled:
            return
        except BaseException:
            stopped.set()
            raise
        finally:
            del _worker.stop, _worker.prompts

    def join_worker(future):
        # 有限等待保证 Windows 主线程也能处理终端中断。
        while not future.done():
            try:
                future.result(timeout=0.1)
            except FutureTimeout:
                if future.done():
                    break
                try:
                    prompt, reply = prompts.get_nowait()
                except Empty:
                    continue
                if not stopped.is_set():
                    try:
                        reply.set_result(input(prompt))
                    except Exception as exc:
                        reply.set_exception(exc)
        future.result()

    # 每个工作线程复用一个循环，避免为全部章节预先创建 Future。
    count = min(jobs, len(tasks))
    with ThreadPoolExecutor(max_workers=count, thread_name_prefix="chapter") as pool:
        try:
            workers = [pool.submit(worker) for _ in range(count)]
            for future in workers:
                join_worker(future)
        finally:
            stopped.set()
