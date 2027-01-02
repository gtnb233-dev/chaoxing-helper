# -*- coding: utf-8 -*-
"""纯本地离线题库与答案校验模块（单一核心栈，直连 E:\\Project\\chaoxing-bank-local）。

支持三库互通只读查询：
1. quiz_answers.json  —— 章节测验题库（by_id 优先，by_title 精确/高阈值模糊兜底）
2. exam_answers.json  —— 在线考试题库（按规范化题干保存选项原文，抗乱序）
3. answers.json       —— 视频弹题题库（questions: {题干: 答案}）
"""
from __future__ import annotations

import configparser
import json
import os
import random
import re
from abc import ABC, abstractmethod
from difflib import SequenceMatcher
from re import sub
from typing import Optional

from api.bank_store import normalize_question_key, resolve_bank_dir
from api.logger import logger
from api.scheduler import wait_or_cancel

__all__ = [
    "Tiku",
    "TikuLocal",
    "DummyTiku",
    "strip_question_number",
    "normalize_title",
    "check_single",
    "check_multiple",
    "check_judgement",
    "check_completion",
    "check_answer",
    "cut",
]

_FUZZY_MIN = 0.94
_FUZZY_MARGIN = 0.015


def strip_question_number(title: str) -> str:
    """只去掉题号前缀和末尾分值，保留 2020年、35岁、3.14 等题干开头数字。"""
    text = str(title or "")
    text = sub(r"^\s*\d+\s*(?:[.、．)）]\s*)?(?=【)", "", text)
    text = sub(r"^\s*\d+\s*(?:[.．](?!\d)\s*|[.．]\s+|[、)）]\s*)", "", text)
    text = sub(r"（\d+(?:\.\d+)?分）$", "", text)
    return text


def normalize_title(text: str) -> str:
    return normalize_question_key(text)


def cut(answer):
    cut_char = [
        "\n", ",", "，", "|", "\r", "\t", "#", "*", "-", "_", "+", "@", "~",
        "/", "\\", ".", "&", " ", "、",
    ]
    if answer is None:
        return None
    answer = str(answer)
    for char in cut_char:
        if char not in answer:
            continue
        res = [opt.strip() for opt in answer.split(char) if opt.strip()]
        if res:
            return res
    stripped = answer.strip()
    return [stripped] if stripped else None


def check_single(answer) -> bool:
    if answer is None:
        return False
    text = str(answer).strip()
    if not text:
        return False
    for sep in ("\n", "|", "#", "\t", "\r", "、"):
        parts = [p.strip() for p in text.split(sep) if p.strip()]
        if len(parts) > 1:
            return False
    return True


def check_multiple(answer) -> bool:
    parts = cut(answer)
    return bool(parts)


def check_judgement(answer, true_list, false_list) -> int:
    val = str(answer).strip().lower()
    if val in ("true", "t", "1", "对", "正确", "√", "是", "yes", "y") or val in [
        str(x).strip().lower() for x in (true_list or [])
    ]:
        return 1
    if val in ("false", "f", "0", "错", "错误", "×", "否", "no", "n", "不对", "不正确") or val in [
        str(x).strip().lower() for x in (false_list or [])
    ]:
        return 0
    return -1


def check_completion(answer) -> bool:
    return bool(answer and len(str(answer)) > 0)


def check_answer(answer, q_type, tiku) -> bool:
    if getattr(tiku, "skip_answer_validation", False):
        return True
    if q_type == "single":
        return check_single(answer) and check_judgement(answer, tiku.true_list, tiku.false_list) == -1
    if q_type == "multiple":
        return check_multiple(answer) and check_judgement(answer, tiku.true_list, tiku.false_list) == -1
    if q_type == "completion":
        return check_completion(answer)
    if q_type == "judgement":
        return check_judgement(answer, tiku.true_list, tiku.false_list) != -1
    return True


class Tiku(ABC):
    CONFIG_PATH = os.path.join(os.getcwd(), "config.ini")
    DISABLE = False
    SUBMIT = False
    SUBMIT_LOW_COVER = False
    COVER_RATE = 0.8
    true_list = None
    false_list = None

    def __init__(self, config_path: Optional[str] = None) -> None:
        self._name = None
        self._conf = None
        self._config_path = config_path or self.CONFIG_PATH
        self.true_list = []
        self.false_list = []

    @property
    def name(self):
        return self._name

    @name.setter
    def name(self, value):
        self._name = value

    def config_set(self, config):
        self._conf = config

    def _get_conf(self):
        try:
            config = configparser.ConfigParser(interpolation=None)
            config.read(self._config_path, encoding="utf-8-sig")
            return config["tiku"]
        except (KeyError, FileNotFoundError):
            logger.info("未找到 tiku 配置, 已忽略题库功能")
            self.DISABLE = True
            return None

    def init_tiku(self):
        if not self._conf:
            self.config_set(self._get_conf())
        if not self.DISABLE and self._conf is not None:
            self.SUBMIT = str(self._conf.get("submit", "false") or "").strip().lower() in ("1", "true", "yes", "y", "on")
            self.SUBMIT_LOW_COVER = str(self._conf.get("submit_low_cover", "false") or "").strip().lower() in (
                "1", "true", "yes", "y", "on",
            )
            try:
                self.COVER_RATE = float(self._conf.get("cover_rate", 0.8))
            except (TypeError, ValueError):
                self.COVER_RATE = 0.8
            self.true_list = [x.strip() for x in str(self._conf.get("true_list", "正确,对,√,是")).split(",") if x.strip()]
            self.false_list = [x.strip() for x in str(self._conf.get("false_list", "错误,错,×,否,不对,不正确")).split(",") if x.strip()]
            self._init_tiku()

    def _init_tiku(self):
        pass

    @abstractmethod
    def _query(self, q_info: dict) -> Optional[str]:
        pass

    def query(self, q_info: dict) -> Optional[str]:
        if self.DISABLE:
            return None
        q_copy = dict(q_info)
        q_copy["title"] = strip_question_number(q_copy.get("title", ""))
        answer = self._query(q_copy)
        if answer:
            answer = answer.strip()
            if check_answer(answer, q_copy.get("type"), self):
                return answer
            logger.info("从{}获取到的答案类型与题目类型不符，已舍弃", self.name)
            return None
        return None

    def query_all(self, q_list: list[dict], query_delay: float = 0.0) -> list[Optional[str]]:
        if self.DISABLE:
            return [None] * len(q_list)
        results = []
        for q in q_list:
            results.append(self.query(q))
            if query_delay and query_delay > 0:
                wait_or_cancel(query_delay)
        return results

    def set_work_feedback(self, feedback) -> None:
        pass

    def judgement_select(self, answer: str) -> bool:
        if self.DISABLE:
            return False
        res = check_judgement(answer, self.true_list, self.false_list)
        if res == 1:
            return True
        if res == 0:
            return False
        logger.error("无法判断答案 -> {} 对应的是正确还是错误，本次将会随机选择", answer)
        return random.choice([True, False])

    def get_submit_params(self) -> str:
        return "" if self.SUBMIT else "1"

    @staticmethod
    def get_tiku_from_config(config: Optional[dict] = None, config_path: Optional[str] = None):
        conf = config
        path = config_path or Tiku.CONFIG_PATH
        if not conf:
            try:
                cp = configparser.ConfigParser(interpolation=None)
                cp.read(path, encoding="utf-8-sig")
                conf = dict(cp["tiku"])
            except (KeyError, FileNotFoundError):
                logger.error("未找到题库配置, 已忽略题库功能")
                return DummyTiku(config_path=path)

        raw_provider = str(conf.get("provider", "") or "").strip()
        if not raw_provider:
            logger.error("未找到题库 provider 配置, 已忽略题库功能")
            return DummyTiku(config_path=path)

        providers = [p.strip() for p in raw_provider.split(",") if p.strip()]
        if "Local" not in providers:
            logger.error("当前仅支持本地题库 (provider=Local)，已忽略无效 provider: {}", raw_provider)
            return DummyTiku(config_path=path)
        if len(providers) > 1:
            logger.warning("在线/AI 题库已移除，仅启用本地题库 Local（忽略: {}）", ", ".join(p for p in providers if p != "Local"))

        inst = TikuLocal(config_path=path)
        inst.config_set(conf)
        return inst


class TikuLocal(Tiku):
    """离线本地题库：不联网、不走临时 cache.json，直连唯一持久化主库目录。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        super().__init__(config_path)
        self.name = "本地题库"
        self.by_id: dict[str, str] = {}
        self.by_title: dict[str, str] = {}
        self.exam_entries: dict[str, dict] = {}
        self.video_entries: dict[str, str] = {}
        self.bank_dir = ""
        self.bank_path = ""
        self.SUBMIT_LOW_COVER = False

    def _init_tiku(self):
        conf = self._conf or {}
        raw_path = str(conf.get("local_bank", "") or "").strip()
        raw_bank_dir = str(conf.get("bank_dir", "") or "").strip()
        self.SUBMIT_LOW_COVER = str(conf.get("submit_low_cover", "false") or "").strip().lower() in (
            "1", "true", "yes", "y", "on",
        )
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if raw_path and os.path.isabs(raw_path):
            path = raw_path
            self.bank_dir = os.path.dirname(path)
        else:
            resolved_dir = resolve_bank_dir(raw_bank_dir, project_root=root, prefer_existing_only=True)
            self.bank_dir = resolved_dir
            cand = os.path.join(resolved_dir, "quiz_answers.json")
            if os.path.isfile(cand):
                path = cand
            elif raw_path:
                path = os.path.join(root, raw_path)
            else:
                path = cand
        self.bank_path = path
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
            except Exception as exc:
                logger.warning("读取章节题库失败 {}（仍尝试加载考试/弹题库）: {}", path, exc)
                data = {}
            if isinstance(data, dict):
                by_id = data.get("by_id") or {}
                by_title = data.get("by_title") or {}
                if isinstance(by_id, dict):
                    for qid, ans in by_id.items():
                        if str(qid).strip() and ans is not None and str(ans).strip():
                            self.by_id[str(qid).strip()] = str(ans).strip()
                if isinstance(by_title, dict):
                    for title, ans in by_title.items():
                        key = normalize_title(title)
                        if key and ans is not None and str(ans).strip():
                            self.by_title[key] = str(ans).strip()
            else:
                logger.warning("章节题库格式错误（顶层需为 JSON 对象）: {}", path)
        else:
            logger.info("章节题库不存在 {}，继续尝试加载同目录考试库与弹题库", path)

        self._load_exam_bank(path)
        self._load_video_bank(path)
        if not self.by_id and not self.by_title and not self.exam_entries and not self.video_entries:
            logger.error("本地题库为空或文件不存在: {}", path)
            self.DISABLE = True
            return
        logger.info(
            "本地题库已加载: 章节ID {} / 章节题干 {} / 考试 {} / 弹题 {} ({})",
            len(self.by_id), len(self.by_title), len(self.exam_entries), len(self.video_entries), path,
        )

    def _load_video_bank(self, quiz_bank_path: str) -> None:
        vp = os.path.join(os.path.dirname(quiz_bank_path), "answers.json")
        entries: dict[str, str] = {}
        if os.path.isfile(vp):
            try:
                with open(vp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                qmap = data.get("questions", data) if isinstance(data, dict) else {}
                if isinstance(qmap, dict):
                    for title, ans in qmap.items():
                        if isinstance(ans, dict):
                            ans = ans.get("answer", "")
                        k = normalize_title(title)
                        v = str(ans or "").strip()
                        if k and v and k not in entries:
                            entries[k] = v
            except Exception:
                pass
        self.video_entries = entries

    def _load_exam_bank(self, quiz_bank_path: str) -> None:
        exam_path = os.path.join(os.path.dirname(quiz_bank_path), "exam_answers.json")
        if not os.path.isfile(exam_path):
            return
        try:
            with open(exam_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            logger.warning("读取考试题库失败（仅影响章节题兜底） {}: {}", exam_path, exc)
            return
        entries: dict[str, dict] = {}
        by_title = data.get("by_title") if isinstance(data, dict) else None
        if isinstance(by_title, dict):
            for title, value in by_title.items():
                key = normalize_title(title)
                if not key:
                    continue
                if isinstance(value, dict):
                    raw_texts = value.get("answer_texts") or []
                    if isinstance(raw_texts, str):
                        raw_texts = [raw_texts]
                    texts = [str(t).strip() for t in raw_texts if str(t).strip()]
                    qtype = str(value.get("type") or "").strip()
                else:
                    texts = [str(value).strip()] if str(value).strip() else []
                    qtype = ""
                if texts:
                    entries[key] = {"type": qtype, "answer_texts": texts}
        self.exam_entries = entries
        if entries:
            logger.info("考试题库兜底已加载: {} 条题干 ({})", len(entries), exam_path)

    @staticmethod
    def _fuzzy_best(mapping: dict, key: str):
        if not key or len(key) < 4 or not mapping:
            return None
        best_key = None
        best_score = 0.0
        second_score = 0.0
        for candidate in mapping:
            score = SequenceMatcher(None, key, candidate).ratio()
            if score > best_score:
                second_score = best_score
                best_score = score
                best_key = candidate
            elif score > second_score:
                second_score = score
        if best_key is not None and best_score >= _FUZZY_MIN and (best_score - second_score) >= _FUZZY_MARGIN:
            return best_key, best_score
        return None

    def _lookup(self, q_info: dict) -> Optional[str]:
        qid = str(q_info.get("id", "") or "").strip()
        if qid and qid in self.by_id:
            return self.by_id[qid]
        title = q_info.get("title") or q_info.get("description") or ""
        key = normalize_title(title)
        if key and key in self.by_title:
            return self.by_title[key]
        fuzzy = self._fuzzy_best(self.by_title, key)
        if fuzzy:
            logger.debug("本地题库模糊命中: {} (score={:.3f})", str(title)[:60], fuzzy[1])
            return self.by_title[fuzzy[0]]
        return None

    def _exam_lookup(self, q_info: dict) -> Optional[str]:
        if not self.exam_entries:
            return None
        title = q_info.get("title") or q_info.get("description") or ""
        key = normalize_title(title)
        entry = self.exam_entries.get(key) if key else None
        if entry is None and key:
            fuzzy = self._fuzzy_best(self.exam_entries, key)
            if fuzzy:
                entry = self.exam_entries[fuzzy[0]]
        if not entry:
            return None
        texts = list(entry.get("answer_texts") or [])
        if not texts:
            return None
        qtype = str(q_info.get("type") or "")
        stored_type = str(entry.get("type") or "")
        if "判断" in stored_type or qtype == "judgement" or (len(texts) == 1 and texts[0] in ("对", "错")):
            return texts[0]
        if "多选" in stored_type or qtype == "multiple":
            return "|".join(texts)
        return texts[0]

    @staticmethod
    def _format_answer(ans: Optional[str], qtype: Optional[str]) -> Optional[str]:
        if ans is None:
            return None
        text = str(ans).strip()
        if not text:
            return None
        qtype = str(qtype or "")
        if qtype == "multiple":
            if re.fullmatch(r"[A-Za-z,，、;；\s]+", text):
                letters = []
                for ch in re.findall(r"[A-Za-z]", text):
                    u = ch.upper()
                    if u not in letters:
                        letters.append(u)
                if letters:
                    return ",".join(sorted(letters))
            return text
        if qtype == "single":
            m = re.fullmatch(r"([A-Za-z])\s*[.、:：]?", text)
            return m.group(1).upper() if m else text
        if qtype == "judgement":
            low = text.lower()
            if low in ("a", "对", "正确", "true", "t", "√", "是", "yes", "y", "1"):
                return "对"
            if low in ("b", "错", "错误", "false", "f", "×", "否", "no", "n", "0", "不对", "不正确"):
                return "错"
            return text
        return text

    @staticmethod
    def _is_option_letters_only(ans: Optional[str]) -> bool:
        if not ans:
            return False
        return bool(re.fullmatch(r"[A-Za-z,，、;；\s]+", str(ans).strip()))

    def _query(self, q_info: dict) -> Optional[str]:
        qtype = q_info.get("type")
        if q_info.get("exam_mode"):
            exam_answer = self._format_answer(self._exam_lookup(q_info), qtype)
            if exam_answer:
                return exam_answer
            quiz_answer = self._format_answer(self._lookup(q_info), qtype)
            if quiz_answer:
                if str(qtype or "") in ("single", "multiple") and self._is_option_letters_only(quiz_answer):
                    logger.debug("考试模式跳过章节题库纯字母答案: {}", str(q_info.get("title", ""))[:60])
                    return None
                return quiz_answer
            return None
        answer = self._format_answer(self._lookup(q_info), qtype)
        if answer:
            return answer
        exam_ans = self._format_answer(self._exam_lookup(q_info), qtype)
        if exam_ans:
            return exam_ans
        title = q_info.get("title") or q_info.get("description") or ""
        vkey = normalize_title(title)
        if vkey and vkey in self.video_entries:
            return self._format_answer(self.video_entries[vkey], qtype)
        return None

    def query(self, q_info: dict) -> Optional[str]:
        if self.DISABLE:
            return None
        return self._query(q_info)

    def query_all(self, q_list: list[dict], query_delay: float = 0.0) -> list[Optional[str]]:
        if self.DISABLE:
            return [None] * len(q_list)
        results = []
        for q in q_list:
            ans = self._query(q)
            if ans:
                logger.debug("本地题库命中: {} -> {}", str(q.get("title", ""))[:60], ans)
            else:
                logger.debug("本地题库未命中: {}", str(q.get("title", ""))[:80])
            results.append(ans)
            if query_delay and query_delay > 0:
                wait_or_cancel(query_delay)
        return results


class DummyTiku(Tiku):
    """空题库占位：禁用答题查询，仅用于未配置本地题库时的安全降级。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        super().__init__(config_path)
        self.DISABLE = True
        self.name = "未启用题库"

    def _query(self, q_info: dict) -> Optional[str]:
        return None
