# -*- coding: utf-8 -*-
"""视频弹题（视频播放中间弹出的测验）自动作答模块。

流程:
1. GET https://mooc1.chaoxing.com/mooc-ans/richvideo/initdatawithviewerV2
   读取该视频的互动事件, 提取 style 为 QUIZ / InteractiveQuiz 的题目;
2. 答案来源优先级: 本地题库 answers.json -> 外部题库(self.tiku) -> 枚举选项校验;
3. GET https://mooc1.chaoxing.com/mooc-ans/question/quiz-validation 校验,
   isRight=true 即作答正确。视频开始时先全部作答一遍, 播放到题目 startTime 时再复核一遍。
"""
import itertools
import json
import os
import random
import re
import threading

from loguru import logger

from api.bank_store import BankStore, normalize_question_key, resolve_bank_dir
from api.config import GlobalConst as gc
from api.scheduler import wait_or_cancel

QUIZ_DATA_URL = "https://mooc1.chaoxing.com/mooc-ans/richvideo/initdatawithviewerV2"
QUIZ_VALIDATION_URL = "https://mooc1.chaoxing.com/mooc-ans/question/quiz-validation"

_BANK_CACHE = {}
_BANK_CACHE_LOCK = threading.Lock()


def normalize_stem(text):
    return normalize_question_key(text)


def _resolve_video_bank_path(path=None, bank_dir=""):
    if path:
        return path
    env_bank = str(os.environ.get("CX_ANSWER_BANK", "") or "").strip()
    if env_bank:
        return env_bank
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    resolved_dir = resolve_bank_dir(str(bank_dir or ""), project_root=root, prefer_existing_only=True)
    return os.path.join(resolved_dir, "answers.json")


def _get_cached_bank(path=None, bank_dir=""):
    resolved = _resolve_video_bank_path(path=path, bank_dir=bank_dir)
    norm_path = os.path.normcase(os.path.abspath(resolved))
    try:
        st = os.stat(resolved)
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None
    with _BANK_CACHE_LOCK:
        cached = _BANK_CACHE.get(norm_path)
        if cached and cached[0] == sig:
            return cached[1]
        bank = AnswerBank(resolved)
        _BANK_CACHE[norm_path] = (sig, bank)
        return bank


class AnswerBank:
    """本地题库: answers.json 中 questions 字段为 {题干: 答案}, 答案形如 'A' 或 'A,B'."""

    def __init__(self, path=None):
        self.path = path or _resolve_video_bank_path()
        self._entries = {}
        self._load()

    def _load(self):
        if not os.path.exists(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            logger.warning("读取本地题库失败 {}: {}", self.path, exc)
            return
        items = {}
        if isinstance(data, dict):
            q = data.get("questions", data)
            if isinstance(q, dict):
                for title, ans in q.items():
                    if isinstance(ans, dict):
                        ans = ans.get("answer", "")
                    items[title] = ans
            elif isinstance(q, list):
                for row in q:
                    if isinstance(row, dict) and row.get("title"):
                        items[row["title"]] = row.get("answer", "")
        elif isinstance(data, list):
            for row in data:
                if isinstance(row, dict) and row.get("title"):
                    items[row["title"]] = row.get("answer", "")
        for title, ans in items.items():
            self._entries[normalize_stem(title)] = ans
        logger.debug("本地题库已加载: {} 条 ({})", len(self._entries), self.path)

    def lookup(self, stem):
        return self._entries.get(normalize_stem(stem))


def _get_letters(question):
    opts = question.get("options") or []
    letters, descriptions = [], {}
    for i, o in enumerate(opts):
        if not isinstance(o, dict):
            continue
        name = str(o.get("name") or chr(ord("A") + i)).strip().upper()
        letters.append(name)
        descriptions[name] = str(o.get("description", "")).strip()
    return letters, descriptions


def _candidate_answers(letters, qtype):
    if not letters:
        return []
    qtype = str(qtype or "")
    if "多选" in qtype:
        ordered = []
        # 多选题通常至少 2 个正确选项，优先枚举 2 项及以上组合，最后补单项兜底
        for size in range(2, len(letters) + 1):
            for combo in itertools.combinations(letters, size):
                ordered.append(",".join(combo))
        for letter in letters:
            ordered.append(letter)
        return ordered
    # 判断题 / 单选题 / 未知: 先逐项
    return list(letters)


def _map_qtype(qtype, option_count):
    qtype = str(qtype or "")
    if "判断" in qtype:
        return "judgement"
    if "多选" in qtype:
        return "multiple"
    if "填空" in qtype:
        return "completion"
    return "single"


class VideoQuizSolver:
    """单个视频任务的弹题处理."""

    def __init__(self, chaoxing, session, course, job):
        self.cx = chaoxing
        self.session = session
        self.course = course
        self.job = job
        self.quizzes = []
        self.answers = {}
        self.rechecked = set()
        self._bank = None

    def _resolve_cx_bank_dir(self):
        if self.cx is not None:
            kw = getattr(self.cx, "kwargs", None)
            if isinstance(kw, dict) and str(kw.get("bank_dir") or "").strip():
                return str(kw.get("bank_dir")).strip()
            tiku = getattr(self.cx, "tiku", None)
            if tiku is not None:
                if str(getattr(tiku, "bank_dir", "") or "").strip():
                    return str(getattr(tiku, "bank_dir")).strip()
                for sub in (getattr(tiku, "providers", None) or []):
                    if str(getattr(sub, "bank_dir", "") or "").strip():
                        return str(getattr(sub, "bank_dir")).strip()
        return str(os.environ.get("CHAOXING_BANK_DIR", "") or "").strip()

    @property
    def bank(self):
        if self._bank is None:
            self._bank = _get_cached_bank(bank_dir=self._resolve_cx_bank_dir())
        return self._bank

    # ---------- 拉取 ----------
    def _fetch(self):
        mid = self.job.get("mid") or ""
        if not mid:
            m = re.search(r"mid_([0-9a-zA-Z]+)", str(self.job.get("otherinfo", "")))
            if m:
                mid = m.group(1)
        if not mid:
            return []
        params = {
            "mid": mid,
            "classid": self.course["clazzId"],
            "courseid": self.course["courseId"],
        }
        if self.course.get("cpi"):
            params["cpi"] = self.course["cpi"]
        try:
            resp = self.session.get(QUIZ_DATA_URL, params=params, headers=gc.VIDEO_HEADERS, timeout=10)
            if resp.status_code != 200:
                logger.warning("获取视频弹题数据失败: HTTP {}", resp.status_code)
                return []
            data = resp.json()
        except Exception as exc:
            logger.warning("获取视频弹题数据异常: {}", exc)
            return []
        events = data if isinstance(data, list) else (data.get("adatas") or data.get("data") or []) if isinstance(data, dict) else []
        quizzes = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            style = str(ev.get("style") or "").upper()
            for d in ev.get("datas") or []:
                if not isinstance(d, dict):
                    continue
                if style in ("QUIZ", "INTERACTIVEQUIZ") or (d.get("options") and d.get("questionType")):
                    quizzes.append(d)
        return quizzes

    # ---------- 校验 ----------
    def _validate(self, quiz, answer_content):
        params = {
            "classid": self.course["clazzId"],
            "cpi": self.course.get("cpi", ""),
            "objectid": self.job.get("objectid", ""),
            "eventid": quiz.get("resourceId"),
            "memberinfo": quiz.get("memberinfo", ""),
            "answerContent": answer_content,
        }
        headers = {"Referer": "https://mooc1.chaoxing.com/mooc-ans/knowledge/cards"}
        try:
            resp = self.session.get(QUIZ_VALIDATION_URL, params=params, headers=headers, timeout=10)
            if resp.status_code != 200:
                logger.warning("提交弹题答案失败: HTTP {} {}", resp.status_code, resp.text[:120])
                return None
            return resp.json()
        except Exception as exc:
            logger.warning("提交弹题答案异常: {}", exc)
            return None

    def _is_right(self, verdict):
        return bool(isinstance(verdict, dict) and verdict.get("isRight") is True)

    # ---------- 作答 ----------
    def _solve_text(self, raw, letters, descriptions):
        """把题库返回的答案文本映射成选项字母."""
        if raw is None:
            return None
        if isinstance(raw, (list, tuple)):
            raw = ",".join(str(x) for x in raw)
        text = str(raw).strip()
        if not text:
            return None
        letter_set = set(letters)
        if re.fullmatch(r"[A-Za-z\s,，、;；/|]+", text):
            chosen = []
            for t in re.findall(r"[A-Za-z]", text):
                u = t.upper()
                if u in letter_set and u not in chosen:
                    chosen.append(u)
            if chosen:
                return ",".join(sorted(chosen))
        parts = [p.strip() for p in re.split(r"[,，;；\n]+", text) if p.strip()]
        chosen = []
        for p in parts:
            pn = normalize_stem(p)
            hit = None
            for l in letters:
                if normalize_stem(descriptions.get(l, "")) == pn:
                    hit = l
                    break
            if hit is None:
                for l in letters:
                    dn = normalize_stem(descriptions.get(l, ""))
                    if dn and (pn in dn or dn in pn):
                        hit = l
                        break
            if hit and hit not in chosen:
                chosen.append(hit)
        if chosen:
            return ",".join(sorted(chosen))
        return None

    def _try(self, quiz, letters, descriptions, answer_content):
        verdict = self._validate(quiz, answer_content)
        return self._is_right(verdict), verdict

    def _solve(self, quiz):
        rid = quiz.get("resourceId")
        stem = str(quiz.get("description") or quiz.get("title") or "").strip()
        qtype = str(quiz.get("questionType") or "")
        letters, descriptions = _get_letters(quiz)
        if not letters:
            logger.warning("视频弹题无选项, 跳过: {}", stem[:60])
            return False
        tried = []
        chosen = None
        # 1) 本地题库
        bank_raw = self.bank.lookup(stem)
        if bank_raw is not None:
            ans = self._solve_text(bank_raw, letters, descriptions)
            if ans:
                tried.append(ans)
                ok, verdict = self._try(quiz, letters, descriptions, ans)
                if ok:
                    chosen = ans
                    logger.info("视频弹题[本地题库]作答正确: {} -> {}", stem[:50], ans)
                else:
                    logger.warning("本地题库答案未通过, 将尝试其它答案: {} -> {} ({})", stem[:50], ans, verdict)
        # 2) 外部题库
        tiku = getattr(self.cx, "tiku", None) if self.cx is not None else None
        if not chosen and tiku is not None and not getattr(tiku, "DISABLE", False):
            try:
                options_text = "\n".join(f"{l}{descriptions.get(l, '')}" for l in letters)
                q_info = {"title": stem, "type": _map_qtype(qtype, len(letters)), "options": options_text}
                res = tiku.query(q_info)
                ans = self._solve_text(res, letters, descriptions)
                if ans and ans not in tried:
                    tried.append(ans)
                    ok, verdict = self._try(quiz, letters, descriptions, ans)
                    if ok:
                        chosen = ans
                        logger.info("视频弹题[外部题库]作答正确: {} -> {}", stem[:50], ans)
                    else:
                        logger.warning("外部题库答案未通过: {} -> {} ({})", stem[:50], ans, verdict)
            except Exception as exc:
                logger.debug("外部题库查询失败: {}", exc)
        # 3) 枚举选项
        enumerated = False
        if not chosen:
            for cand in _candidate_answers(letters, qtype):
                if cand in tried:
                    continue
                tried.append(cand)
                ok, verdict = self._try(quiz, letters, descriptions, cand)
                if ok:
                    chosen = cand
                    enumerated = True
                    logger.info("视频弹题[枚举]作答正确: {} -> {}", stem[:50], cand)
                    break
                wait_or_cancel(0.2)
        if chosen:
            self.answers[rid] = chosen
            # 自动沉淀：服务端校验确认正确的弹题回写本地题库（含外部/枚举新题）
            if enumerated or bank_raw is None:
                try:
                    self._persist_video_answer(stem, chosen, descriptions, qtype)
                except Exception as exc:
                    logger.debug("视频弹题自动沉淀跳过: {}", exc)
            return True
        logger.warning("视频弹题作答失败: {} (已尝试: {})", stem[:60], tried)
        return False

    def _persist_video_answer(self, stem, chosen, descriptions, qtype):
        if not stem or not chosen:
            return
        # 更新内存缓存，同进程后续无需重复枚举
        self.bank._entries[normalize_stem(stem)] = chosen
        # 尊重 auto_harvest_bank 配置开关（未配置 cx 时默认允许独立沉淀）
        if self.cx is not None:
            kw = getattr(self.cx, "kwargs", None)
            if isinstance(kw, dict) and "auto_harvest_bank" in kw and not kw.get("auto_harvest_bank"):
                return
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        raw_dir = self._resolve_cx_bank_dir()
        resolved_dir = resolve_bank_dir(raw_dir, project_root=root, prefer_existing_only=False)
        store = BankStore(resolved_dir, project_root=root)
        store.upsert_video_answer(stem, chosen)
        # 若有选项原文，也一并晋升到考试主库（抗乱序），绝不写向项目根目录
        chosen_letters = [c.strip().upper() for c in str(chosen).split(",") if c.strip()]
        ans_texts = [descriptions.get(l, "").strip() for l in chosen_letters if descriptions.get(l, "").strip()]
        if ans_texts:
            store.upsert_exam_entries(
                [{"stem": stem, "type": qtype or "", "answer_texts": ans_texts}],
                overwrite=False,
                refresh_exports=False,
            )

    # ---------- 对外接口 ----------
    def prepare(self, solve_immediately: bool = False):
        """默认仅拉取弹题元数据，不在视频第 0 秒提前提交，避免“未播先答”风控特征。"""
        self.quizzes = self._fetch()
        if not self.quizzes:
            return
        logger.info("检测到视频弹题 {} 道 ({})", len(self.quizzes), self.job.get("name"))
        if solve_immediately:
            for q in self.quizzes:
                self._solve(q)
            return
        for q in self.quizzes:
            try:
                start = float(q.get("startTime") or 0)
            except (TypeError, ValueError):
                start = 0.0
            if start <= 0:
                self._solve(q)

    def check_due(self, play_time):
        if not self.quizzes:
            return
        for q in self.quizzes:
            rid = q.get("resourceId")
            if rid in self.rechecked:
                continue
            try:
                start = float(q.get("startTime") or 0)
            except (TypeError, ValueError):
                start = 0.0
            if play_time + 2 < start:
                continue
            ans = self.answers.get(rid)
            if not ans:
                wait_or_cancel(random.uniform(2.0, 4.5))
                self._solve(q)
                ans = self.answers.get(rid)
                if ans:
                    logger.info("播放至弹题时间点 {:.0f}s, 已提交作答 {}: 题干: {}", start, ans,
                                str(q.get("description", ""))[:40])
            else:
                logger.info("播放至弹题时间点 {:.0f}s, 该弹题已完成作答 {}: 题干: {}", start, ans,
                            str(q.get("description", ""))[:40])
            self.rechecked.add(rid)
