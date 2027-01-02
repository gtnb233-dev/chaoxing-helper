"""统一解析课程卡片计数。仅在全部课程可验证且任务数为正时报告完成。"""
from dataclasses import dataclass
from enum import Enum


class Status(Enum):
    COMPLETED = "已完成"
    IN_PROGRESS = "学习中"
    NOT_STARTED = "未开始"
    NO_TASKS = "暂无任务"
    UNKNOWN = "数据异常或未获取"


@dataclass(frozen=True)
class Progress:
    status: Status
    done: int = 0
    total: int = 0

    def describe(self):
        if self.status is Status.UNKNOWN:
            return self.status.value
        counts = f"{self.done}/{self.total}"
        if self.total:
            tenths = 1000 * self.done // self.total
            counts += f" ({tenths / 10:.1f}%)"
        return f"{counts} {self.status.value}"


def _count(value):
    if type(value) is int and 0 <= value < 10**18:
        return value
    if isinstance(value, str):
        value = value.strip()
        if value.isascii() and value.isdigit() and len(value) <= 18:
            return int(value)
    return -1


def parse_progress(record):
    if not isinstance(record, dict):
        return Progress(Status.UNKNOWN)
    done = _count(record.get("jobFinishCount"))
    total = _count(record.get("jobCount"))
    if not 0 <= done <= total:
        return Progress(Status.UNKNOWN)
    if total == 0:
        return Progress(Status.NO_TASKS)
    if done == total:
        return Progress(Status.COMPLETED, done, total)
    return Progress(Status.IN_PROGRESS if done else Status.NOT_STARTED, done, total)


def course_progress(courses, records):
    records = records if isinstance(records, dict) else {}
    return [(course, parse_progress(records.get(str(course["clazzId"])))) for course in courses]


def exit_code(rows):
    if not rows or any(p.status is Status.UNKNOWN for _, p in rows):
        return 2
    return 0 if all(p.status is Status.COMPLETED for _, p in rows) else 1
