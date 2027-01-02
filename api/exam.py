# -*- coding: utf-8 -*-
"""在线考试自动作答（Playwright + 内置考试题库）。

流程：
1. 打开课程中间页 -> 考试 -> 考试列表 iframe，解析待做考试；
2. 进入 examnotes -> 同意 -> 进入考试 -> 自动拖动滑块验证码；
3. 打开整卷预览，按题库（规范化题干 -> 正确选项原文）匹配当前选项；
4. 逐题点选 -> 重载复核 -> 交卷 -> 读取成绩。

考试题库：data/exam_answers.json（由 data/quiz_answers.json 同一套题库思路扩展）。
"""
from __future__ import annotations

import csv
import difflib
import json
import os
import random
import re
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from loguru import logger

from api.bank_store import BankStore, extract_exam_detail_url, normalize_question_key, resolve_bank_dir
from api.config import GlobalConst as gc
from api.scheduler import wait_or_cancel

try:
    import cv2
    import numpy as np
except Exception:  # pragma: no cover - 运行时给出可读提示
    cv2 = None
    np = None


UA = gc.HEADERS["User-Agent"]
EXAM_NOTES_URL = (
    "https://mooc1.chaoxing.com/exam-ans/exam/test/examcode/examnotes"
    "?courseId={course_id}&classId={clazz_id}&examId={exam_id}&cpi={cpi}"
)
EXAM_LOOK_URL = (
    "https://mooc1.chaoxing.com/exam-ans/exam/test/look"
    "?courseId={course_id}&classId={clazz_id}&examId={exam_id}&examAnswerId={answer_id}&cpi={cpi}"
)
COURSE_MIDDLE_URL = (
    "https://mooc1.chaoxing.com/visit/stucoursemiddle"
    "?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}&ismooc2=1&v=2"
)
_PUNCT_RE = re.compile(r"[\s\u3000，。、！？；：,.!?;:()（）\[\]【】\"“”‘’'\-_/\\|<>《》]+")
_OPTION_MIN_RATIO = 0.72
_RADICAL_MAP = str.maketrans({
    "⻛": "风",
    "⻔": "门",
    "⻋": "车",
    "⻢": "马",
    "⻘": "青",
    "⻆": "角",
    "⻣": "骨",
    "⻉": "贝",
    "⻝": "食",
    "⻓": "长",
    "⻅": "见",
    "⻚": "页",
    "⻜": "飞",
    "⻥": "鱼",
    "⻦": "鸟",
})


def normalize_stem(text: Any) -> str:
    """题干规范化：统一复用 api.bank_store.normalize_question_key。"""
    return normalize_question_key(text)


def normalize_option(text: Any) -> str:
    """选项文本规范化：只去标点和空白，不去前导数字（如 50/60/70/80）。"""
    return _PUNCT_RE.sub("", str(text or "").translate(_RADICAL_MAP)).lower()


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def _as_int(value: Any, default: int) -> int:
    if value is None or str(value).strip() == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float) -> float:
    if value is None or str(value).strip() == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_retake_info(text: Any) -> Dict[str, Any]:
    """从交卷结果页解析重考机会与成绩策略（允许重考N次、已重考M次、取最高成绩）。"""
    t = re.sub(r"\s+", "", str(text or ""))
    m_allowed = re.search(r"允许重考(\d+)次", t)
    m_used = re.search(r"已重考(\d+)次", t)
    allowed = int(m_allowed.group(1)) if m_allowed else 0
    used = int(m_used.group(1)) if m_used else 0
    return {
        "retake_allowed": allowed,
        "retake_used": used,
        "retake_left": max(0, allowed - used),
        "best_score_policy": "取最高成绩" in t,
    }


def _judge_value(text: Any) -> Optional[str]:
    s = str(text or "").strip()
    if not s:
        return None
    low = s.lower()
    if any(k in s for k in ("不正确", "不对", "错误", "错", "×", "x")) or low in {"false", "f", "no", "n"}:
        return "错"
    if any(k in s for k in ("正确", "对", "√", "是")) or low in {"true", "t", "yes", "y"}:
        return "对"
    return None


def pick_captcha_target(xt0: int, ncc: float, boundary_xt: Optional[int],
                        max_shift: int = 5) -> int:
    """在 NCC 峰值附近精修滑块 x；Canny 边界结果偏离过大时回退 NCC 峰值。"""
    try:
        base = int(xt0)
    except Exception:
        return 0
    if boundary_xt is None:
        return base
    try:
        refined = int(boundary_xt)
    except Exception:
        return base
    if abs(refined - base) > max_shift:
        return base
    return refined


def parse_go_test_args(onclick: Any) -> List[str]:
    """解析 goTest('courseId',examId,answerId,endTime,paperId,isRetest,enc,status)。"""
    m = re.search(r"goTest\s*\((.*?)\)", str(onclick or ""), re.S)
    if not m:
        return []
    raw = m.group(1)
    try:
        vals = next(csv.reader([raw], quotechar="'", skipinitialspace=True))
    except Exception:
        vals = [x.strip().strip("'") for x in raw.split(",")]
    return [str(x).strip() for x in vals]


def parse_view_exam_args(onclick: Any) -> List[str]:
    """解析 viewExamAnswer('examId','answerId')。"""
    m = re.search(r"viewExamAnswer\s*\((.*?)\)", str(onclick or ""), re.S)
    if not m:
        return []
    raw = m.group(1)
    try:
        vals = next(csv.reader([raw], quotechar="'", skipinitialspace=True))
    except Exception:
        vals = [x.strip().strip("'") for x in raw.split(",")]
    return [str(x).strip() for x in vals]


def parse_exam_list_html(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    items: List[Dict[str, Any]] = []
    seen = set()
    selector = '.bottomList [onclick*="goTest("], .bottomList [onclick*="viewExamAnswer("]'
    for node in soup.select(selector):
        onclick = node.get("onclick", "")
        parent_li = node.find_parent("li")
        key = id(parent_li) if parent_li is not None else onclick
        if key in seen:
            continue
        seen.add(key)
        roots = [parent_li, node]
        title_el = next((r.select_one("p.overHidden2, .overHidden2") for r in roots if r is not None and r.select_one("p.overHidden2, .overHidden2")), None)
        status_el = next((r.select_one("p.status, .status") for r in roots if r is not None and r.select_one("p.status, .status")), None)
        title = title_el.get_text(" ", strip=True) if title_el else ""
        status = status_el.get_text(" ", strip=True) if status_el else ""
        if not title and parent_li is not None:
            title = parent_li.get_text(" ", strip=True)[:80]
        is_go = "goTest(" in onclick
        item: Dict[str, Any] = {
            "title": title,
            "status": status,
            "onclick": onclick,
            "args": parse_go_test_args(onclick) if is_go else parse_view_exam_args(onclick),
        }
        args = item["args"]
        if is_go:
            item["kind"] = "goTest"
        else:
            item["kind"] = "viewExamAnswer"
            item["view_answer"] = True
            if len(args) >= 2:
                item["exam_id"] = str(args[0]).strip()
                item["answer_id"] = str(args[1]).strip()
        if is_go and len(args) >= 7:
            item["course_id"] = str(args[0]).strip()
            item["exam_id"] = str(args[1]).strip()
            item["answer_id"] = str(args[2]).strip()
            item["paper_id"] = str(args[4]).strip()
            item["is_retest"] = str(args[5]).strip().lower() == "true"
            item["enc"] = str(args[6]).strip()
            if len(args) >= 8:
                item["status_code"] = str(args[7]).strip()
        items.append(item)
    return items


def is_pending_exam(item: Dict[str, Any]) -> bool:
    status = str(item.get("status", "") or "")
    if any(k in status for k in ("已完成", "已批阅", "已批改", "已结束", "已交卷", "未通过", "不及格", "缺考", "已过期")):
        return False
    if any(k in status for k in ("待做", "待考", "待重考", "未完成", "未开始", "进行中", "考试中", "待答题", "未作答", "待提交")):
        return True
    if status == "":
        if item.get("view_answer"):
            return False
        return str(item.get("is_retest", "")).lower() != "true"
    return False


def parse_preview_html(html: str) -> List[Dict[str, Any]]:
    """解析整卷预览页（支持 /exam-ans/mooc2/exam/preview 与旧版）。"""
    soup = BeautifulSoup(html, "html.parser")
    out: List[Dict[str, Any]] = []
    for div in soup.select("div.questionLi"):
        qid = str(div.get("data", "") or "")
        h3 = div.find("h3")
        if not h3:
            continue
        qno_el = h3.select_one(".qnoText")
        mo = re.search(r"(\d+)", qno_el.get_text(" ", strip=True)) if qno_el else None
        num = int(mo.group(1)) if mo else len(out) + 1
        typ = ""
        if qid:
            ti = div.find("input", attrs={"name": re.compile(r"^typeName" + re.escape(qid) + r"$")})
            if ti:
                typ = str(ti.get("value", "") or "")
        if not typ:
            cs = h3.select_one(".colorShallow")
            if cs:
                mt = re.search(r"[（(]\s*([^,，)）]+)", cs.get_text(" ", strip=True))
                typ = mt.group(1).strip() if mt else cs.get_text(" ", strip=True)
        stem = ""
        for ch in h3.find_all("div", recursive=False):
            cls = ch.get("class") or []
            if "qnoRow" in cls:
                continue
            t = ch.get_text(" ", strip=True)
            if t:
                stem = t
                break
        if not stem:
            tmp = BeautifulSoup(str(h3), "html.parser")
            for rm in tmp.select(".qnoRow, .asFlagBtn"):
                rm.decompose()
            stem = tmp.get_text(" ", strip=True)
        opts: List[Dict[str, Any]] = []
        for bg in div.select("div.answerBg"):
            sp = bg.select_one('span[class*="num_option"]')
            data = str(sp.get("data", "") or "") if sp else ""
            lab = sp.get_text(strip=True) if sp else ""
            ap = bg.select_one(".answer_p")
            txt = ap.get_text(" ", strip=True) if ap else ""
            sel = False
            if sp and "check_answer" in (sp.get("class") or []):
                sel = True
            if bg.get("aria-checked") == "true":
                sel = True
            opts.append({"label": lab, "text": txt, "data": data, "selected": sel})
        out.append({
            "num": num,
            "qid": qid,
            "type": typ,
            "stem": stem,
            "options": opts,
            "selected_labels": [o["label"] for o in opts if o["selected"]],
        })
    out.sort(key=lambda x: x["num"])
    return out


class ExamBank:
    """考试题库：规范化题干 -> 正确选项原文。"""

    def __init__(self, path: str):
        self.path = path
        self.by_title: Dict[str, Dict[str, Any]] = {}
        self._keys: List[str] = []
        self.reload()

    def reload(self) -> None:
        if not getattr(self, "path", ""):
            return
        with open(self.path, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("by_title") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            raise ValueError("考试题库格式错误：顶层缺少 by_title 对象")
        self.by_title = {normalize_stem(k): v for k, v in raw.items() if normalize_stem(k) and isinstance(v, dict)}
        self._keys = list(self.by_title.keys())

    def _map_answer(self, q: Dict[str, Any], rec: Dict[str, Any]) -> Optional[List[str]]:
        opts = q.get("options") or []
        texts = rec.get("answer_texts") or []
        qtype = str(q.get("type", "") or "")
        if not opts or not texts:
            return None
        if "判断" in qtype:
            target = _judge_value(texts[0])
            if target is None:
                return None
            labs = [o["label"] for o in opts if _judge_value(o.get("text")) == target]
            return labs if len(labs) == 1 else None
        ans: List[str] = []
        for t in texts:
            nt = normalize_option(t)
            if not nt:
                return None
            scored = sorted(
                ((difflib.SequenceMatcher(None, nt, normalize_option(o.get("text"))).ratio(), str(o.get("label")))
                 for o in opts),
                reverse=True,
            )
            if not scored or scored[0][0] < _OPTION_MIN_RATIO:
                return None
            # 若两个选项几乎并列，无法确定，放弃匹配（宁可跳过也不盲选）
            if len(scored) > 1 and scored[0][0] < 0.999 and scored[0][0] - scored[1][0] < 0.02:
                return None
            lab = scored[0][1]
            if lab not in ans:
                ans.append(lab)
        if "多选" not in qtype and len(ans) != 1:
            return None
        return sorted(ans)

    def match_question(self, q: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        key = normalize_stem(q.get("stem", ""))
        if not key:
            return None
        rec = self.by_title.get(key)
        how = "exact"
        if rec is None:
            scored = sorted(
                ((difflib.SequenceMatcher(None, key, k).ratio(), k) for k in self._keys),
                reverse=True,
            )[:2]
            if not scored or scored[0][0] < 0.94:
                return None
            if len(scored) > 1 and scored[0][0] - scored[1][0] < 0.015:
                return None
            rec = self.by_title[scored[0][1]]
            how = f"fuzzy:{scored[0][0]:.3f}"
        if rec.get("type") and q.get("type") and rec.get("type") != q.get("type"):
            return None
        labels = self._map_answer(q, rec)
        if not labels:
            return None
        return {"labels": labels, "match": how, "type": rec.get("type")}


def cookies_from_session(session: Any) -> List[Dict[str, str]]:
    """把 requests.Session 的 Cookie 转为 Playwright 格式（统一挂到 .chaoxing.com）。"""
    out: List[Dict[str, str]] = []
    seen = set()
    try:
        jar = session.cookies
    except Exception:
        return out
    for c in jar:
        if not c.value:
            continue
        dom = str(getattr(c, "domain", "") or "")
        # Cookie 文件中读入的 Cookie 往往没有 Domain（requests 显示为 for /），
        # 这类随会话 Cookie 也要带上并统一挂到 .chaoxing.com；只有显式属于其它域名的才跳过。
        if dom and "chaoxing.com" not in dom:
            continue
        name = str(c.name)
        if name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "value": str(c.value), "domain": ".chaoxing.com", "path": "/"})
    return out


class ExamAutomator:
    def __init__(self, bank: ExamBank, config: Optional[Dict[str, Any]] = None, tiku: Any = None):
        self.bank = bank
        self.config = dict(config or {})
        self.tiku = tiku
        self.min_cover = _as_float(self.config.get("min_cover_rate"), 0.5)
        self.pause_on_low_cover = _as_bool(self.config.get("pause_on_low_cover", "false"), False)
        self.auto_harvest_bank = _as_bool(self.config.get("auto_harvest_bank", "false"), False)
        self.bank_dir = str(self.config.get("bank_dir", "") or "").strip()
        self.fill_missing = _as_bool(self.config.get("fill_missing", "true"), True)
        self.auto_submit = _as_bool(self.config.get("auto_submit", "true"), True)
        self.allow_retake = _as_bool(self.config.get("allow_retake", "false"), False)
        self.auto_retake = _as_bool(self.config.get("auto_retake", "true"), True)
        self.retake_max_times = max(0, _as_int(self.config.get("retake_max_times"), 1))
        self.retake_pass_score = _as_float(self.config.get("retake_pass_score"), 60.0)
        self.ncc_threshold = _as_float(self.config.get("captcha_ncc_threshold"), 0.75)
        self.captcha_attempts = max(1, _as_int(self.config.get("captcha_max_attempts"), 9))
        self.captcha_api_url = str(
            self.config.get("captcha_api_url", "") or os.environ.get("CHAOXING_CAPTCHA_API", "") or ""
        ).strip()
        self.exam_min_seconds = max(0.0, _as_float(self.config.get("exam_min_seconds"), 0.0))
        self.face_auto_capture = _as_bool(self.config.get("face_auto_capture", "true"), True)
        self._prev_guesses: Dict[str, List[Tuple[str, ...]]] = {}
        self._slide_ocr: Any = None
        self._anticap_handler: Any = None
        self._captcha_api_client: Any = None
        self._playwright: Any = None
        self._is_headful: bool = not _as_bool(self.config.get("headless", "true"), True)

    # ---------- 题库 / Tiku 回退与缺题补全 ----------
    @staticmethod
    def _tiku_qtype(q: Dict[str, Any]) -> str:
        t = str(q.get("type", "") or "")
        if "多选" in t:
            return "multiple"
        if "判断" in t:
            return "judgement"
        if "单选" in t:
            return "single"
        return t or "single"

    @staticmethod
    def _tiku_options_text(q: Dict[str, Any]) -> str:
        lines: List[str] = []
        for i, o in enumerate(q.get("options") or []):
            lab = str(o.get("label") or chr(65 + i))
            txt = str(o.get("text") or "")
            lines.append(f"{lab} {txt}")
        return "\n".join(lines)

    def _labels_from_tiku_answer(self, q: Dict[str, Any], ans: Any) -> Optional[List[str]]:
        if ans is None:
            return None
        s = str(ans).strip()
        if not s:
            return None
        qtype = self._tiku_qtype(q)
        opts = q.get("options") or []
        labels = {str(o.get("label")).upper() for o in opts if o.get("label")}
        if qtype == "judgement":
            jv = _judge_value(s)
            if jv:
                hit = [str(o.get("label")) for o in opts if _judge_value(o.get("text")) == jv]
                if len(hit) == 1:
                    return hit
            if re.fullmatch(r"[A-Za-z]", s) and s.upper() in labels:
                return [s.upper()]
            return None
        # 选择题：识别 A / A,B / ABC 形式的字母答案
        if re.fullmatch(r"[A-Za-z\s,，、;；]+", s):
            labs = sorted({ch.upper() for ch in re.findall(r"[A-Za-z]", s)})
            if labs and all(l in labels for l in labs):
                if qtype == "multiple" or len(labs) == 1:
                    return labs
                return None
        # 选项原文（多选由 | 或换行分隔）优先按原文映射到当前选项显示字母，避免乱序考卷误选前缀字母
        body = s
        lead = None
        m = re.match(r"^\s*([A-Ha-h])\s*[.、．:：)）]\s*(.+)$", body, re.S)
        if m:
            lead = m.group(1).upper()
            body = m.group(2).strip()
        texts = []
        for t in re.split(r"[|\n\r]+", body):
            t = re.sub(r"^[A-Ha-h]\s*[.、．:：)）]\s*", "", t.strip()).strip()
            if t:
                texts.append(t)
        if texts:
            rec = {"type": q.get("type", ""), "answer_texts": texts}
            try:
                mapped = self.bank._map_answer(q, rec)
                if mapped:
                    return mapped
            except Exception:
                pass
        if lead and qtype != "multiple" and lead in labels:
            return [lead]
        return None

    def _tiku_fallback(self, questions: List[Dict[str, Any]]) -> Dict[str, List[str]]:
        """对题库未命中的题目调用当前 Tiku（Local/AI/在线题库）批量查询。"""
        out: Dict[str, List[str]] = {}
        if self.tiku is None or not questions:
            return out
        q_infos = []
        for q in questions:
            q_infos.append({
                "id": q.get("qid", ""),
                "title": q.get("stem", ""),
                "type": self._tiku_qtype(q),
                "options": self._tiku_options_text(q),
                "exam_mode": True,
            })
        try:
            answers = self.tiku.query_all(q_infos, query_delay=float(self.config.get("tiku_query_delay", 0) or 0))
        except Exception as e:
            logger.warning(f"[考试] Tiku 回退查询失败: {e}")
            return out
        if not isinstance(answers, list) or len(answers) != len(questions):
            logger.warning("[考试] Tiku 回退返回数量不匹配，忽略本次回退")
            return out
        for q, ans in zip(questions, answers):
            try:
                labs = self._labels_from_tiku_answer(q, ans)
            except Exception as e:
                logger.debug(f"[考试] Tiku 答案映射失败 第{q.get('num')}题: {e}")
                labs = None
            if labs:
                out[str(q.get("qid"))] = labs
        return out

    @staticmethod
    def _option_signature(q: Dict[str, Any], picked_labels: List[str]) -> Tuple[str, ...]:
        """将选中标签转换为规范化选项原文签名（无文本时退回标签），用于跨重考洗牌去重。"""
        by_lab = {str(o.get("label")): normalize_option(o.get("text")) for o in (q.get("options") or [])}
        sig = [by_lab.get(lab) or lab for lab in sorted(picked_labels)]
        return tuple(sorted(sig))

    @staticmethod
    def _guess_labels(q: Dict[str, Any], avoid: Optional[List[Tuple[str, ...]]] = None) -> List[str]:
        opts = q.get("options") or []
        labs = [str(o.get("label")) for o in opts if o.get("label")]
        if not labs:
            return []
        avoid_set = set(avoid or [])
        t = str(q.get("type", "") or "")
        if "多选" in t:
            if len(labs) == 1:
                return labs
            if avoid_set:
                for _ in range(12):
                    cand = sorted(random.sample(labs, 2))
                    if ExamAutomator._option_signature(q, cand) not in avoid_set:
                        return cand
            return sorted(random.sample(labs, 2))
        if avoid_set:
            fresh = [
                lab for lab in labs
                if ExamAutomator._option_signature(q, [lab]) not in avoid_set
            ]
            if fresh:
                return [random.choice(fresh)]
        return [random.choice(labs)]

    # ---------- 浏览器 / 验证码 ----------
    def launch(self, playwright: Any, *, headless: Optional[bool] = None) -> Any:
        use_headless = _as_bool(self.config.get("headless", "true"), True) if headless is None else bool(headless)
        channel = str(self.config.get("browser_channel", "chrome") or "").strip()
        from api.browser_stealth import launch_browser_with_fallback
        return launch_browser_with_fallback(
            playwright,
            preferred_channel=channel,
            headless=use_headless,
        )

    @staticmethod
    def _body_text(page: Any) -> str:
        try:
            return page.locator("body").inner_text()
        except Exception:
            return ""

    def _dismiss_continue(self, page: Any) -> bool:
        try:
            loc = page.locator(
                'a:has-text("继续考试"):visible, span:has-text("继续考试"):visible, '
                'button:has-text("继续考试"):visible'
            )
            if loc.count():
                loc.first.click(timeout=3000)
                page.wait_for_timeout(1200)
                return True
        except Exception:
            pass
        return False

    def _begin_exam(self, page: Any, url: str) -> None:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(1200)
        try:
            if page.locator(".agree_check").count():
                page.locator(".agree_check").first.click(timeout=4000)
        except Exception as e:
            logger.debug(f"[考试] 勾选同意失败: {e}")
        try:
            page.locator("#startBtn").click(timeout=5000)
        except Exception as e:
            logger.debug(f"[考试] 点击进入考试失败: {e}")
        page.wait_for_timeout(800)
        try:
            if page.locator(".confirm:visible").count():
                page.locator(".confirm:visible").first.click(timeout=4000)
        except Exception:
            pass
        page.wait_for_timeout(2500)

    def _solve_captcha_ddddocr(self, big: Any, sm: Any, x0: int, x1: int, y0: int, y1: int, w: int) -> Optional[int]:
        """第二轨滑块引擎（ddddocr.slide_match）：裁剪透明边距后匹配缺口，并减去 x0 对齐 .cx_imgBtn left。"""
        if self._slide_ocr is False:
            return None
        if self._slide_ocr is None:
            try:
                try:
                    from PIL import Image as _PILImage
                    if not hasattr(_PILImage, "ANTIALIAS") and hasattr(_PILImage, "Resampling"):
                        _PILImage.ANTIALIAS = _PILImage.Resampling.LANCZOS  # type: ignore[attr-defined]
                except Exception:
                    pass
                import ddddocr
                self._slide_ocr = ddddocr.DdddOcr(det=False, ocr=False, show_ad=False)
            except Exception as e:
                logger.debug(f"[考试] ddddocr 滑块兜底不可用，继续使用 OpenCV: {type(e).__name__}")
                self._slide_ocr = False
                return None
        try:
            crop = sm[y0:y1, x0:x1]
            if getattr(crop, "ndim", 0) == 3 and crop.shape[2] == 4:
                crop = cv2.cvtColor(crop, cv2.COLOR_BGRA2BGR)
            ok1, buf_sm = cv2.imencode(".png", crop)
            ok2, buf_big = cv2.imencode(".png", big)
            if not (ok1 and ok2):
                return None
            res = self._slide_ocr.slide_match(buf_sm.tobytes(), buf_big.tobytes(), simple_target=True)
            coords = res.get("target") if isinstance(res, dict) else None
            if not coords or len(coords) < 1:
                return None
            xt = int(coords[0]) - int(x0)
            max_xt = max(0, int(w) - int(x1))
            if 0 <= xt <= max_xt:
                return xt
        except Exception as e:
            logger.debug(f"[考试] ddddocr 滑块识别异常: {type(e).__name__}: {e}")
        return None

    def _solve_captcha_anticap(self, big: Any, sm: Any, x0: int, x1: int, y0: int, y1: int, w: int) -> Optional[int]:
        """第三轨滑块引擎：优先本机 AntiCAP SDK，其次可选 AntiCAP-WebApi / captcha_lab 网关（captcha_api_url）。"""
        try:
            crop = sm[y0:y1, x0:x1]
            if getattr(crop, "ndim", 0) == 3 and crop.shape[2] == 4:
                crop = cv2.cvtColor(crop, cv2.COLOR_BGRA2BGR)
            ok1, buf_sm = cv2.imencode(".png", crop)
            ok2, buf_big = cv2.imencode(".png", big)
            if not (ok1 and ok2):
                return None
            sm_bytes = buf_sm.tobytes()
            big_bytes = buf_big.tobytes()
        except Exception:
            return None

        max_xt = max(0, int(w) - int(x1))
        # 3a. 本地 AntiCAP SDK（若环境已安装）
        if self._anticap_handler is None:
            try:
                import AntiCAP  # type: ignore
                self._anticap_handler = AntiCAP.Handler(show_banner=False)
            except Exception:
                self._anticap_handler = False
        if self._anticap_handler not in (None, False):
            try:
                import base64
                res = self._anticap_handler.Slider_Match(
                    target_base64=base64.b64encode(sm_bytes).decode("ascii"),
                    background_base64=base64.b64encode(big_bytes).decode("ascii"),
                )
                raw_x = res["target"][0] if isinstance(res, dict) and "target" in res else res
                xt = int(raw_x) - int(x0)
                if 0 <= xt <= max_xt:
                    return xt
            except Exception as e:
                logger.debug(f"[考试] AntiCAP SDK 滑块识别异常: {type(e).__name__}: {e}")

        # 3b. 可选本机/远程 AntiCAP-WebApi 或 AutoOrderApp captcha_lab 网关（如 http://127.0.0.1:6688）
        if self.captcha_api_url:
            if self._captcha_api_client is None:
                from api.captcha import CaptchaApiClient
                self._captcha_api_client = CaptchaApiClient(self.captcha_api_url)
            raw_x = self._captcha_api_client.solve_slider(sm_bytes, big_bytes)
            if raw_x is not None:
                xt = int(raw_x) - int(x0)
                if 0 <= xt <= max_xt:
                    return xt
        return None

    def _solve_captcha(
        self,
        page: Any,
        prefer_fallback: bool = False,
        *,
        attempt: int = 1,
        failed_drags: int = 0,
    ) -> Tuple[Optional[int], Optional[Tuple[Any, ...]]]:
        try:
            if not page.locator("#cx_imgBg").count():
                return None, None
            urls: List[str] = []
            small = None
            for _ in range(5):
                bg = page.locator("#cx_imgBg").evaluate("(e) => getComputedStyle(e).backgroundImage")
                urls = re.findall(r"url\([\"']?(.*?)[\"']?\)", bg or "")
                small = page.locator("#cx_imgBg .cx_imgBtn img").get_attribute("src")
                if urls and small:
                    break
                page.wait_for_timeout(400)
            if not urls or not small:
                return None, None
            bigb = page.request.get(urls[0], headers={"Referer": page.url}).body()
            smb = page.request.get(small, headers={"Referer": page.url}).body()
            big = cv2.imdecode(np.frombuffer(bigb, np.uint8), cv2.IMREAD_COLOR)
            sm = cv2.imdecode(np.frombuffer(smb, np.uint8), cv2.IMREAD_UNCHANGED)
            if big is None or sm is None or getattr(sm, "ndim", 0) < 3 or sm.shape[2] < 4:
                return None, None
            alpha = sm[:, :, 3]
            a = alpha > 128
            ys, xs = np.where(a)
            if len(xs) == 0:
                return None, None
            x0, x1, y0, y1 = int(xs.min()), int(xs.max() + 1), int(ys.min()), int(ys.max() + 1)
            ix0, ix1, iy0, iy1 = x0 + 9, x1 - 9, y0 + 9, y1 - 9
            if ix1 <= ix0 or iy1 <= iy0:
                return None, None
            tpl = cv2.cvtColor(sm[iy0:iy1, ix0:ix1], cv2.COLOR_BGRA2GRAY).astype(np.float32)
            gray = cv2.cvtColor(big, cv2.COLOR_BGR2GRAY).astype(np.float32)

            def z(arr: Any) -> Any:
                arr = arr - arr.mean()
                return arr / (arr.std() + 1e-6)

            tz = z(tpl)
            h, w = gray.shape
            best = (-9.0, None)
            for xt in range(0, w - x1 + 1):
                sub = gray[iy0:iy1, xt + ix0:xt + ix1]
                if sub.shape != tpl.shape:
                    continue
                ncc = float((z(sub) * tz).mean())
                if ncc > best[0]:
                    best = (ncc, xt)
            ncc, xt0 = best
            if xt0 is None:
                return None, None
            mask = a[y0:y1, x0:x1].astype(np.uint8)
            k3 = np.ones((3, 3), np.uint8)
            boundary = (cv2.dilate(mask, k3) - cv2.erode(mask, k3)) > 0
            ed = cv2.dilate(cv2.Canny(gray.astype(np.uint8), 30, 90), k3) > 0
            bt = (-1.0, xt0)
            for xt in range(max(0, xt0 - 10), min(w - x1, xt0 + 10) + 1):
                sub = ed[y0:y1, xt + x0:xt + x1]
                if sub.shape != mask.shape:
                    continue
                sc = float(sub[boundary].mean())
                if sc > bt[0]:
                    bt = (sc, xt)
            target = pick_captcha_target(int(xt0), float(ncc), bt[1])
            engine = "opencv"
            # 三轨轮换与降级策略：
            # - 正常优先 OpenCV（高 NCC）；
            # - 失败第 1 次 / 低 NCC 优先尝试 ddddocr；若 ddddocr 不可用则立即落到 AntiCAP；
            # - 失败第 2 次主动切 AntiCAP SDK/网关，避免 ddddocr 返回误坐标锁死第三轨；
            # - 失败第 3 次若新滑块 OpenCV 高置信则回到 OpenCV，否则依次回退 AntiCAP -> ddddocr。
            fail_stage = max(int(failed_drags), 1 if prefer_fallback else 0)
            low_ncc = float(ncc) < self.ncc_threshold
            high_ncc_opencv = float(ncc) >= 0.90
            if fail_stage > 0 or low_ncc:
                track = (fail_stage - 1) % 3 if fail_stage > 0 else 0
                if track == 0:
                    dd_target = self._solve_captcha_ddddocr(big, sm, x0, x1, y0, y1, w)
                    if dd_target is not None and not (high_ncc_opencv and abs(dd_target - target) > 15):
                        target = dd_target
                        engine = "ddddocr"
                    else:
                        ac_target = self._solve_captcha_anticap(big, sm, x0, x1, y0, y1, w)
                        if ac_target is not None and not (high_ncc_opencv and abs(ac_target - target) > 15):
                            target = ac_target
                            engine = "anticap"
                elif track == 1:
                    ac_target = self._solve_captcha_anticap(big, sm, x0, x1, y0, y1, w)
                    if ac_target is not None and not (high_ncc_opencv and abs(ac_target - target) > 15):
                        target = ac_target
                        engine = "anticap"
                    else:
                        dd_target = self._solve_captcha_ddddocr(big, sm, x0, x1, y0, y1, w)
                        if dd_target is not None and not (high_ncc_opencv and abs(dd_target - target) > 15):
                            target = dd_target
                            engine = "ddddocr"
                else:
                    if low_ncc:
                        ac_target = self._solve_captcha_anticap(big, sm, x0, x1, y0, y1, w)
                        if ac_target is not None:
                            target = ac_target
                            engine = "anticap"
                        else:
                            dd_target = self._solve_captcha_ddddocr(big, sm, x0, x1, y0, y1, w)
                            if dd_target is not None:
                                target = dd_target
                                engine = "ddddocr"
            elif self.captcha_api_url:
                if float(ncc) < min(0.88, self.ncc_threshold + 0.1):
                    ac_target = self._solve_captcha_anticap(big, sm, x0, x1, y0, y1, w)
                    if ac_target is not None and abs(ac_target - target) <= 4:
                        target = int(round((target + ac_target) / 2.0))
                        engine = "opencv+anticap"
            info = (int(target), round(ncc, 3), round(bt[0], 3), int(xt0), int(x0), int(y0), w, h, engine)
            return int(target), info
        except Exception as e:
            logger.debug(f"[考试] 计算滑块位置失败: {e}")
            return None, None

    @staticmethod
    def _img_left(page: Any) -> float:
        s = page.locator(".cx_imgBtn").get_attribute("style") or ""
        m = re.search(r"left:\s*(-?[0-9.]+)px", s)
        return float(m.group(1)) if m else 0.0

    def _drag_to(self, page: Any, target: int) -> None:
        """拟人化非线性滑块轨迹拖动（随机步数 + 轻微过冲回拉 + 纵轴微漂移 + 像素级闭环精修）。"""
        box = page.locator(".cx_rightBtn").bounding_box()
        if not box:
            raise RuntimeError("slider not found")
        sx = box["x"] + box["width"] * random.uniform(0.38, 0.62)
        sy = box["y"] + box["height"] * random.uniform(0.38, 0.62)
        page.mouse.move(sx, sy)
        page.wait_for_timeout(random.randint(130, 260))
        page.mouse.down()
        page.wait_for_timeout(random.randint(45, 95))
        overshoot = random.uniform(4.0, 12.0)
        guess = float(target) + overshoot
        steps = random.randint(36, 56)
        y_drift = 0.0
        for i in range(1, steps + 1):
            t = i / steps
            # 先快后慢的人手缓出曲线，避免匀速机械直线
            ease = 1.0 - (1.0 - t) ** 3
            y_drift = max(-3.5, min(3.5, y_drift + random.uniform(-0.7, 0.7)))
            page.mouse.move(sx + guess * ease, sy + y_drift)
            dt_ms = random.randint(8, 16) if t < 0.7 else random.randint(15, 28)
            page.wait_for_timeout(dt_ms)
        page.wait_for_timeout(random.randint(120, 240))
        cur = self._img_left(page)
        for _ in range(6):
            diff = target - cur
            if abs(diff) < 0.5:
                break
            page.mouse.move(sx + guess + diff, sy + random.uniform(-0.8, 0.8))
            page.wait_for_timeout(random.randint(130, 230))
            guess += diff
            cur = self._img_left(page)
        page.wait_for_timeout(random.randint(120, 220))
        cur = self._img_left(page)
        if abs(target - cur) >= 0.75:
            page.mouse.move(sx + guess + (target - cur), sy)
            page.wait_for_timeout(random.randint(120, 200))
        logger.debug(f"[考试] 滑块拖动结束: target={target} left={self._img_left(page):.1f}")
        page.wait_for_timeout(random.randint(90, 170))
        page.mouse.up()

    def _refresh_captcha(self, page: Any, url: str) -> None:
        try:
            ref = page.locator(".cx_refresh").first
            if ref.is_visible():
                ref.click()
                page.wait_for_timeout(1800)
                return
        except Exception:
            pass
        self._begin_exam(page, url)

    def _detect_exam_face_prompt(self, page: Any) -> bool:
        try:
            if page.locator("#faceRecognitionComparePop:visible, .faceCollectStartPop1:visible, .faceRecognition_0:visible").count():
                return True
        except Exception:
            pass
        body = self._body_text(page)
        if any(k in body for k in ("请正对摄像头", "开始采集", "扫码识别")):
            return True
        return "人脸识别" in body and any(k in body for k in ("开始识别", "重新识别", "拍照", "扫码"))

    def _wait_exam_face(self, page: Any, timeout_sec: int = 300) -> bool:
        try:
            from api.browser_video import _beep_alert, _try_auto_click_face
        except Exception:
            _beep_alert = lambda: None  # noqa: E731
            _try_auto_click_face = lambda _p: False  # noqa: E731
        auto_tried = False
        warned = False
        deadline = time.monotonic() + max(30, int(timeout_sec))
        while time.monotonic() < deadline:
            if "reVersionTestStartNew" in page.url:
                return True
            if not self._detect_exam_face_prompt(page):
                page.wait_for_timeout(1200)
                if "reVersionTestStartNew" in page.url or not self._detect_exam_face_prompt(page):
                    return True
            if self.face_auto_capture and not auto_tried:
                auto_tried = True
                if _try_auto_click_face(page):
                    logger.info("[考试] 检测到人脸识别，已自动点击采集/识别（请确保摄像头或 OBS 虚拟摄像头已开启）")
                    page.wait_for_timeout(3500)
                    continue
            if not warned:
                warned = True
                _beep_alert()
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                logger.warning(f"[人脸验证] [考试] 考试入口弹出人脸识别，请在弹出的浏览器窗口中手动完成验证（最长等待 {timeout_sec} 秒）")
            page.wait_for_timeout(2000)
        return False

    def _enter_exam(self, page: Any, url: str, *, is_headful: Optional[bool] = None) -> Tuple[bool, str]:
        headful = self._is_headful if is_headful is None else bool(is_headful)
        dialogs: List[str] = []
        resp_state: Dict[str, Any] = {"captcha_ok": None, "examcheck_msg": ""}
        on_dialog_fn = None
        on_resp_fn = None
        try:
            def _on_dialog(dialog: Any) -> None:
                try:
                    msg = (dialog.message or "").strip()
                    dialogs.append(msg)
                    if msg:
                        logger.info(f"[考试] 页面弹窗: {msg[:160]}")
                    dialog.accept()
                except Exception:
                    pass
            page.on("dialog", _on_dialog)
            on_dialog_fn = _on_dialog
        except Exception:
            pass
        try:
            def _on_response(resp: Any) -> None:
                try:
                    rurl = str(getattr(resp, "url", "") or "").lower()
                    if "check/verification/result" in rurl:
                        txt = resp.text() or ""
                        if '"result":true' in txt.replace(" ", ""):
                            resp_state["captcha_ok"] = True
                        elif '"result":false' in txt.replace(" ", ""):
                            resp_state["captcha_ok"] = False
                    elif "/exam/test/examcheck" in rurl:
                        txt = resp.text() or ""
                        data = json.loads(txt) if txt.strip().startswith("{") else {}
                        if isinstance(data, dict):
                            st_val = data.get("status")
                            is_rejected = (
                                st_val is False
                                or (
                                    isinstance(st_val, (int, str))
                                    and str(st_val).strip().lower() in ("false", "0")
                                )
                            )
                            if is_rejected:
                                msg = str(data.get("msg") or "").strip()
                                if msg:
                                    resp_state["examcheck_msg"] = msg
                except Exception:
                    pass
            page.on("response", _on_response)
            on_resp_fn = _on_response
        except Exception:
            pass

        try:
            self._begin_exam(page, url)

            def _blocked_reason() -> str:
                if resp_state.get("examcheck_msg"):
                    return str(resp_state["examcheck_msg"])
                msgs = list(dialogs)
                try:
                    msgs.append(self._body_text(page))
                except Exception:
                    pass
                for msg in msgs:
                    if any(k in msg for k in ("任务点未完成", "不能参加考试")):
                        return "章节任务点未完成100%，不能参加考试"
                return ""

            failed_drags = 0
            for attempt in range(1, self.captcha_attempts + 1):
                if "reVersionTestStartNew" in page.url:
                    page.wait_for_timeout(1500)
                    self._dismiss_continue(page)
                    return True, ""
                if self._dismiss_continue(page) and "reVersionTestStartNew" in page.url:
                    page.wait_for_timeout(1200)
                    return True, ""
                reason = _blocked_reason()
                if reason:
                    return False, reason
                if self._detect_exam_face_prompt(page):
                    if not headful:
                        return False, "NEED_FACE_HEADFUL"
                    if self._wait_exam_face(page, timeout_sec=300) and "reVersionTestStartNew" in page.url:
                        return True, ""
                    continue
                body = self._body_text(page)
                if "失败过多" in body or any("失败过多" in msg for msg in dialogs):
                    logger.info("[考试] 验证码失败次数过多，重新打开考试入口")
                    dialogs.clear()
                    failed_drags = 0
                    self._begin_exam(page, url)
                    continue
                try:
                    target, info = self._solve_captcha(
                        page,
                        prefer_fallback=(failed_drags > 0),
                        attempt=attempt,
                        failed_drags=failed_drags,
                    )
                except Exception as e:
                    logger.debug(f"[考试] 滑块识别异常: {e}")
                    target, info = None, None
                logger.info(f"[考试] 滑块识别 attempt {attempt}: info={info} target={target}")
                used_fallback = bool(info and len(info) >= 9 and info[8] in ("ddddocr", "anticap", "opencv+anticap"))
                if target is None or info is None or (not used_fallback and info[1] < self.ncc_threshold):
                    self._refresh_captcha(page, url)
                    continue
                resp_state["captcha_ok"] = None
                resp_state["examcheck_msg"] = ""
                try:
                    self._drag_to(page, int(target))
                except Exception as e:
                    logger.info(f"[考试] 拖动滑块失败: {e}")
                    failed_drags += 1
                    self._refresh_captcha(page, url)
                    continue
                # 短步轮询：立即响应跳转成功、examcheck 业务拦截或滑块失败，避免无意义干等 12 秒
                wait_deadline = time.monotonic() + 12.0
                while time.monotonic() < wait_deadline:
                    if "reVersionTestStartNew" in page.url:
                        break
                    if resp_state.get("examcheck_msg"):
                        break
                    if resp_state.get("captcha_ok") is False:
                        page.wait_for_timeout(400)
                        break
                    page.wait_for_timeout(250)
                if "reVersionTestStartNew" in page.url:
                    page.wait_for_timeout(1500)
                    self._dismiss_continue(page)
                    return True, ""
                if resp_state.get("examcheck_msg"):
                    msg = str(resp_state["examcheck_msg"])
                    if resp_state.get("captcha_ok") is True:
                        logger.info(f"[考试] 滑块验证已通过 (attempt {attempt})，平台拒绝进入: {msg}")
                    else:
                        logger.info(f"[考试] 平台拒绝进入: {msg}")
                    return False, msg
                reason = _blocked_reason()
                if reason:
                    return False, reason
                if any("失败过多" in msg for msg in dialogs):
                    logger.info("[考试] 验证码失败次数过多，重新打开考试入口")
                    dialogs.clear()
                    failed_drags = 0
                    self._begin_exam(page, url)
                    continue
                captcha_text = ""
                try:
                    if page.locator("#captcha").count():
                        captcha_text = page.locator("#captcha").inner_text()[:120].replace("\n", " | ")
                except Exception:
                    pass
                if resp_state.get("captcha_ok") is True:
                    logger.info(f"[考试] 滑块验证已通过但页面未跳转 attempt {attempt}: {captcha_text}")
                else:
                    logger.info(f"[考试] 滑块未通过 attempt {attempt}: {captcha_text}")
                failed_drags += 1
                page.wait_for_timeout(900)
                self._refresh_captcha(page, url)
            return False, "进入考试失败（验证码未通过）"
        finally:
            remove_fn = getattr(page, "remove_listener", None)
            if callable(remove_fn):
                for ev_name, handler in (("dialog", on_dialog_fn), ("response", on_resp_fn)):
                    if handler is not None:
                        try:
                            remove_fn(ev_name, handler)
                        except Exception:
                            pass

    # ---------- 考试列表 / 答题 ----------
    @staticmethod
    def _find_exam_list_frame(page: Any) -> Any:
        try:
            for frame in page.frames:
                if "/exam/exam-list" in (frame.url or ""):
                    return frame
        except Exception:
            pass
        return None

    def _read_exam_list(self, page: Any, wait_ms: int = 12000) -> Tuple[str, str, str]:
        """等待考试列表 iframe 并返回 (html, body_text, src)。"""
        frame = None
        for _ in range(max(1, int(wait_ms / 500))):
            frame = self._find_exam_list_frame(page)
            if frame is not None:
                break
            page.wait_for_timeout(500)
        if frame is not None:
            try:
                frame.wait_for_selector(".bottomList", timeout=8000)
            except Exception:
                pass
            html = ""
            txt = ""
            try:
                html = frame.content()
            except Exception:
                pass
            try:
                txt = frame.locator("body").inner_text(timeout=2000)
            except Exception:
                pass
            return html, txt, frame.url or ""
        src = ""
        try:
            src = page.get_attribute("#frame_content-ks", "src") or ""
        except Exception:
            pass
        return "", "", src

    def discover(self, page: Any, course: Dict[str, Any]) -> List[Dict[str, Any]]:
        cid = str(course.get("courseId", ""))
        clazz = str(course.get("clazzId", ""))
        cpi = str(course.get("cpi", ""))
        url = COURSE_MIDDLE_URL.format(course_id=cid, clazz_id=clazz, cpi=cpi)
        last_err = ""
        empty_words = ("暂无", "没有考试", "未发布", "无考试")
        for attempt in range(1, 4):
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                last_err = f"打开课程页面失败: {e}"
            else:
                page.wait_for_timeout(1500)
                clicked = False
                for sel in ('a[data-url*="/exam/exam-list"]:visible', 'a[title="考试"]:visible',
                            'a:has-text("考试"):visible'):
                    try:
                        loc = page.locator(sel)
                        if loc.count():
                            loc.first.click(timeout=5000)
                            clicked = True
                            break
                    except Exception as e:
                        last_err = f"点击考试入口失败: {e}"
                if not clicked:
                    try:
                        page.get_by_text("考试", exact=True).first.click(timeout=5000)
                        clicked = True
                    except Exception as e:
                        last_err = f"未找到考试入口: {e}"
                page.wait_for_timeout(1200)
                html, txt, src = self._read_exam_list(page, 12000)
                if html:
                    items = parse_exam_list_html(html)
                    if items:
                        for it in items:
                            it.setdefault("course_id", cid)
                        return items
                    if any(w in txt for w in empty_words):
                        logger.info(f"[考试] 课程《{course.get('title', '')}》考试列表为空")
                        return []
                    last_err = "考试列表页已打开，但未解析到考试条目"
                elif src:
                    try:
                        page.goto(src, wait_until="domcontentloaded", timeout=60000)
                        page.wait_for_timeout(2000)
                        items = parse_exam_list_html(page.content())
                        if items:
                            for it in items:
                                it.setdefault("course_id", cid)
                            return items
                        txt2 = self._body_text(page)
                        if any(w in txt2 for w in empty_words):
                            logger.info(f"[考试] 课程《{course.get('title', '')}》考试列表为空")
                            return []
                        last_err = "考试列表 iframe 内容为空"
                    except Exception as e:
                        last_err = f"打开考试列表 iframe 失败: {e}"
                else:
                    last_err = "考试列表 iframe 未加载"
            logger.warning(f"[考试] 读取考试列表第 {attempt} 次未成功（{course.get('title', '')}）: {last_err}")
            page.wait_for_timeout(1200)
        raise RuntimeError(last_err or "无法读取考试列表")

    def _answer_preview(self, page: Any, plans: Dict[str, List[str]], questions: List[Dict[str, Any]]) -> Tuple[bool, str]:
        qtypes = {q["qid"]: q.get("type", "") for q in questions}
        n = page.locator("div.questionLi").count()
        if n != len(questions):
            return False, f"预览题目数量变化：{n} != {len(questions)}"
        for i in range(n):
            li = page.locator("div.questionLi").nth(i)
            qid = str(li.get_attribute("data") or "")
            target = set(plans.get(qid) or [])
            if not target:
                # 严格模式（fill_missing=false）下未命中的题留空，但整张试卷仍继续作答/交卷。
                logger.info(f"[考试] 第 {i + 1} 题（qid={qid}）未命中题库，按要求留空")
                continue
            qtype = qtypes.get(qid, "")
            opts = li.locator("div.answerBg")
            no = opts.count()
            info: List[Tuple[str, Any]] = []
            for j in range(no):
                o = opts.nth(j)
                lab = o.locator('span[class*="num_option"]').first.inner_text().strip()
                info.append((lab, o))
            labs = {lab for lab, _ in info}
            if not target.issubset(labs):
                return False, f"第 {i + 1} 题答案标签 {sorted(target)} 不在页面选项 {sorted(labs)} 中"
            for _round in range(4):
                sel = set()
                for lab, o in info:
                    sp = o.locator('span[class*="num_option"]').first
                    cl = sp.get_attribute("class") or ""
                    if "check_answer" in cl or o.get_attribute("aria-checked") == "true":
                        sel.add(lab)
                if "多选" in qtype:
                    wrong = [lab for lab, _ in info if (lab in target) != (lab in sel)]
                else:
                    wrong = [lab for lab in target if lab not in sel]
                    if not wrong and sel and sel != target:
                        wrong = list(target)
                if not wrong:
                    break
                for lab in wrong:
                    o = next(o for l, o in info if l == lab)
                    try:
                        o.click(timeout=5000)
                    except Exception as e:
                        return False, f"第 {i + 1} 题点击选项 {lab} 失败: {e}"
                    page.wait_for_timeout(random.randint(350, 850))
                page.wait_for_timeout(random.randint(120, 260))
            sel = set()
            for lab, o in info:
                sp = o.locator('span[class*="num_option"]').first
                cl = sp.get_attribute("class") or ""
                if "check_answer" in cl or o.get_attribute("aria-checked") == "true":
                    sel.add(lab)
            if sel != target:
                return False, f"第 {i + 1} 题选中 {sorted(sel)} != 目标 {sorted(target)}"
            if (i + 1) % 10 == 0:
                logger.info(f"[考试] 已作答 {i + 1}/{n} 题")
        return True, ""

    def _verify_after_reload(self, page: Any, plans: Dict[str, List[str]], total: int) -> Tuple[bool, str]:
        try:
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
        except Exception as e:
            return False, f"刷新预览页失败: {e}"
        q2 = parse_preview_html(page.content())
        if len(q2) != total:
            return False, f"刷新后题目数量 {len(q2)} != {total}"
        bad = []
        for q in q2:
            qid = q["qid"]
            want = sorted(plans.get(qid) or [])
            got = sorted(q.get("selected_labels") or [])
            if got != want:
                bad.append((q.get("num"), want, got))
        if bad:
            return False, f"刷新后校验不一致 {len(bad)} 题，例如 {bad[:5]}"
        return True, ""

    def _submit_exam(self, page: Any) -> Dict[str, Any]:
        page.locator('a:has-text("交卷")').first.click(timeout=6000)
        page.wait_for_timeout(1200)
        confirmed = False
        for sel in ['a:has-text("确定"):visible', 'a:has-text("确认"):visible', ".jb_btn_92:visible"]:
            try:
                loc = page.locator(sel)
                if loc.count():
                    loc.first.click(timeout=3000)
                    confirmed = True
                    break
            except Exception:
                pass
        if not confirmed:
            logger.warning("[考试] 未找到交卷确认按钮，可能未真正提交")
        # 动态等待跳转到 /exam/test/look 或页面出现交卷成功，最长等待 12 秒，避免网络慢误判 unknown
        try:
            page.wait_for_url("**/exam/test/look**", timeout=12000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        url = page.url
        txt = self._body_text(page)
        m = re.search(r"本次成绩\s*([0-9]+(?:\.[0-9]+)?)\s*分", txt)
        m2 = re.search(r"最终成绩\s*([0-9]+(?:\.[0-9]+)?)\s*分", txt)
        ok = ("/exam/test/look" in url) or ("交卷成功" in txt)
        # “取最高成绩”的提示位于页面隐藏的确认弹窗里，inner_text 取不到，需连同 HTML 一起解析。
        try:
            page_html = page.content()
        except Exception:
            page_html = ""
        rinfo = parse_retake_info(txt + "\n" + page_html)
        harvested = 0
        if ok and self.auto_harvest_bank and page_html:
            try:
                root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                resolved_dir = resolve_bank_dir(self.bank_dir, project_root=root, prefer_existing_only=False)
                store = BankStore(resolved_dir, project_root=root)
                detail_html = page_html
                if "questionLi" not in detail_html:
                    detail_url = extract_exam_detail_url(page_html)
                    if detail_url:
                        resp = page.request.get(detail_url, headers={"Referer": url})
                        if resp and getattr(resp, "ok", False):
                            detail_html = resp.text()
                harvested = store.harvest_exam_look_html(detail_html)
                if harvested > 0 and hasattr(self.bank, "reload"):
                    try:
                        self.bank.reload()
                    except Exception:
                        pass
            except Exception as exc:
                logger.debug(f"[考试] 交卷后自动收割查卷页跳过: {exc}")
        return {
            "status": "submitted" if ok else "unknown",
            "confirmed": confirmed,
            "score": m.group(1) if m else None,
            "final_score": m2.group(1) if m2 else None,
            "retake_allowed": rinfo["retake_allowed"],
            "retake_used": rinfo["retake_used"],
            "retake_left": rinfo["retake_left"],
            "best_score_policy": rinfo["best_score_policy"],
            "harvested_count": harvested,
            "url": url,
            "text": txt[:300],
        }

    def _record_missing(self, course: Dict[str, Any], item: Dict[str, Any],
                        missing_qs: List[Dict[str, Any]], path: Optional[str] = None) -> None:
        """把未命中题库的考试题目去重追加到统一主库 exam_missing.json，供后续补库。"""
        if not missing_qs:
            return
        from api.bank_store import _atomic_write_json, _interprocess_lock
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if not path:
            resolved_dir = resolve_bank_dir(self.bank_dir, project_root=root, prefer_existing_only=False)
            path = os.path.join(resolved_dir, "exam_missing.json")
        now = datetime.now().isoformat(timespec="seconds")
        with _interprocess_lock(path):
            data: Dict[str, Any] = {"updated": now, "items": []}
            if os.path.isfile(path):
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        old = json.load(f)
                    if isinstance(old, dict) and isinstance(old.get("items"), list):
                        data = old
                except Exception as e:
                    logger.warning(f"[考试] 读取缺题目录失败，将重建 {path}: {type(e).__name__}")
            items: List[Dict[str, Any]] = data.setdefault("items", [])
            index: Dict[Tuple[str, str], int] = {}
            for i, it in enumerate(items):
                try:
                    index[(str(it.get("exam_id", "")), normalize_stem(it.get("stem", "")))] = i
                except Exception:
                    continue
            for q in missing_qs:
                stem = str(q.get("stem", "") or "")
                key = (str(item.get("exam_id", "")), normalize_stem(stem))
                entry = {
                    "course": course.get("title", ""),
                    "course_id": str(course.get("courseId", "") or item.get("course_id", "")),
                    "exam_id": str(item.get("exam_id", "")),
                    "title": item.get("title", ""),
                    "num": q.get("num"),
                    "type": q.get("type", ""),
                    "stem": stem,
                    "options": [
                        {"label": o.get("label", ""), "text": o.get("text", "")}
                        for o in (q.get("options") or [])
                    ],
                }
                if key in index:
                    old_item = items[index[key]]
                    old_item.update(entry)
                    old_item["last_seen"] = now
                    try:
                        old_item["seen_count"] = int(old_item.get("seen_count", 1)) + 1
                    except Exception:
                        old_item["seen_count"] = 2
                else:
                    entry["first_seen"] = now
                    entry["last_seen"] = now
                    entry["seen_count"] = 1
                    items.append(entry)
                    index[key] = len(items) - 1
            data["updated"] = now
            _atomic_write_json(path, data)
            logger.info(f"[考试] 未命中题目已记录到 {path}（累计 {len(items)} 条）")

    def _run_attempt(self, context: Any, course: Dict[str, Any], item: Dict[str, Any],
                     reset: bool = False) -> Dict[str, Any]:
        title = item.get("title") or f"考试 {item.get('exam_id', '')}"
        res: Dict[str, Any] = {
            "course": course.get("title", ""),
            "course_id": str(course.get("courseId", "")),
            "exam_id": str(item.get("exam_id", "")),
            "title": title,
            "status": "error",
            "score": None,
            "final_score": None,
            "message": "",
        }
        page = context.new_page()
        attempt_start = time.monotonic()
        try:
            cid = str(course.get("courseId", "") or item.get("course_id", ""))
            clazz = str(course.get("clazzId", ""))
            cpi = str(course.get("cpi", ""))
            exam_id = str(item.get("exam_id", ""))
            url = EXAM_NOTES_URL.format(course_id=cid, clazz_id=clazz, exam_id=exam_id, cpi=cpi)
            if reset:
                url = url + ("&" if "?" in url else "?") + "reset=true"
            logger.info(f"[考试] 进入考试: {course.get('title', '')} - {title}")
            entered, reason = self._enter_exam(page, url)
            if not entered and reason == "NEED_FACE_HEADFUL":
                # 无头模式遇到人脸拦截时，优先自动拉起临时有头浏览器重试过脸与作答
                if not self._is_headful:
                    logger.warning(f"[考试] {title} 需要人脸识别，自动切换有头浏览器重试...")
                    headful_res = self._retry_attempt_headful(context, course, item, reset=reset)
                    if headful_res is not None:
                        return headful_res
                res["status"] = "blocked"
                res["message"] = "检测到考试需要人脸识别，请将 config.ini 中 [exam] headless 设为 false 后重新运行以在有头浏览器中完成过脸"
                logger.warning(f"[考试] 无法在无头模式下进入 {title}: {res['message']}")
                return res
            if not entered:
                res["status"] = "blocked"
                res["message"] = reason
                logger.warning(f"[考试] 无法进入 {title}: {reason}")
                return res
            page.wait_for_timeout(2000)
            self._dismiss_continue(page)
            prev_pages = list(getattr(context, "pages", []) or [])
            try:
                link = page.locator('a:has-text("整卷预览")').first
                if link.count():
                    link.click(timeout=5000)
                else:
                    page.evaluate("topreview()")
            except Exception:
                try:
                    page.evaluate("topreview()")
                except Exception as e:
                    res["message"] = f"打开整卷预览失败: {e}"
                    return res
            try:
                page.wait_for_url("**/exam/preview**", timeout=15000)
            except Exception:
                # 兼容 target="_blank" 在新标签页打开整卷预览
                cur_pages = list(getattr(context, "pages", []) or [])
                for pg_cand in cur_pages:
                    cand_url = getattr(pg_cand, "url", "")
                    if pg_cand not in prev_pages and isinstance(cand_url, str) and "/exam/preview" in cand_url:
                        page = pg_cand
                        break
            page.wait_for_timeout(2500)
            try:
                close_btn = page.locator("a.confirmClose:visible")
                if close_btn.count():
                    close_btn.first.click()
                    page.wait_for_timeout(800)
            except Exception:
                pass
            html = page.content()
            questions = parse_preview_html(html)
            if not questions:
                res["message"] = "整卷预览解析不到题目（可能未进入预览页）"
                logger.warning(f"[考试] {title}: {res['message']}")
                return res
            plans: Dict[str, List[str]] = {}
            missing_qs: List[Dict[str, Any]] = []
            for q in questions:
                m = self.bank.match_question(q)
                if m and m.get("labels"):
                    plans[q["qid"]] = m["labels"]
                else:
                    missing_qs.append(q)
            total = len(questions)
            tiku_hits = 0
            if missing_qs and self.tiku is not None:
                extra = self._tiku_fallback(missing_qs)
                for qid, labs in extra.items():
                    if qid and labs and qid not in plans:
                        plans[qid] = labs
                tiku_hits = len(extra)
            remaining_qs = [q for q in missing_qs if str(q.get("qid")) not in plans]
            missing = [{"num": q.get("num"), "type": q.get("type"), "stem": q.get("stem", "")[:80]}
                       for q in remaining_qs]
            cover = len(plans) / total if total else 0.0
            logger.info(
                f"[考试] {title}: 题库覆盖 {len(plans)}/{total} ({cover * 100:.1f}%)，"
                f"Tiku 回退命中 {tiku_hits} 题"
            )
            res["cover"] = round(cover, 4)
            res["tiku_hits"] = tiku_hits
            res["missing"] = missing
            if remaining_qs:
                try:
                    self._record_missing(course, item, remaining_qs)
                except Exception as e:
                    logger.warning(f"[考试] 记录未命中题目失败: {type(e).__name__}: {e}")
            low_cover_paused = bool(self.pause_on_low_cover and cover < self.min_cover)
            if low_cover_paused:
                logger.warning(
                    f"[考试] {title}: 题库覆盖 {len(plans)}/{total} ({cover * 100:.1f}%) 低于保护阈值 "
                    f"{self.min_cover:.0%}，将填完已命中题并保留草稿不交卷（缺题已写入 exam_missing.json，补库后可用续考 resume 交卷）"
                )
            elif cover < self.min_cover:
                logger.warning(
                    f"[考试] {title}: 题库覆盖 {len(plans)}/{total} 低于参考阈值 {self.min_cover:.0%}，"
                    "仍继续作答并交卷（不再跳过）"
                )
            guessed: List[Any] = []
            if remaining_qs and not low_cover_paused:
                if self.fill_missing:
                    for q in remaining_qs:
                        stem_key = normalize_stem(q.get("stem", ""))
                        avoid = self._prev_guesses.get(stem_key) if stem_key else None
                        labs = self._guess_labels(q, avoid=avoid)
                        if labs:
                            plans[q["qid"]] = labs
                            guessed.append(q.get("num"))
                            if stem_key:
                                sig = self._option_signature(q, labs)
                                bucket = self._prev_guesses.setdefault(stem_key, [])
                                if sig not in bucket:
                                    bucket.append(sig)
                    res["guessed"] = guessed
                    if guessed:
                        logger.warning(
                            f"[考试] {title}: {len(guessed)} 题未命中题库，已随机猜测补全"
                            "（fill_missing=true；可在结果报告中查看 guessed 列表）"
                        )
                else:
                    logger.warning(
                        f"[考试] {title}: 有 {len(remaining_qs)} 题未命中且 fill_missing=false，"
                        "这些题将留空，但整张试卷仍会提交（避免考试挂起）"
                    )
                    res["guessed"] = []
            else:
                res["guessed"] = []
            ok, msg = self._answer_preview(page, plans, questions)
            if not ok:
                res["message"] = msg
                logger.warning(f"[考试] {title}: 作答失败: {msg}")
                return res
            if low_cover_paused:
                if plans:
                    try:
                        page.wait_for_timeout(1500)
                        self._verify_after_reload(page, plans, total)
                    except Exception:
                        pass
                res["status"] = "paused_low_cover"
                res["message"] = (
                    f"覆盖率 {cover * 100:.1f}% 低于保护阈值 {self.min_cover:.0%}，已保存已命中答案草稿并暂停交卷；"
                    "请补齐 exam_missing.json 后使用续考（resume）继续交卷"
                )
                return res
            ok, msg = self._verify_after_reload(page, plans, total)
            if not ok:
                res["message"] = msg
                logger.warning(f"[考试] {title}: 复核失败: {msg}")
                return res
            if not self.auto_submit:
                res["status"] = "answered"
                res["message"] = "已作答并通过复核，auto_submit=false 未交卷"
                logger.info(f"[考试] {title}: {res['message']}")
                return res
            # 拟人最低交卷驻留时长，避免整卷几十秒秒交触发风控复核
            if self.exam_min_seconds > 0:
                elapsed_exam = time.monotonic() - attempt_start
                remain = self.exam_min_seconds - elapsed_exam
                if remain > 0:
                    logger.info(f"[考试] {title}: 距最低安全作答时长还差 {remain:.0f} 秒，自然滚动停留后再交卷")
                    end_wait = time.monotonic() + remain
                    while time.monotonic() < end_wait:
                        try:
                            page.mouse.wheel(0, random.choice([-240, 240, 360]))
                        except Exception:
                            pass
                        step_sec = min(5.0, max(0.5, end_wait - time.monotonic()))
                        wait_or_cancel(step_sec)
            sub = self._submit_exam(page)
            res.update(sub)
            res["message"] = "交卷成功" if sub["status"] == "submitted" else "已点击交卷但未确认成功"
            logger.info(
                f"[考试] {title}: 状态={res['status']} 本次成绩={res.get('score')} 最终成绩={res.get('final_score')}"
            )
            return res
        except Exception as e:
            res["message"] = f"{type(e).__name__}: {e}"
            logger.error(f"[考试] {title} 异常: {res['message']}")
            return res
        finally:
            try:
                page.close()
            except Exception:
                pass

    def _retry_attempt_headful(
        self,
        orig_context: Any,
        course: Dict[str, Any],
        item: Dict[str, Any],
        *,
        reset: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """无头模式下触发人脸识别时，复用外层 Playwright 实例启动有头浏览器完成过脸与作答（禁止嵌套 sync_playwright）。"""
        pw = self._playwright
        if pw is None:
            logger.warning("[考试] 当前无可用 Playwright 实例，无法自动切换有头浏览器")
            return None
        try:
            from api.browser_stealth import create_stealth_context
            raw_cookies = orig_context.cookies()
            cookies = [
                {
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain", ".chaoxing.com"),
                    "path": c.get("path", "/"),
                }
                for c in raw_cookies
                if c.get("name") and c.get("value") and "chaoxing.com" in str(c.get("domain", ""))
            ]
            if not cookies:
                return None
            prev_flag = self._is_headful
            self._is_headful = True
            browser = None
            ctx = None
            try:
                browser = self.launch(pw, headless=False)
                ctx = create_stealth_context(
                    browser,
                    cookies,
                    headless=False,
                    grant_camera=bool(self.face_auto_capture),
                    timeout_ms=15000,
                )
                return self._run_attempt(ctx, course, item, reset=reset)
            finally:
                self._is_headful = prev_flag
                if ctx is not None:
                    try:
                        ctx.close()
                    except Exception:
                        pass
                if browser is not None:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except Exception as exc:
            logger.warning(f"[考试] 自动切换有头浏览器重试失败: {type(exc).__name__}: {exc}")
            return None

    def _should_auto_retake(self, res: Dict[str, Any]) -> bool:
        """交卷后是否自动重考：有剩余次数 + 页面明确取最高 + 有猜题或低于及格线。"""
        if not (self.auto_retake and self.auto_submit):
            return False
        if res.get("status") != "submitted":
            return False
        try:
            score = float(res.get("score")) if res.get("score") not in (None, "") else None
        except (TypeError, ValueError):
            score = None
        if score is not None and score >= 100.0:
            return False
        try:
            left = int(res.get("retake_left") or 0)
        except (TypeError, ValueError):
            left = 0
        if left <= 0 or not res.get("best_score_policy"):
            return False
        if res.get("guessed"):
            return True
        return score is not None and score < self.retake_pass_score

    def process_exam(self, context: Any, course: Dict[str, Any], item: Dict[str, Any],
                     initial_reset: bool = False) -> Dict[str, Any]:
        """作答一场考试，满足条件时自动使用重考机会（取最高成绩时才重考）。"""
        self._prev_guesses.clear()
        try:
            res = self._run_attempt(context, course, item, reset=initial_reset)
            history: List[Dict[str, Any]] = [{
                "attempt": 1,
                "status": res.get("status"),
                "score": res.get("score"),
                "final_score": res.get("final_score"),
                "guessed": len(res.get("guessed") or []),
                "cover": res.get("cover"),
                "message": res.get("message", ""),
            }]
            tried = 0
            while tried < self.retake_max_times and self._should_auto_retake(res):
                tried += 1
                why = "本次有猜测题" if res.get("guessed") else "成绩低于及格线"
                logger.warning(
                    f"[考试] {res.get('course')} - {res.get('title')}: 本次成绩 {res.get('score')}，"
                    f"还有 {res.get('retake_left')} 次重考机会，页面明确取最高成绩（{why}），"
                    f"自动开始第 {tried} 次重考"
                )
                new_res = self._run_attempt(context, course, item, reset=True)
                history.append({
                    "attempt": 1 + tried,
                    "status": new_res.get("status"),
                    "score": new_res.get("score"),
                    "final_score": new_res.get("final_score"),
                    "guessed": len(new_res.get("guessed") or []),
                    "cover": new_res.get("cover"),
                    "message": new_res.get("message", ""),
                })
                if new_res.get("status") != "submitted":
                    res["retake_history"] = history
                    res["retake_error"] = new_res.get("message") or new_res.get("status")
                    logger.warning(f"[考试] 自动重考未成功提交: {res['retake_error']}")
                    break
                new_res["retake_history"] = history
                res = new_res
            res["retake_count"] = tried
            res.setdefault("retake_history", history)
            return res
        finally:
            self._prev_guesses.clear()


def _fetch_course_progress(session: Any, courses: List[Dict[str, Any]], timeout: float = 15.0) -> Dict[str, Dict[str, Any]]:
    """查询课程平台任务点进度（与课程卡片 stu-job-info 同源）。失败时返回空字典，不阻断考试流程。"""
    pairs = []
    for course in courses:
        clazz_id = str(course.get("clazzId", "") or "").strip()
        cpi = str(course.get("cpi", "") or "").strip()
        if clazz_id and cpi:
            pairs.append(f"{clazz_id}_{cpi}")
    if not pairs:
        return {}
    try:
        resp = session.get(
            "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/stu-job-info",
            params={"clazzPersonStr": ",".join(pairs)},
            headers={"Referer": "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction"},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        logger.warning(f"[考试] 查询课程平台任务点进度失败，跳过任务点前置校验: {type(e).__name__}")
        return {}
    result: Dict[str, Dict[str, Any]] = {}
    for row in data.get("jobArray", []) or []:
        try:
            result[str(row.get("clazzId", ""))] = {
                "jobCount": int(row.get("jobCount") or 0),
                "jobFinishCount": int(row.get("jobFinishCount") or 0),
            }
        except Exception:
            continue
    return result


def run_exams(session: Any, courses: List[Dict[str, Any]], exam_config: Optional[Dict[str, Any]] = None,
              bank_path: Optional[str] = None, tiku: Any = None) -> List[Dict[str, Any]]:
    """对给定课程执行在线考试（待做考试）。

    session: 已登录的 requests.Session（含 chaoxing cookies）
    返回每个考试的结果字典列表，列表查询失败的课程另附错误记录。
    """
    cfg = dict(exam_config or {})
    if not _as_bool(cfg.get("enabled", "true"), True):
        logger.info("[考试] 在线考试自动作答未启用（[exam] enabled=false）")
        return []
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        logger.error(f"[考试] 未安装 playwright，跳过在线考试: {e}。请执行 pip install -r requirements.txt 后运行 python -m playwright install chromium")
        raise
    if cv2 is None or np is None:
        logger.error("[考试] 缺少 opencv-python 或 numpy，跳过在线考试（请执行 pip install -r requirements.txt）")
        raise RuntimeError("缺少 opencv-python 或 numpy")
    if bank_path is None:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        raw_bank_dir = str(cfg.get("bank_dir", "") or "").strip()
        bank_rel = str(cfg.get("bank", "") or "").strip()
        if bank_rel and bank_rel.replace("\\", "/") != "data/exam_answers.json":
            bank_path = bank_rel if os.path.isabs(bank_rel) else os.path.join(root, bank_rel)
        else:
            resolved_dir = resolve_bank_dir(raw_bank_dir, project_root=root, prefer_existing_only=True)
            bank_path = os.path.join(resolved_dir, "exam_answers.json")
    if not os.path.isfile(bank_path):
        logger.error(f"[考试] 考试题库不存在: {bank_path}")
        raise FileNotFoundError(bank_path)
    try:
        bank = ExamBank(bank_path)
    except Exception as e:
        logger.error(f"[考试] 读取考试题库失败: {e}")
        raise
    cookies = cookies_from_session(session)
    if not cookies:
        logger.error("[考试] 会话中没有可用的超星 Cookie，无法自动考试")
        raise RuntimeError("考试会话不可用")
    automator = ExamAutomator(bank, cfg, tiku=tiku)
    results: List[Dict[str, Any]] = []
    discovery_errors = []
    progress_map = _fetch_course_progress(session, courses)
    headless = _as_bool(cfg.get("headless", "true"), True)
    with sync_playwright() as p:
        from api.browser_stealth import create_stealth_context
        automator._playwright = p
        browser = automator.launch(p, headless=headless)
        context = create_stealth_context(
            browser,
            cookies,
            headless=headless,
            grant_camera=False,
            timeout_ms=15000,
        )
        try:
            for course in courses:
                progress = progress_map.get(str(course.get("clazzId", ""))) or {}
                job_total = int(progress.get("jobCount") or 0)
                job_done = int(progress.get("jobFinishCount") or 0)
                if job_total > 0 and job_done < job_total:
                    # 平台任务点可能因专题阅读“次日更新”等存在延迟；这里只提醒，仍尝试进入考试，
                    # 让平台自己决定是否允许（若平台禁止，_enter_exam 会识别并记为 blocked）。
                    logger.warning(
                        f"[考试] 课程《{course.get('title', '')}》平台任务点 {job_done}/{job_total} 未满100%，"
                        "仍尝试进入考试（若平台限制将在进入时提示 blocked）"
                    )
                logger.info(f"[考试] 查询课程考试列表: {course.get('title', '')}")
                page = context.new_page()
                try:
                    items = automator.discover(page, course)
                except Exception as e:
                    logger.warning(f"[考试] 读取考试列表失败 {course.get('title', '')}: {e}")
                    discovery_errors.append({
                        "course": course.get("title", ""),
                        "course_id": str(course.get("courseId", "")),
                        "status": "error",
                        "message": "读取考试列表失败",
                    })
                    continue
                finally:
                    try:
                        page.close()
                    except Exception:
                        pass
                if not items:
                    logger.warning(f"[考试] 未发现考试或考试列表为空: {course.get('title', '')}")
                    continue
                pending = [it for it in items if is_pending_exam(it)]
                for it in items:
                    if it not in pending:
                        logger.info(f"[考试] 跳过已处理考试: {it.get('title', '')}（{it.get('status', '')}）")
                if not pending:
                    logger.info(f"[考试] 课程《{course.get('title', '')}》没有待做考试")
                    continue
                for it in pending:
                    if it.get("is_retest") and not automator.allow_retake:
                        logger.info(f"[考试] 跳过重考: {it.get('title', '')}（allow_retake=false）")
                        continue
                    res = automator.process_exam(context, course, it, initial_reset=bool(it.get("is_retest")))
                    results.append(res)
        finally:
            try:
                context.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass
            automator._playwright = None
    submitted = sum(1 for r in results if r.get("status") == "submitted")
    logger.info(f"[考试] 处理结束：提交 {submitted} 场，共处理 {len(results)} 场")
    for r in results:
        score = r.get("score")
        logger.info(
            f"[考试] 汇总: {r.get('course')} - {r.get('title')} | {r.get('status')}"
            + (f" | 成绩 {score}" if score is not None else "")
            + (f" | {r.get('message')}" if r.get("message") else "")
        )
    # 查询失败的课程不计入实际处理的考试场次。
    results.extend(discovery_errors)
    return results


def inspect_course_exams(
    session: Any,
    courses: List[Dict[str, Any]],
    exam_config: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    """查询指定课程列表的实时考试状态、已交卷成绩、剩余重考次数与最高分策略（零硬编码）。"""
    from playwright.sync_api import sync_playwright
    from api.browser_stealth import create_stealth_context

    cfg = dict(exam_config or {})
    cookies = cookies_from_session(session)
    if not cookies:
        return []
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    dummy_bank = ExamBank.__new__(ExamBank)
    dummy_bank.by_title = {}
    dummy_bank._keys = []
    automator = ExamAutomator(dummy_bank, cfg)
    summary: List[Dict[str, Any]] = []
    with sync_playwright() as p:
        browser = automator.launch(p, headless=True)
        context = create_stealth_context(browser, cookies, headless=True, grant_camera=False, timeout_ms=15000)
        try:
            for course in courses:
                pg = context.new_page()
                try:
                    items = automator.discover(pg, course)
                except Exception as exc:
                    summary.append({
                        "course": course.get("title", ""),
                        "course_id": str(course.get("courseId", "")),
                        "clazz_id": str(course.get("clazzId", "")),
                        "status": "error",
                        "message": str(exc),
                    })
                    continue
                finally:
                    try:
                        pg.close()
                    except Exception:
                        pass
                if not items:
                    summary.append({
                        "course": course.get("title", ""),
                        "course_id": str(course.get("courseId", "")),
                        "clazz_id": str(course.get("clazzId", "")),
                        "title": "",
                        "status": "无考试",
                    })
                    continue
                for it in items:
                    row: Dict[str, Any] = {
                        "course": course.get("title", ""),
                        "course_id": str(course.get("courseId", "")),
                        "clazz_id": str(course.get("clazzId", "")),
                        "cpi": str(course.get("cpi", "")),
                        "title": it.get("title", ""),
                        "status": it.get("status", ""),
                        "exam_id": str(it.get("exam_id", "")),
                        "answer_id": str(it.get("answer_id", "")),
                        "is_pending": is_pending_exam(it),
                        "score": None,
                        "final_score": None,
                        "retake_allowed": 0,
                        "retake_used": 0,
                        "retake_left": 0,
                        "best_score_policy": False,
                        "item": it,
                    }
                    if row["exam_id"] and row["answer_id"] and row["answer_id"] != "0":
                        try:
                            lu = EXAM_LOOK_URL.format(
                                course_id=row["course_id"],
                                clazz_id=row["clazz_id"],
                                exam_id=row["exam_id"],
                                answer_id=row["answer_id"],
                                cpi=row["cpi"],
                            )
                            lr = session.get(lu, timeout=20)
                            if lr.status_code == 200:
                                txt = re.sub(r"\s+", " ", BeautifulSoup(lr.text, "lxml").get_text(" ", strip=True))
                                m1 = re.search(r"本次成绩\s*([0-9]+(?:\.[0-9]+)?)\s*分", txt)
                                m2 = re.search(r"最终成绩\s*([0-9]+(?:\.[0-9]+)?)\s*分", txt)
                                row["score"] = m1.group(1) if m1 else None
                                row["final_score"] = m2.group(1) if m2 else None
                                row.update(parse_retake_info(txt + "\n" + lr.text))
                        except Exception:
                            pass
                    summary.append(row)
        finally:
            try:
                context.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass
    return summary


def run_single_course_exam(
    session: Any,
    course: Dict[str, Any],
    *,
    action: str = "pending",
    exam_config: Optional[Dict[str, Any]] = None,
    bank_path: Optional[str] = None,
    tiku: Any = None,
    force_submit: bool = False,
) -> Dict[str, Any]:
    """针对单门课程执行智能重考 (retake)、续考 (resume)、待做考试 (pending) 或查卷收割 (harvest)。

    彻底取代硬编码账号/answer_id 的外部脚本 _exam_action.py。
    """
    from playwright.sync_api import sync_playwright
    from api.browser_stealth import create_stealth_context

    act = str(action or "pending").strip().lower()
    cfg = dict(exam_config or {})
    if force_submit:
        cfg["pause_on_low_cover"] = False
        cfg["auto_submit"] = True
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    raw_bank_dir = str(cfg.get("bank_dir", "") or "").strip()
    resolved_dir = resolve_bank_dir(raw_bank_dir, project_root=root, prefer_existing_only=(act != "harvest"))

    inspected = inspect_course_exams(session, [course], cfg)
    valid_rows = [r for r in inspected if r.get("exam_id")]
    if not valid_rows:
        return {
            "course": course.get("title", ""),
            "status": "no_exam",
            "message": "该课程未发现可用考试",
        }
    # 按动作从多场考试中精准挑选目标场次（避免硬取 valid_rows[0] 遗漏期末考/待重考场次）
    if act == "retake":
        target_row = next(
            (r for r in valid_rows if int(r.get("retake_left") or 0) > 0 and r.get("best_score_policy")),
            valid_rows[0],
        )
    elif act == "resume":
        target_row = next(
            (
                r for r in valid_rows
                if r.get("is_pending")
                or any(k in str(r.get("status", "")) for k in ("进行中", "考试中", "待提交", "未提交", "待做", "待重考"))
            ),
            valid_rows[0],
        )
    elif act == "pending":
        target_row = next((r for r in valid_rows if r.get("is_pending")), valid_rows[0])
    else:
        target_row = valid_rows[0]

    # 仅收割已交卷查卷页答案入本地主库
    if act == "harvest":
        harvested_total = 0
        store = BankStore(resolved_dir, project_root=root)
        for row in valid_rows:
            if row.get("exam_id") and row.get("answer_id") and row["answer_id"] != "0":
                lu = EXAM_LOOK_URL.format(
                    course_id=row["course_id"],
                    clazz_id=row["clazz_id"],
                    exam_id=row["exam_id"],
                    answer_id=row["answer_id"],
                    cpi=row["cpi"],
                )
                try:
                    lr = session.get(lu, timeout=20)
                    if lr.status_code == 200:
                        detail_html = lr.text
                        if "questionLi" not in detail_html:
                            detail_url = extract_exam_detail_url(lr.text)
                            if detail_url:
                                dr = session.get(detail_url, headers={"Referer": lu}, timeout=25)
                                if dr.status_code == 200:
                                    detail_html = dr.text
                        harvested_total += store.harvest_exam_look_html(detail_html)
                except Exception as exc:
                    logger.warning("[题库沉淀] 拉取查卷页失败: {}", exc)
        return {
            "course": course.get("title", ""),
            "status": "harvested",
            "harvested_count": harvested_total,
            "score": target_row.get("score"),
            "final_score": target_row.get("final_score"),
            "message": f"从查卷页自动收割 {harvested_total} 道新题写入本地主库",
        }

    if cv2 is None or np is None:
        return {"course": course.get("title", ""), "status": "error", "message": "缺少 opencv-python 或 numpy"}

    cookies = cookies_from_session(session)
    if not cookies:
        return {"course": course.get("title", ""), "status": "error", "message": "考试会话无可用 Cookie"}

    if act == "retake":
        if not (int(target_row.get("retake_left") or 0) > 0 and target_row.get("best_score_policy")):
            return {
                "course": course.get("title", ""),
                "title": target_row.get("title", ""),
                "status": "blocked",
                "score": target_row.get("score"),
                "retake_left": target_row.get("retake_left", 0),
                "best_score_policy": target_row.get("best_score_policy", False),
                "message": (
                    f"不满足安全重考条件：剩余重考={target_row.get('retake_left', 0)}，"
                    f"取最高分策略={target_row.get('best_score_policy', False)}"
                ),
            }
        cfg["allow_retake"] = True
        cfg["auto_retake"] = False
        cfg["retake_max_times"] = 0

    if bank_path is None:
        bank_rel = str(cfg.get("bank", "") or "").strip()
        if bank_rel and bank_rel.replace("\\", "/") != "data/exam_answers.json":
            bank_path = bank_rel if os.path.isabs(bank_rel) else os.path.join(root, bank_rel)
        else:
            bank_path = os.path.join(resolved_dir, "exam_answers.json")
    bank = ExamBank(bank_path)
    automator = ExamAutomator(bank, cfg, tiku=tiku)
    headless = _as_bool(cfg.get("headless", "true"), True)

    with sync_playwright() as p:
        automator._playwright = p
        browser = automator.launch(p, headless=headless)
        context = create_stealth_context(
            browser,
            cookies,
            headless=headless,
            grant_camera=bool((not headless) and automator.face_auto_capture),
            timeout_ms=15000,
        )
        try:
            item = dict(target_row.get("item") or {})
            item.setdefault("exam_id", target_row["exam_id"])
            item.setdefault("course_id", target_row["course_id"])
            item.setdefault("title", target_row.get("title") or course.get("title", ""))
            if act == "retake":
                return automator.process_exam(context, course, item, initial_reset=True)
            if act == "resume":
                return automator.process_exam(context, course, item, initial_reset=False)
            if not target_row.get("is_pending"):
                return {
                    "course": course.get("title", ""),
                    "title": target_row.get("title", ""),
                    "status": "skipped",
                    "score": target_row.get("score"),
                    "final_score": target_row.get("final_score"),
                    "retake_left": target_row.get("retake_left", 0),
                    "message": f"当前考试状态为「{target_row.get('status')}」，无待做场次（如需重考请选 retake）",
                }
            return automator.process_exam(context, course, item, initial_reset=bool(item.get("is_retest")))
        finally:
            try:
                context.close()
            except Exception:
                pass
            try:
                browser.close()
            except Exception:
                pass
            automator._playwright = None
