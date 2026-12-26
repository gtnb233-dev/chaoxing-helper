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
from typing import Any, Dict, List, Optional, Tuple

from bs4 import BeautifulSoup
from loguru import logger

try:
    import cv2
    import numpy as np
except Exception:  # pragma: no cover - 运行时给出可读提示
    cv2 = None
    np = None


UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/118.0 Safari/537.36"
)
EXAM_NOTES_URL = (
    "https://mooc1.chaoxing.com/exam-ans/exam/test/examcode/examnotes"
    "?courseId={course_id}&classId={clazz_id}&examId={exam_id}&cpi={cpi}"
)
COURSE_MIDDLE_URL = (
    "https://mooc1.chaoxing.com/visit/stucoursemiddle"
    "?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}&ismooc2=1&v=2"
)
_PUNCT_RE = re.compile(r"[\s\u3000，。、！？；：,.!?;:()（）\[\]【】\"“”‘’'\-_/\\|<>《》]+")
_OPTION_MIN_RATIO = 0.72


def normalize_stem(text: Any) -> str:
    """题干规范化：与 api.local_tiku.normalize_title 保持一致。"""
    text = str(text or "")
    # 只去掉“题号+分隔符”形式的前缀；不能把 “2020年…” 这类年份开头的题干数字一起删掉
    text = re.sub(r"^\s*\d+\s*[.、．)）]\s*", "", text)
    text = re.sub(r"^【[^】]{1,10}】", "", text)
    text = re.sub(r"（\d+(?:\.\d+)?分）$", "", text)
    return _PUNCT_RE.sub("", text).lower()


def normalize_option(text: Any) -> str:
    """选项文本规范化：只去标点和空白，不去前导数字（如 50/60/70/80）。"""
    return _PUNCT_RE.sub("", str(text or "")).lower()


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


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


def parse_go_test_args(onclick: Any) -> List[str]:
    """解析 goTest('courseId',examId,answerId,endTime,paperId,isRetest,enc,status)。"""
    m = re.search(r"goTest\((.*?)\)\s*;?\s*$", str(onclick or ""), re.S)
    if not m:
        return []
    raw = m.group(1)
    try:
        return next(csv.reader([raw], quotechar="'", skipinitialspace=True))
    except Exception:
        return [x.strip().strip("'") for x in raw.split(",")]


def parse_exam_list_html(html: str) -> List[Dict[str, Any]]:
    soup = BeautifulSoup(html, "html.parser")
    items: List[Dict[str, Any]] = []
    for node in soup.select('.bottomList [onclick^="goTest"]'):
        onclick = node.get("onclick", "")
        parent_li = node.find_parent("li")
        title_el = node.select_one("p.overHidden2") or (parent_li.select_one("p.overHidden2") if parent_li else None)
        status_el = node.select_one("p.status") or (parent_li.select_one("p.status") if parent_li else None)
        item: Dict[str, Any] = {
            "title": title_el.get_text(" ", strip=True) if title_el else "",
            "status": status_el.get_text(" ", strip=True) if status_el else "",
            "onclick": onclick,
            "args": parse_go_test_args(onclick),
        }
        args = item["args"]
        if len(args) >= 7:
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
    if any(k in status for k in ("已完成", "已批阅", "已批改", "已结束", "已交卷")):
        return False
    if str(item.get("is_retest", "")).lower() == "true":
        return False
    return any(k in status for k in ("待做", "未完成", "未开始", "进行中")) or status == ""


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
        with open(path, "r", encoding="utf-8") as f:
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
    def __init__(self, bank: ExamBank, config: Optional[Dict[str, Any]] = None):
        self.bank = bank
        self.config = dict(config or {})
        self.min_cover = float(self.config.get("min_cover_rate", 1.0) or 1.0)
        self.auto_submit = _as_bool(self.config.get("auto_submit", "true"), True)
        self.allow_retake = _as_bool(self.config.get("allow_retake", "false"), False)
        self.ncc_threshold = float(self.config.get("captcha_ncc_threshold", 0.75) or 0.75)
        self.captcha_attempts = int(self.config.get("captcha_max_attempts", 9) or 9)

    # ---------- 浏览器 / 验证码 ----------
    def launch(self, playwright: Any) -> Any:
        headless = _as_bool(self.config.get("headless", "true"), True)
        channel = str(self.config.get("browser_channel", "chrome") or "").strip()
        tries = []
        if channel and channel.lower() != "auto":
            tries.append(channel)
        tries.append(None)
        errors = []
        for ch in tries:
            try:
                kwargs: Dict[str, Any] = {"headless": headless, "args": ["--no-sandbox"]}
                if ch:
                    kwargs["channel"] = ch
                return playwright.chromium.launch(**kwargs)
            except Exception as e:
                errors.append(f"{ch or 'chromium'}: {e}")
        raise RuntimeError(
            "浏览器启动失败: " + " | ".join(errors) +
            "；请先执行 python -m playwright install chromium（有 Chrome 时会自动使用 Chrome）"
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

    def _solve_captcha(self, page: Any) -> Tuple[Optional[int], Optional[Tuple[Any, ...]]]:
        try:
            if not page.locator("#cx_imgBg").count():
                return None, None
            bg = page.locator("#cx_imgBg").evaluate("(e) => getComputedStyle(e).backgroundImage")
            urls = re.findall(r"url\([\"']?(.*?)[\"']?\)", bg or "")
            small = page.locator("#cx_imgBg .cx_imgBtn img").get_attribute("src")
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
            info = (int(bt[1]), round(ncc, 3), round(bt[0], 3), int(xt0), int(x0), int(y0), w, h)
            return int(bt[1]), info
        except Exception as e:
            logger.debug(f"[考试] 计算滑块位置失败: {e}")
            return None, None

    @staticmethod
    def _img_left(page: Any) -> float:
        s = page.locator(".cx_imgBtn").get_attribute("style") or ""
        m = re.search(r"left:\s*(-?[0-9.]+)px", s)
        return float(m.group(1)) if m else 0.0

    def _drag_to(self, page: Any, target: int) -> None:
        box = page.locator(".cx_rightBtn").bounding_box()
        if not box:
            raise RuntimeError("slider not found")
        sx = box["x"] + box["width"] / 2
        sy = box["y"] + box["height"] / 2
        page.mouse.move(sx, sy)
        page.wait_for_timeout(150)
        page.mouse.down()
        guess = target + 7
        steps = 36
        for i in range(1, steps + 1):
            t = i / steps
            ease = t * t * (3 - 2 * t)
            page.mouse.move(sx + guess * ease, sy + random.uniform(-1, 1))
            page.wait_for_timeout(random.randint(9, 22))
        page.wait_for_timeout(120)
        cur = self._img_left(page)
        for _ in range(4):
            diff = target - cur
            if abs(diff) < 1.0:
                break
            page.mouse.move(sx + guess + diff, sy)
            page.wait_for_timeout(120)
            guess += diff
            cur = self._img_left(page)
        page.wait_for_timeout(200)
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

    def _enter_exam(self, page: Any, url: str) -> Tuple[bool, str]:
        self._begin_exam(page, url)
        for attempt in range(1, self.captcha_attempts + 1):
            if "reVersionTestStartNew" in page.url:
                page.wait_for_timeout(1500)
                self._dismiss_continue(page)
                return True, ""
            if self._dismiss_continue(page) and "reVersionTestStartNew" in page.url:
                page.wait_for_timeout(1200)
                return True, ""
            body = self._body_text(page)
            if "任务点未完成" in body or "任务点未完成100%" in body:
                return False, "章节任务点未完成100%，不能参加考试"
            if "失败过多" in body:
                logger.info("[考试] 验证码失败次数过多，重新打开考试入口")
                self._begin_exam(page, url)
                continue
            try:
                target, info = self._solve_captcha(page)
            except Exception as e:
                logger.debug(f"[考试] 滑块识别异常: {e}")
                target, info = None, None
            logger.info(f"[考试] 滑块识别 attempt {attempt}: info={info} target={target}")
            if target is None or info is None or info[1] < self.ncc_threshold:
                self._refresh_captcha(page, url)
                continue
            try:
                self._drag_to(page, int(target))
            except Exception as e:
                logger.info(f"[考试] 拖动滑块失败: {e}")
                self._refresh_captcha(page, url)
                continue
            try:
                page.wait_for_url("**/reVersionTestStartNew**", timeout=8000)
            except Exception:
                pass
            if "reVersionTestStartNew" in page.url:
                page.wait_for_timeout(1500)
                self._dismiss_continue(page)
                return True, ""
            body = self._body_text(page)
            if "任务点未完成" in body:
                return False, "章节任务点未完成100%，不能参加考试"
            captcha_text = ""
            try:
                if page.locator("#captcha").count():
                    captcha_text = page.locator("#captcha").inner_text()[:120].replace("\n", " | ")
            except Exception:
                pass
            logger.info(f"[考试] 滑块未通过 attempt {attempt}: {captcha_text}")
            page.wait_for_timeout(700)
            self._refresh_captcha(page, url)
        return False, "进入考试失败（验证码未通过）"

    # ---------- 考试列表 / 答题 ----------
    def discover(self, page: Any, course: Dict[str, Any]) -> List[Dict[str, Any]]:
        cid = str(course.get("courseId", ""))
        clazz = str(course.get("clazzId", ""))
        cpi = str(course.get("cpi", ""))
        url = COURSE_MIDDLE_URL.format(course_id=cid, clazz_id=clazz, cpi=cpi)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(1800)
        try:
            page.get_by_text("考试", exact=True).first.click(timeout=5000)
        except Exception as e:
            logger.debug(f"[考试] 点击“考试”入口失败: {e}")
        page.wait_for_timeout(3500)
        src = page.get_attribute("#frame_content-ks", "src")
        if not src:
            page.wait_for_timeout(2000)
            src = page.get_attribute("#frame_content-ks", "src")
        if not src:
            return []
        page.goto(src, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2000)
        items = parse_exam_list_html(page.content())
        for it in items:
            it.setdefault("course_id", cid)
        return items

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
                return False, f"第 {i + 1} 题（qid={qid}）缺少答案计划"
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
                    page.wait_for_timeout(380)
                page.wait_for_timeout(150)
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
        page.wait_for_timeout(5000)
        url = page.url
        txt = self._body_text(page)
        m = re.search(r"本次成绩\s*([0-9]+(?:\.[0-9]+)?)\s*分", txt)
        m2 = re.search(r"最终成绩\s*([0-9]+(?:\.[0-9]+)?)\s*分", txt)
        ok = ("/exam/test/look" in url) or ("交卷成功" in txt)
        return {
            "status": "submitted" if ok else "unknown",
            "confirmed": confirmed,
            "score": m.group(1) if m else None,
            "final_score": m2.group(1) if m2 else None,
            "url": url,
            "text": txt[:300],
        }

    def process_exam(self, context: Any, course: Dict[str, Any], item: Dict[str, Any]) -> Dict[str, Any]:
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
        try:
            cid = str(course.get("courseId", "") or item.get("course_id", ""))
            clazz = str(course.get("clazzId", ""))
            cpi = str(course.get("cpi", ""))
            exam_id = str(item.get("exam_id", ""))
            url = EXAM_NOTES_URL.format(course_id=cid, clazz_id=clazz, exam_id=exam_id, cpi=cpi)
            logger.info(f"[考试] 进入考试: {course.get('title', '')} - {title}")
            entered, reason = self._enter_exam(page, url)
            if not entered:
                res["status"] = "blocked"
                res["message"] = reason
                logger.warning(f"[考试] 无法进入 {title}: {reason}")
                return res
            page.wait_for_timeout(2000)
            self._dismiss_continue(page)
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
                pass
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
            missing = []
            for q in questions:
                m = self.bank.match_question(q)
                if m and m.get("labels"):
                    plans[q["qid"]] = m["labels"]
                else:
                    missing.append({"num": q.get("num"), "type": q.get("type"), "stem": q.get("stem", "")[:80]})
            total = len(questions)
            cover = len(plans) / total if total else 0.0
            logger.info(f"[考试] {title}: 题库覆盖 {len(plans)}/{total} ({cover * 100:.1f}%)")
            if missing or cover < self.min_cover:
                res["status"] = "skipped"
                res["message"] = f"题库覆盖 {len(plans)}/{total}，低于要求 {self.min_cover:.0%}，未作答、未交卷"
                res["missing"] = missing
                logger.warning(f"[考试] {title}: {res['message']}")
                for m in missing[:20]:
                    logger.warning(f"[考试] 未覆盖题目 第{m['num']}题 [{m['type']}] {m['stem']}")
                return res
            ok, msg = self._answer_preview(page, plans, questions)
            if not ok:
                res["message"] = msg
                logger.warning(f"[考试] {title}: 作答失败: {msg}")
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


def run_exams(session: Any, courses: List[Dict[str, Any]], exam_config: Optional[Dict[str, Any]] = None,
              bank_path: Optional[str] = None) -> List[Dict[str, Any]]:
    """对给定课程执行在线考试（待做考试）。

    session: 已登录的 requests.Session（含 chaoxing cookies）
    返回每个考试的结果字典列表。
    """
    cfg = dict(exam_config or {})
    if not _as_bool(cfg.get("enabled", "true"), True):
        logger.info("[考试] 在线考试自动作答未启用（[exam] enabled=false）")
        return []
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        logger.error(f"[考试] 未安装 playwright，跳过在线考试: {e}。请执行 pip install -r requirements.txt 后运行 python -m playwright install chromium")
        return []
    if cv2 is None or np is None:
        logger.error("[考试] 缺少 opencv-python 或 numpy，跳过在线考试（请执行 pip install -r requirements.txt）")
        return []
    if bank_path is None:
        bank_rel = str(cfg.get("bank", "") or "data/exam_answers.json").strip()
        if not os.path.isabs(bank_rel):
            bank_rel = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), bank_rel)
        bank_path = bank_rel
    if not os.path.isfile(bank_path):
        logger.error(f"[考试] 考试题库不存在: {bank_path}")
        return []
    try:
        bank = ExamBank(bank_path)
    except Exception as e:
        logger.error(f"[考试] 读取考试题库失败: {e}")
        return []
    cookies = cookies_from_session(session)
    if not cookies:
        logger.error("[考试] 会话中没有可用的超星 Cookie，无法自动考试")
        return []
    automator = ExamAutomator(bank, cfg)
    results: List[Dict[str, Any]] = []
    with sync_playwright() as p:
        browser = automator.launch(p)
        context = browser.new_context(user_agent=UA, viewport={"width": 1500, "height": 1000})
        context.set_default_timeout(15000)
        context.add_cookies(cookies)
        try:
            for course in courses:
                logger.info(f"[考试] 查询课程考试列表: {course.get('title', '')}")
                page = context.new_page()
                try:
                    items = automator.discover(page, course)
                except Exception as e:
                    logger.warning(f"[考试] 读取考试列表失败 {course.get('title', '')}: {e}")
                    items = []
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
                    res = automator.process_exam(context, course, it)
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
    submitted = sum(1 for r in results if r.get("status") == "submitted")
    logger.info(f"[考试] 处理结束：提交 {submitted} 场，共处理 {len(results)} 场")
    for r in results:
        score = r.get("score")
        logger.info(
            f"[考试] 汇总: {r.get('course')} - {r.get('title')} | {r.get('status')}"
            + (f" | 成绩 {score}" if score is not None else "")
            + (f" | {r.get('message')}" if r.get("message") else "")
        )
    return results
