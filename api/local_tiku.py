# -*- coding: utf-8 -*-
"""本地离线题库 provider（配置：provider = Local）。

读取 data/quiz_answers.json，按题目 id 优先、规范化题干兜底匹配。
题库文件结构：
  {"by_id": {"<题目id>": "A"}, "by_title": {"<规范化题干>": "A"}}
答案格式：单选 "A"；多选 "A,B,C"（或 "ABCD"）；判断 "对"/"错"；简答为文本。
"""
import json
import os
import re
import time
from typing import Optional

from api.answer import Tiku
from api.logger import logger


_PUNCT_RE = re.compile(r"[\s\u3000，。、！？；：,.!?;:()（）\[\]【】\"“”‘’'\-_/\\|<>《》]+")


def normalize_title(text: str) -> str:
    text = str(text or "")
    text = re.sub(r"^\d+", "", text)
    text = re.sub(r"^【[^】]{1,10}】", "", text)
    text = re.sub(r"（\d+(?:\.\d+)?分）$", "", text)
    return _PUNCT_RE.sub("", text).lower()


class TikuLocal(Tiku):
    """离线题库：不联网、不走 cache.json，直接按题目 id / 题干返回答案。"""

    def __init__(self, config_path: Optional[str] = None) -> None:
        super().__init__(config_path)
        self.name = "本地题库"
        self.by_id = {}
        self.by_title = {}
        self.bank_path = ""

    def _init_tiku(self):
        conf = self._conf or {}
        raw_path = ""
        try:
            raw_path = str(conf.get("local_bank", "") or "").strip()
        except Exception:
            raw_path = ""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = raw_path or os.path.join("data", "quiz_answers.json")
        if not os.path.isabs(path):
            path = os.path.join(root, path)
        self.bank_path = path
        if not os.path.isfile(path):
            logger.error("本地题库文件不存在: {}", path)
            self.DISABLE = True
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            logger.error("读取本地题库失败 {}: {}", path, exc)
            self.DISABLE = True
            return
        if not isinstance(data, dict):
            logger.error("本地题库格式错误（顶层需为 JSON 对象）: {}", path)
            self.DISABLE = True
            return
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
        if not self.by_id and not self.by_title:
            logger.warning("本地题库为空: {}", path)
            self.DISABLE = True
            return
        logger.info("本地题库已加载: {} 条按ID, {} 条按题干 ({})", len(self.by_id), len(self.by_title), path)

    def _lookup(self, q_info: dict) -> Optional[str]:
        qid = str(q_info.get("id", "") or "").strip()
        if qid and qid in self.by_id:
            return self.by_id[qid]
        title = q_info.get("title") or q_info.get("description") or ""
        key = normalize_title(title)
        if key and key in self.by_title:
            return self.by_title[key]
        return None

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

    def _query(self, q_info: dict) -> Optional[str]:
        return self._format_answer(self._lookup(q_info), q_info.get("type"))

    def query(self, q_info: dict) -> Optional[str]:
        if self.DISABLE:
            return None
        return self._query(q_info)

    def query_all(self, q_list: list[dict], query_delay: float = 0.0) -> list[Optional[str]]:
        if self.DISABLE:
            return [None] * len(q_list)
        results = []
        for q in q_list:
            ans = self._format_answer(self._lookup(q), q.get("type"))
            if ans:
                logger.debug("本地题库命中: {} -> {}", str(q.get("title", ""))[:60], ans)
            else:
                logger.debug("本地题库未命中: {}", str(q.get("title", ""))[:80])
            results.append(ans)
            if query_delay and query_delay > 0:
                time.sleep(query_delay)
        return results