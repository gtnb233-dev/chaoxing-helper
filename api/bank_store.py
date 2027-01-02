# -*- coding: utf-8 -*-
"""统一本地持久化题库管理引擎（三库互通 + 自动收割回写 + 跨机合并导出）。

管理三张本地题库表并保持单一规范化键：
1. exam_answers.json  —— 在线考试题库（按规范化题干保存 type + 选项原文 answer_texts，抗选项乱序）
2. quiz_answers.json  —— 章节测验题库（by_id + by_title）
3. answers.json       —— 视频弹题题库（questions: {题干: 答案}）

同时支持：
- 自动收割章节测验查错页 (record-detail)、在线考试查卷页 (exam/test/look)、视频弹题服务端校验命中答案；
- 自动清理 exam_missing.json 中已入库的缺题；
- 自动刷新 chaoxing_bank.csv 与 chaoxing_bank_merged.json 便于人工检索与跨机迁移；
- 一键导入已填缺题文件、一键合并其他电脑收集到的本地题库。
"""
from __future__ import annotations

import csv
import json
import os
import re
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

from bs4 import BeautifulSoup
from loguru import logger


_PUNCT_RE = re.compile(r"[\s\u3000，。、！？；：,.!?;:()（）\[\]【】\"“”‘’'\-_/\\|<>《》]+")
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
_TRUE_SET = {"对", "正确", "true", "t", "√", "是", "yes", "y", "1", "a"}
_FALSE_SET = {"错", "错误", "false", "f", "×", "否", "no", "n", "0", "不对", "不正确", "b"}
_FILE_LOCKS_GUARD = threading.Lock()
_HELD_FILES = threading.local()
_FILE_LOCKS: Dict[str, threading.RLock] = {}


def _get_lock(path: str) -> threading.RLock:
    norm = os.path.normcase(os.path.abspath(path))
    with _FILE_LOCKS_GUARD:
        lk = _FILE_LOCKS.get(norm)
        if lk is None:
            lk = threading.RLock()
            _FILE_LOCKS[norm] = lk
        return lk


@contextmanager
def _interprocess_lock(path: str, timeout: float = 15.0):
    """线程锁 + 跨进程文件锁（支持多终端并发安全写入共享主库）。"""
    tlock = _get_lock(path)
    lock_file = os.path.abspath(path) + ".lock"
    parent = os.path.dirname(lock_file)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # Batch imports already own their per-file locks on this thread.
    held = getattr(_HELD_FILES, "paths", None)
    if held is None:
        held = _HELD_FILES.paths = set()
    token = os.path.normcase(lock_file)
    if token in held:
        yield
        return
    wait = max(1.0, float(timeout))
    deadline = time.monotonic() + wait
    if not tlock.acquire(timeout=wait):
        raise TimeoutError(f"未取得线程锁，已中止写入：{lock_file}")
    try:
        fd = None
        while True:
            try:
                fd = os.open(lock_file, os.O_CREAT | os.O_EXCL | os.O_RDWR)
                try:
                    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                except OSError:
                    pass
                break
            except FileExistsError:
                # Do not evict a live writer just because its import took over a minute.
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"未取得文件锁，已中止写入：{lock_file}") from None
                time.sleep(0.05)
        held.add(token)
        try:
            yield
        finally:
            held.discard(token)
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                try:
                    os.remove(lock_file)
                except OSError:
                    pass
    finally:
        tlock.release()


def normalize_question_key(text: Any) -> str:
    """三库统一的题干归一化函数：统一部首、去题号与题型/分值后缀，保留年份/年龄等开头数字。"""
    s = str(text or "").translate(_RADICAL_MAP).strip()
    if not s:
        return ""
    s = re.sub(r"^\s*\d+\s*(?:[.、．)）]\s*)?(?=[【(（])", "", s)
    s = re.sub(r"^\s*\d+\s*[.、．)）]\s*(?!\d)", "", s)
    s = re.sub(r"^【[^】]{1,12}】\s*", "", s)
    s = re.sub(r"^[（(]\s*(?:单选题|多选题|判断题|填空题|简答题|论述题|选择题)[^)）]{0,24}[)）]\s*", "", s)
    s = re.sub(r"[（(]\s*\d+(?:\.\d+)?\s*分\s*[)）]\s*$", "", s)
    return _PUNCT_RE.sub("", s).lower()


def _normalize_judge_text(raw: Any) -> Optional[str]:
    s = str(raw or "").strip().lower()
    if not s:
        return None
    if s in _TRUE_SET:
        return "对"
    if s in _FALSE_SET:
        return "错"
    return None


def _atomic_write_json(path: str, data: Any) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
            fp.flush()
            os.fsync(fp.fileno())
        # Windows 并发读瞬间可能短暂触发 PermissionError，短退避重试
        for attempt in range(5):
            try:
                os.replace(tmp_path, path)
                return
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.04 * (attempt + 1))
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass
        raise


def _read_bank_file(path: str, *, allow_missing: bool = True) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            obj = json.load(f)
    except FileNotFoundError:
        if allow_missing:
            return {}
        raise
    except (ValueError, OSError) as exc:
        raise ValueError(f"读取题库 {path} 失败：{exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError(f"{path} 不是有效的题库对象")
    for key in ("by_id", "by_title", "questions", "_meta", "exam_answers", "quiz_answers", "video_answers"):
        if key in obj and not isinstance(obj[key], dict):
            raise ValueError(f"{path} 的 {key} 必须是对象")
    for parent, key in (("exam_answers", "by_title"), ("quiz_answers", "by_id"),
                        ("quiz_answers", "by_title"), ("video_answers", "questions")):
        inner = obj.get(parent, {})
        if key in inner and not isinstance(inner[key], dict):
            raise ValueError(f"{path} 的 {parent}.{key} 必须是对象")
    if "items" in obj and not isinstance(obj["items"], list):
        raise ValueError(f"{path} 的 items 必须是数组")
    for q in (obj.get("questions", {}), obj.get("video_answers", {}).get("questions", {})):
        if any(not isinstance(v, str) and not (isinstance(v, dict) and isinstance(v.get("answer"), str))
               for v in q.values()):
            raise ValueError(f"{path} 的弹题答案格式无效")
    if (os.path.basename(path) == "answers.json" and "questions" not in obj and "video_answers" not in obj
            and not all(isinstance(v, str) for v in obj.values())):
        raise ValueError(f"{path} 缺少 questions 或有效的旧版题目映射")
    return obj


def _video_questions(data: Dict[str, Any]) -> Dict[str, Any]:
    if "questions" in data:
        return dict(data["questions"])
    return dict(data) if all(isinstance(v, str) for v in data.values()) else {}


def _read_json_dict(path: str) -> Dict[str, Any]:
    try:
        return _read_bank_file(path)
    except (OSError, ValueError) as exc:
        logger.warning("读取题库文件失败 {}: {}", path, exc)
        return {}


DEFAULT_BANK_DIR = r"E:\Project\chaoxing-bank-local"


def resolve_bank_dir(
    explicit_dir: str = "",
    *,
    project_root: Optional[str] = None,
    prefer_existing_only: bool = True,
) -> str:
    """解析统一本地题库主目录。

    优先级：
    1. 显式传入的 explicit_dir（若存在，或 prefer_existing_only=False）；
    2. 环境变量 CHAOXING_BANK_DIR；
    3. 唯一开机自启动题库默认目录 E:\\Project\\chaoxing-bank-local。
    """
    root = project_root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates: List[str] = []
    if str(explicit_dir or "").strip():
        p = str(explicit_dir).strip()
        if not os.path.isabs(p):
            p = os.path.join(root, p)
        candidates.append(p)
    env_dir = str(os.environ.get("CHAOXING_BANK_DIR", "") or "").strip()
    if env_dir:
        candidates.append(env_dir)
    candidates.append(DEFAULT_BANK_DIR)

    for cand in candidates:
        if os.path.isdir(cand):
            return os.path.abspath(cand)
        if not prefer_existing_only:
            try:
                os.makedirs(cand, exist_ok=True)
                return os.path.abspath(cand)
            except OSError:
                continue

    return os.path.abspath(DEFAULT_BANK_DIR)


def extract_exam_detail_url(look_html: str, base_url: str = "https://mooc1.chaoxing.com") -> str:
    """从 /exam/test/look 成绩页提取「查看试卷详情」(reVersionPaperMarkContentNew) 的完整 URL。"""
    if not look_html:
        return ""
    try:
        soup = BeautifulSoup(look_html, "lxml")
        for a in soup.find_all("a", href=True):
            href = str(a.get("href") or "").strip()
            txt = str(a.get_text(" ", strip=True) or "")
            if "reVersionPaperMarkContentNew" in href or "查看试卷详情" in txt or "查看详情" in txt:
                if href.startswith("http://") or href.startswith("https://"):
                    return href
                if href.startswith("//"):
                    return "https:" + href
                return base_url.rstrip("/") + "/" + href.lstrip("/")
    except Exception:
        pass
    m = re.search(r'href=["\']([^"\']*reVersionPaperMarkContentNew[^"\']*)["\']', look_html)
    if m:
        href = m.group(1).replace("&amp;", "&").strip()
        if href.startswith("http"):
            return href
        return base_url.rstrip("/") + "/" + href.lstrip("/")
    return ""


def parse_exam_look_answers(html_text: str) -> List[Dict[str, Any]]:
    """解析超星在线考试查卷页 (/exam/test/look)，提取 100% 可确认的正确答案（含选项原文）。

    提取规则（宁缺毋滥，绝不收割错题）：
    1. 若页面显式给出「正确答案」，直接提取并映射选项原文；
    2. 若未显式给出「正确答案」，仅当该题「得分 == 满分（且 > 0）」或存在绿勾 `marking_dui` 时，
       认定「我的答案」即为正确答案，并反查 `ul.mark_letter li` 得到抗乱序的 `answer_texts`。
    """
    if not html_text or "questionLi" not in html_text:
        return []
    soup = BeautifulSoup(html_text, "lxml")
    extracted: List[Dict[str, Any]] = []

    for q_div in soup.select("div.questionLi"):
        h3 = q_div.select_one("h3.mark_name")
        if not h3:
            continue
        raw_h3 = re.sub(r"\s+", " ", h3.get_text(" ", strip=True)).strip()
        if not raw_h3:
            continue

        # 提取题型与题面满分，例如: "41. (多选题, 2.0 分) 下列属于..."
        qtype = ""
        full_score: Optional[float] = None
        m_meta = re.search(
            r"[（(]\s*(单选题|多选题|判断题|填空题|简答题|论述题|选择题)\s*[,，]?\s*(?:([\d.]+)\s*分)?\s*[)）]",
            raw_h3,
        )
        if m_meta:
            qtype = m_meta.group(1).strip()
            if m_meta.group(2):
                try:
                    full_score = float(m_meta.group(2))
                except ValueError:
                    full_score = None
            stem = raw_h3[m_meta.end():].strip()
        else:
            stem = re.sub(r"^\s*\d+\s*[.、．]\s*", "", raw_h3).strip()

        if not stem:
            continue

        # 解析选项字母 -> 原文映射
        opt_map: Dict[str, str] = {}
        for li in q_div.select("ul.mark_letter li"):
            txt = re.sub(r"\s+", " ", li.get_text(" ", strip=True)).strip()
            m_opt = re.match(r"^([A-Ha-h])\s*[.、．:：)）]\s*(.*)$", txt)
            if m_opt:
                opt_map[m_opt.group(1).upper()] = m_opt.group(2).strip()

        ans_box = q_div.select_one("div.mark_answer")
        if not ans_box:
            continue
        ans_text = re.sub(r"\s+", " ", ans_box.get_text(" ", strip=True)).strip()

        # 1. 优先查显式“正确答案”（避免排除含“分”“数”字的正文答案，如“分布式数据库”）
        raw_correct = ""
        right_el = ans_box.select_one(".rightAnswerContent, .correctAnswerContent")
        if right_el:
            raw_correct = re.sub(r"\s+", " ", right_el.get_text(" ", strip=True)).strip()
        if not raw_correct:
            m_right = re.search(
                r"正确答案\s*[:：]\s*(.+?)(?=\s+(?:我的答案|得分|[\d.]+\s*分)|$)",
                ans_text,
            )
            if m_right:
                raw_correct = m_right.group(1).strip()

        # 2. 若无显式正确答案，仅当实得分为满分 (>0) 或显式绿勾 marking_dui 时收割“我的答案”
        #    当无法确定题面满分 (full_score is None) 时，绝不单凭 got_score > 0 认定满分，防误收多选部分分错题
        if not raw_correct:
            got_score: Optional[float] = None
            score_el = ans_box.select_one(".mark_score .totalScore, .mark_score i, .mark_score")
            score_txt = re.sub(r"\s+", " ", score_el.get_text(" ", strip=True)) if score_el else ans_text
            m_sc = re.search(r"([\d.]+)\s*分", score_txt)
            if m_sc:
                try:
                    got_score = float(m_sc.group(1))
                except ValueError:
                    got_score = None
            has_dui = bool(ans_box.select_one(".marking_dui"))
            is_full = False
            if full_score is not None and got_score is not None and got_score > 0:
                if got_score + 1e-6 >= full_score:
                    is_full = True
            elif has_dui and (got_score is None or got_score > 0):
                is_full = True
            if not is_full:
                continue
            stu_el = ans_box.select_one(".stuAnswerContent")
            if stu_el:
                raw_correct = re.sub(r"\s+", " ", stu_el.get_text(" ", strip=True)).strip()
            else:
                m_my = re.search(r"我的答案\s*[:：]\s*([^\s]+)", ans_text)
                if m_my:
                    raw_correct = m_my.group(1).strip()

        if not raw_correct:
            continue

        # 将答案转换为抗乱序选项原文列表
        answer_texts: List[str] = []
        if "判断" in qtype:
            j = _normalize_judge_text(raw_correct)
            if j:
                answer_texts = [j]
        elif re.fullmatch(r"[A-Ha-h,\s，、;；]+", raw_correct):
            letters = []
            for ch in re.findall(r"[A-Ha-h]", raw_correct):
                u = ch.upper()
                if u not in letters:
                    letters.append(u)
            if opt_map:
                for lab in letters:
                    if lab in opt_map and opt_map[lab]:
                        answer_texts.append(opt_map[lab])
                if len(answer_texts) != len(letters):
                    continue
            else:
                continue
        else:
            # 文本答案或判断题文字
            j = _normalize_judge_text(raw_correct)
            if j and (not opt_map or set(opt_map.values()) <= {"对", "错", "正确", "错误"}):
                answer_texts = [j]
                if not qtype:
                    qtype = "判断题"
            else:
                answer_texts = [raw_correct]

        if answer_texts:
            extracted.append({
                "stem": stem,
                "type": qtype or ("多选题" if len(answer_texts) > 1 else "单选题"),
                "answer_texts": answer_texts,
            })

    return extracted


def parse_work_yipiyue_answers(html_text: str) -> List[Dict[str, Any]]:
    """解析超星已批阅章节测验页 (selectWorkQuestionYiPiYue) 中的已确认正确答案。

    支持：
    - 自动识别并解码 <style id="cxSecretStyle"> 加密字体（FontDecoder）；
    - 优先读取显式“正确答案”；若无显式栏，仅当页面明确标绿勾 (.marking_dui 且无 .marking_cuo/.marking_bandui) 时采用“我的答案”；
    - 单选/多选字母答案自动结合选项列表还原抗乱序选项原文 (answer_texts)，可安全晋升至考试库。
    """
    if not html_text or ("TiMu" not in html_text and "singleQuesId" not in html_text):
        return []

    decoder = None
    if "cxSecretStyle" in html_text:
        try:
            from api.font_decoder import FontDecoder
            fd = FontDecoder(html_text)
            if getattr(fd, "_FontDecoder__font_map", None):
                decoder = fd
        except Exception:
            decoder = None

    def _in_secret_scope(node: Any) -> bool:
        cur = node
        while cur is not None:
            if hasattr(cur, "get"):
                cls_list = cur.get("class") or []
                if "font-cxsecret" in cls_list:
                    return True
            cur = getattr(cur, "parent", None)
        return False

    def _dec(el: Any) -> str:
        """DOM 文本节点级解码：仅对处于 font-cxsecret 作用域的 NavigableString 解密，绝不污染明文汉字与关键字。"""
        if el is None:
            return ""
        if decoder is None:
            return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        from bs4 import NavigableString
        parts: List[str] = []
        for desc in el.descendants:
            if isinstance(desc, NavigableString):
                raw = str(desc)
                if not raw or not raw.strip():
                    continue
                if _in_secret_scope(desc.parent):
                    try:
                        raw = decoder.decode(raw)
                    except Exception:
                        pass
                parts.append(raw)
        return re.sub(r"\s+", " ", " ".join(parts)).strip()

    soup = BeautifulSoup(html_text, "lxml")
    blocks = soup.select("div.TiMu.singleQuesId") or soup.select("div.TiMu")
    items: List[Dict[str, Any]] = []

    for blk in blocks:
        qid = str(blk.get("data") or "").strip()
        if not qid:
            bid = str(blk.get("id") or "")
            m_id = re.search(r"(\d{5,})", bid)
            if m_id:
                qid = m_id.group(1)

        qt_el = blk.select_one(".qtContent") or blk.select_one(".Zy_TItle div") or blk.select_one(".Zy_TItle")
        if qt_el is None:
            continue
        type_el = qt_el.select_one(".newZy_TItle")
        qtype = ""
        if type_el is not None:
            qtype = re.sub(r"[【】\[\]\s]+", "", _dec(type_el))
        raw_stem = _dec(qt_el)
        if not qtype:
            m_t = re.search(r"【([^】]{1,12})】", raw_stem)
            if m_t:
                qtype = m_t.group(1).strip()
        stem = re.sub(r"^\s*\d+\s*[.、．]?\s*", "", raw_stem)
        stem = re.sub(r"^【[^】]{1,12}】\s*", "", stem).strip()
        if not stem:
            continue

        opt_map: Dict[str, str] = {}
        for li in blk.select("ul.qtDetail > li, ul.Zy_ulTop > li"):
            i_el = li.select_one("i")
            a_el = li.select_one("a") or li
            if i_el is not None:
                m_lab = re.match(r"^\s*([A-Ha-h])", _dec(i_el))
                if m_lab:
                    lab = m_lab.group(1).upper()
                    opt_txt = _dec(a_el)
                    if a_el is li:
                        opt_txt = re.sub(r"^\s*[A-Ha-h]\s*[.、．:：)）]\s*", "", opt_txt).strip()
                    if opt_txt:
                        opt_map[lab] = opt_txt
                    continue
            full_li = _dec(li)
            m_opt = re.match(r"^([A-Ha-h])\s*[.、．:：)）]\s*(.*)$", full_li)
            if m_opt and m_opt.group(2).strip():
                opt_map[m_opt.group(1).upper()] = m_opt.group(2).strip()

        # 严格要求存在批阅答案区块，绝不回退到整个题目容器避免误收题干文本
        ans_bx = blk.select_one("div.newAnswerBx") or blk.select_one("div.Py_answer")
        if ans_bx is None:
            continue
        raw_correct = ""
        multi_blank_parts: List[str] = []

        for candidate in ans_bx.select(".rightAnswer, .correctAnswer, .Py_answer, .myAnswerBx"):
            label_el = candidate.select_one(".answerFont, span")
            label_txt = _dec(label_el) if label_el else ""
            if "正确答案" in label_txt:
                cons = candidate.select(".answerCon")
                vals = [_dec(c) for c in cons if _dec(c)]
                if len(vals) > 1:
                    multi_blank_parts = vals
                    raw_correct = "#".join(vals)
                elif len(vals) == 1:
                    raw_correct = vals[0]
                if raw_correct:
                    break
        if not raw_correct:
            bx_text = _dec(ans_bx)
            m_rc = re.search(
                r"正确答案\s*[:：]\s*(.+?)(?=\s+(?:我的答案|答案解析|得分|[\d.]+\s*分)|$)",
                bx_text,
            )
            if m_rc:
                raw_correct = m_rc.group(1).strip()

        if not raw_correct:
            has_dui = bool(ans_bx.select_one(".marking_dui, .fr.dui, i.dui"))
            has_wrong = bool(
                ans_bx.select_one(
                    '.marking_cuo, .marking_bandui, .fr.cuo, i.cuo, [class*="bandui"], [class*="bdui"]'
                )
            )
            if not (has_dui and not has_wrong):
                continue
            # 若存在明确得分字段，校验得分 > 0 防止零分异常标记误收
            sc_el = ans_bx.select_one(".scoreNum, .newAnswerScore")
            if sc_el is not None:
                m_sc = re.search(r"([\d.]+)", _dec(sc_el))
                if m_sc:
                    try:
                        if float(m_sc.group(1)) <= 0:
                            continue
                    except ValueError:
                        pass
            my_cons = ans_bx.select(".myAnswer .answerCon")
            vals = [_dec(c) for c in my_cons if _dec(c)]
            if len(vals) > 1:
                multi_blank_parts = vals
                raw_correct = "#".join(vals)
            elif len(vals) == 1:
                raw_correct = vals[0]
            else:
                bx_text = _dec(ans_bx)
                m_my = re.search(r"我的答案\s*[:：]\s*(.+?)(?=\s+(?:得分|[\d.]+\s*分|答案解析)|$)", bx_text)
                if m_my:
                    raw_correct = m_my.group(1).strip()

        raw_correct = raw_correct.strip()
        if not raw_correct:
            continue

        answer_texts: List[str] = []
        quiz_ans = raw_correct
        if "判断" in qtype:
            j = _normalize_judge_text(raw_correct)
            if not j:
                continue
            quiz_ans = j
            answer_texts = [j]
        elif not multi_blank_parts and re.fullmatch(r"[A-Ha-h,\s，、;；]+", raw_correct):
            letters: List[str] = []
            for ch in re.findall(r"[A-Ha-h]", raw_correct):
                u = ch.upper()
                if u not in letters:
                    letters.append(u)
            if not letters:
                continue
            quiz_ans = ",".join(letters)
            if opt_map:
                mapped = [opt_map[lab] for lab in letters if lab in opt_map and opt_map[lab]]
                if len(mapped) == len(letters):
                    answer_texts = mapped
        else:
            answer_texts = multi_blank_parts if multi_blank_parts else [raw_correct]

        items.append({
            "id": qid,
            "title": stem,
            "type_label": qtype or ("多选题" if len(answer_texts) > 1 else "单选题"),
            "correct_answer": quiz_ans,
            "answer_texts": answer_texts,
            "parse_ok": True,
        })

    return items


class BankStore:
    """统一本地题库读写、收割、去重、合并与导出管理器。"""

    def __init__(self, bank_dir: str, *, mirror_dir: Optional[str] = None, project_root: Optional[str] = None):
        self.bank_dir = os.path.abspath(bank_dir)
        self.mirror_dir = os.path.abspath(mirror_dir) if mirror_dir else None
        self.project_root = os.path.abspath(project_root) if project_root else os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))
        )
        if self.mirror_dir and os.path.normcase(self.mirror_dir) == os.path.normcase(self.bank_dir):
            self.mirror_dir = None

    @property
    def exam_path(self) -> str:
        return os.path.join(self.bank_dir, "exam_answers.json")

    @property
    def quiz_path(self) -> str:
        return os.path.join(self.bank_dir, "quiz_answers.json")

    @property
    def video_path(self) -> str:
        return os.path.join(self.bank_dir, "answers.json")

    @property
    def missing_path(self) -> str:
        return os.path.join(self.bank_dir, "exam_missing.json")

    @property
    def csv_path(self) -> str:
        return os.path.join(self.bank_dir, "chaoxing_bank.csv")

    @property
    def merged_path(self) -> str:
        return os.path.join(self.bank_dir, "chaoxing_bank_merged.json")

    def _sync_mirror_file(self, filename: str, data: Dict[str, Any], *, overwrite: bool = True) -> None:
        """增量安全同步至镜像目录：严禁小库整文件覆盖大库导致数据丢失。"""
        if not self.mirror_dir:
            return
        try:
            dst = os.path.join(self.mirror_dir, filename)
            with _interprocess_lock(dst):
                old = _read_bank_file(dst)
                merged = dict(old) if isinstance(old, dict) else {}
                if isinstance(data, dict):
                    if isinstance(data.get("_meta"), dict):
                        m = dict(merged.get("_meta") or {}) if isinstance(merged.get("_meta"), dict) else {}
                        m.update(data["_meta"])
                        merged["_meta"] = m
                    for subkey in ("by_title", "by_id", "questions"):
                        if isinstance(data.get(subkey), dict):
                            cur = (_video_questions(old) if subkey == "questions"
                                   else dict(merged.get(subkey) or {}))
                            normalize = str if subkey == "by_id" else normalize_question_key
                            lookup = {normalize(k): k for k in cur}
                            for k, v in data[subkey].items():
                                key = normalize(k)
                                if overwrite or key not in lookup:
                                    cur[lookup.setdefault(key, k)] = v
                            merged[subkey] = cur
                    if "updated" in data:
                        merged["updated"] = data["updated"]
                _atomic_write_json(dst, merged if merged else data)
        except Exception as exc:
            raise RuntimeError(f"主库已更新，但同步镜像题库 {filename} 失败：{exc}") from exc

    def stats(self) -> Dict[str, Any]:
        exam_data = _read_json_dict(self.exam_path)
        quiz_data = _read_json_dict(self.quiz_path)
        video_data = _read_json_dict(self.video_path)
        missing_data = _read_json_dict(self.missing_path)
        # 兼容镜像目录中的 exam_missing.json
        if not missing_data and self.mirror_dir:
            missing_data = _read_json_dict(os.path.join(self.mirror_dir, "exam_missing.json"))
        video_q = video_data.get("questions", video_data) if isinstance(video_data, dict) else {}
        return {
            "bank_dir": self.bank_dir,
            "exam_count": len(exam_data.get("by_title") or {}) if isinstance(exam_data.get("by_title"), dict) else 0,
            "quiz_by_id": len(quiz_data.get("by_id") or {}) if isinstance(quiz_data.get("by_id"), dict) else 0,
            "quiz_by_title": len(quiz_data.get("by_title") or {}) if isinstance(quiz_data.get("by_title"), dict) else 0,
            "video_count": len(video_q) if isinstance(video_q, dict) else 0,
            "missing_count": len(missing_data.get("items") or []) if isinstance(missing_data.get("items"), list) else 0,
        }

    def upsert_exam_entries(
        self,
        entries: Iterable[Dict[str, Any]],
        *,
        overwrite: bool = False,
        refresh_exports: bool = True,
        prune_missing_paths: Optional[List[str]] = None,
    ) -> int:
        """批量增量写入考试题库 exam_answers.json（按规范化题干去重）。"""
        items = list(entries)
        if not items:
            return 0
        added_or_updated = 0
        resolved_keys = set()
        now = datetime.now().isoformat(timespec="seconds")

        with _interprocess_lock(self.exam_path):
            data = _read_bank_file(self.exam_path)
            meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
            by_title = data.get("by_title") if isinstance(data.get("by_title"), dict) else {}
            norm_to_existing = {normalize_question_key(k): k for k in by_title}

            for item in items:
                stem = str(item.get("stem") or item.get("title") or "").strip()
                key = normalize_question_key(stem)
                if not key:
                    continue
                raw_texts = item.get("answer_texts") or []
                if isinstance(raw_texts, str):
                    raw_texts = [raw_texts]
                texts = [str(t).strip() for t in raw_texts if str(t).strip()]
                if not texts:
                    continue
                qtype = str(item.get("type") or "").strip()
                if not qtype:
                    if len(texts) == 1 and texts[0] in ("对", "错"):
                        qtype = "判断题"
                    elif len(texts) > 1:
                        qtype = "多选题"
                    else:
                        qtype = "单选题"
                existing_key = norm_to_existing.get(key)
                if existing_key is not None and not overwrite:
                    resolved_keys.add(key)
                    continue
                target_key = existing_key or key
                old_val = by_title.get(target_key)
                new_val = {"type": qtype, "answer_texts": texts}
                if old_val != new_val:
                    by_title[target_key] = new_val
                    norm_to_existing[key] = target_key
                    added_or_updated += 1
                resolved_keys.add(key)

            if added_or_updated > 0:
                meta["updated"] = now
                meta["count"] = len(by_title)
                data["_meta"] = meta
                data["by_title"] = by_title
                _atomic_write_json(self.exam_path, data)
                self._sync_mirror_file("exam_answers.json", data, overwrite=overwrite)

        if resolved_keys:
            paths = list(prune_missing_paths or [])
            paths.append(self.missing_path)
            if self.mirror_dir:
                paths.append(os.path.join(self.mirror_dir, "exam_missing.json"))
            self._prune_missing(paths, resolved_keys)

        if added_or_updated > 0 and refresh_exports:
            try:
                self.export_index_files()
            except Exception as exc:
                logger.debug("导出题库索引跳过: {}", exc)

        return added_or_updated

    def _prune_missing(self, paths: Iterable[str], resolved_keys: set) -> None:
        seen = set()
        now = datetime.now().isoformat(timespec="seconds")
        for p in paths:
            if not p or not os.path.isfile(p):
                continue
            norm = os.path.normcase(os.path.abspath(p))
            if norm in seen:
                continue
            seen.add(norm)
            with _interprocess_lock(p):
                data = _read_bank_file(p)
                items = data.get("items")
                if not isinstance(items, list):
                    continue
                kept = [it for it in items if normalize_question_key(it.get("stem", "")) not in resolved_keys]
                if len(kept) != len(items):
                    data["items"] = kept
                    data["updated"] = now
                    _atomic_write_json(p, data)

    def harvest_exam_look_html(
        self,
        html_text: str,
        *,
        prune_missing_paths: Optional[List[str]] = None,
    ) -> int:
        """从 /exam/test/look 查卷 HTML 自动收割正确答案写入本地主库。"""
        parsed = parse_exam_look_answers(html_text)
        if not parsed:
            return 0
        count = self.upsert_exam_entries(
            parsed, overwrite=False, refresh_exports=True, prune_missing_paths=prune_missing_paths
        )
        if count > 0:
            logger.info("[题库沉淀] 已从查卷页自动收割 {} 道新题至本地主库 ({})", count, self.exam_path)
        return count

    def harvest_work_detail(
        self,
        detail_items: Iterable[Dict[str, Any]],
        *,
        overwrite: bool = False,
        refresh_exports: bool = True,
    ) -> int:
        """从章节测验 record-detail 解析结果自动收割正确答案写入 quiz_answers.json（判断题/文本题同步进 exam_answers.json）。"""
        rows = list(detail_items)
        if not rows:
            return 0
        added = 0
        exam_promote: List[Dict[str, Any]] = []
        now = datetime.now().isoformat(timespec="seconds")

        with _interprocess_lock(self.quiz_path):
            data = _read_bank_file(self.quiz_path)
            meta = data.get("_meta") if isinstance(data.get("_meta"), dict) else {}
            by_id = data.get("by_id") if isinstance(data.get("by_id"), dict) else {}
            by_title = data.get("by_title") if isinstance(data.get("by_title"), dict) else {}

            for q in rows:
                if not isinstance(q, dict):
                    continue
                if q.get("parse_ok") is False:
                    continue
                correct = str(q.get("correct_answer") or "").strip()
                if not correct:
                    continue
                qid = str(q.get("id") or "").strip()
                title = str(q.get("title") or "").strip()
                type_label = str(q.get("type_label") or "").strip()
                norm_title = normalize_question_key(title)

                # 判断题统一规范为 对/错
                if "判断" in type_label:
                    j = _normalize_judge_text(correct)
                    if j:
                        correct = j

                changed = False
                if qid and (overwrite or qid not in by_id):
                    if by_id.get(qid) != correct:
                        by_id[qid] = correct
                        changed = True
                if norm_title and (overwrite or norm_title not in by_title):
                    if by_title.get(norm_title) != correct:
                        by_title[norm_title] = correct
                        changed = True
                if changed:
                    added += 1

                # 判断题或带选项原文的答案可安全晋升到考试主库（纯字母单/多选不直接晋升，防乱序污染）
                if norm_title:
                    if "判断" in type_label and correct in ("对", "错"):
                        exam_promote.append({"stem": title, "type": "判断题", "answer_texts": [correct]})
                    elif q.get("answer_texts"):
                        exam_promote.append({
                            "stem": title,
                            "type": type_label or "单选题",
                            "answer_texts": list(q["answer_texts"]),
                        })

            if added > 0:
                meta["updated"] = now
                meta["by_id_count"] = len(by_id)
                meta["by_title_count"] = len(by_title)
                data["_meta"] = meta
                data["by_id"] = by_id
                data["by_title"] = by_title
                _atomic_write_json(self.quiz_path, data)
                self._sync_mirror_file("quiz_answers.json", data)

        if exam_promote:
            self.upsert_exam_entries(exam_promote, overwrite=False, refresh_exports=False)

        if added > 0:
            logger.info("[题库沉淀] 已从章节测验自动收割 {} 道正确答案至本地主库 ({})", added, self.quiz_path)
            if refresh_exports:
                try:
                    self.export_index_files()
                except Exception as exc:
                    logger.debug("导出题库索引跳过: {}", exc)

        return added

    def harvest_work_yipiyue_html(
        self,
        html_text: str,
        *,
        overwrite: bool = False,
        refresh_exports: bool = True,
    ) -> Tuple[int, int]:
        """从已批阅章节测验页 (selectWorkQuestionYiPiYue) 收割全部确认正确题目。
        返回 (解析出有效题目数, 新增写入本地主库条数)。
        """
        parsed = parse_work_yipiyue_answers(html_text)
        if not parsed:
            return 0, 0
        added = self.harvest_work_detail(parsed, overwrite=overwrite, refresh_exports=refresh_exports)
        return len(parsed), added

    def harvest_courses_graded_works(
        self,
        chaoxing: Any,
        session: Any,
        courses: Iterable[Dict[str, Any]],
        *,
        write_course_index: bool = True,
    ) -> Dict[str, Any]:
        """遍历全部课程所有章节（包含已通过测验卡片），自动收割已批阅章节测验并更新 my_courses_bank.json。"""
        course_rows: List[Dict[str, Any]] = []
        total_work_cards = 0
        total_questions = 0
        total_added = 0

        for c in courses:
            cid = str(c.get("courseId") or "")
            clazz = str(c.get("clazzId") or "")
            cpi = str(c.get("cpi") or "")
            title = str(c.get("title") or cid)
            if not (cid and clazz and cpi):
                continue

            try:
                pts_data = chaoxing.get_course_point(cid, clazz, cpi) or {}
            except Exception as exc:
                logger.warning("[测验收割] 读取课程《{}》({}) 章节失败，跳过该课: {}", title, cid, type(exc).__name__)
                continue
            points = pts_data.get("points") or []
            seen_work_ids = set()
            c_work_cards = 0
            c_q_total = 0
            c_added = 0

            for pt in points:
                kid = str(pt.get("id") or "")
                if not kid:
                    continue
                for num in range(0, 6):
                    try:
                        r = session.get(
                            "https://mooc1.chaoxing.com/mooc-ans/knowledge/cards",
                            params={
                                "clazzid": clazz,
                                "courseid": cid,
                                "knowledgeid": kid,
                                "num": num,
                                "ut": "s",
                                "cpi": cpi,
                                "mooc2": "1",
                            },
                            timeout=12,
                        )
                    except Exception:
                        break
                    if r.status_code != 200 or "章节未开放" in r.text:
                        break
                    m = re.search(r"mArg\s*=\s*(\{.*?\});", r.text, re.S)
                    if not m:
                        if num >= 1:
                            break
                        continue
                    try:
                        card_json = json.loads(m.group(1))
                    except Exception:
                        continue
                    defs = card_json.get("defaults") if isinstance(card_json.get("defaults"), dict) else {}
                    atts = card_json.get("attachments") if isinstance(card_json.get("attachments"), list) else []
                    ktoken = str(defs.get("ktoken") or "")
                    for att in atts:
                        if not isinstance(att, dict) or att.get("type") != "workid":
                            continue
                        prop = att.get("property") if isinstance(att.get("property"), dict) else {}
                        jobid = str(att.get("jobid") or "")
                        wid = str(prop.get("workid") or jobid.replace("work-", "")).strip()
                        enc = str(att.get("enc") or "")
                        dedupe_key = (kid, wid, jobid)
                        if not wid or dedupe_key in seen_work_ids:
                            continue
                        seen_work_ids.add(dedupe_key)
                        c_work_cards += 1
                        total_work_cards += 1
                        try:
                            wr = session.get(
                                "https://mooc1.chaoxing.com/mooc-ans/api/work",
                                params={
                                    "api": "1",
                                    "workId": wid,
                                    "jobid": jobid,
                                    "originJobId": jobid,
                                    "needRedirect": "true",
                                    "skipHeader": "true",
                                    "knowledgeid": kid,
                                    "ktoken": ktoken,
                                    "cpi": cpi,
                                    "ut": "s",
                                    "clazzId": clazz,
                                    "type": "",
                                    "enc": enc,
                                    "courseid": cid,
                                },
                                timeout=15,
                            )
                            if wr.status_code == 200 and wr.text:
                                final_url = str(getattr(wr, "url", "") or "")
                                is_graded = (
                                    "selectWorkQuestionYiPiYue" in final_url
                                    or "newAnswerBx" in wr.text
                                    or "Py_answer" in wr.text
                                    or "查看已批阅" in wr.text
                                )
                                if not is_graded:
                                    continue
                                q_cnt, add_cnt = self.harvest_work_yipiyue_html(
                                    wr.text, overwrite=False, refresh_exports=False
                                )
                                c_q_total += q_cnt
                                c_added += add_cnt
                                total_questions += q_cnt
                                total_added += add_cnt
                        except Exception:
                            continue

            course_rows.append({
                "courseId": cid,
                "clazzId": clazz,
                "title": title,
                "chapters": len(points),
                "workCards": c_work_cards,
                "newlyHarvested": c_added,
                "questionsTotal": c_q_total,
                "localCovered": c_q_total,
                "missingSample": [],
            })
            logger.info(
                "[测验收割] 《{}》({}) | 章节={} | 测验卡={} | 解析有效题={} | 新增入库={}",
                title, cid, len(points), c_work_cards, c_q_total, c_added,
            )

        if total_added > 0:
            try:
                self.export_index_files()
            except Exception as exc:
                logger.debug("测验收割后导出索引跳过: {}", exc)

        if write_course_index:
            idx_path = os.path.join(self.bank_dir, "my_courses_bank.json")
            payload = {
                "updatedAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "bankDir": self.bank_dir,
                "courses": course_rows,
            }
            with _interprocess_lock(idx_path):
                _atomic_write_json(idx_path, payload)

        return {
            "work_cards": total_work_cards,
            "questions_parsed": total_questions,
            "newly_added": total_added,
            "courses": course_rows,
            "stats": self.stats(),
        }

    def upsert_video_answer(self, stem: str, answer: str) -> bool:
        """视频弹题经服务端校验正确后自动回写 answers.json。"""
        return bool(self._write_video_answers({stem: answer}, overwrite=True))

    def _write_video_answers(self, entries: Dict[str, Any], *, overwrite: bool) -> int:
        if not entries:
            return 0
        with _interprocess_lock(self.video_path):
            data = _read_bank_file(self.video_path)
            questions = _video_questions(data)
            index = {normalize_question_key(k): k for k in questions}
            changed = 0
            for stem, value in entries.items():
                stem = str(stem or "").strip()
                key = normalize_question_key(stem)
                answer = str(value.get("answer", "") if isinstance(value, dict) else value or "").strip()
                if not key or not answer:
                    continue
                if key in index:
                    old = questions[index[key]]
                    old = old.get("answer", "") if isinstance(old, dict) else old
                    if not overwrite or str(old).strip() == answer:
                        continue
                else:
                    index[key] = stem
                questions[index[key]] = answer
                changed += 1
            if changed:
                data["questions"] = questions
                data["updated"] = datetime.now().isoformat(timespec="seconds")
                _atomic_write_json(self.video_path, data)
                self._sync_mirror_file("answers.json", data, overwrite=overwrite)
            return changed

    def import_missing_answers(self, filled_path: str, *, overwrite: bool = False) -> int:
        """导入已填写答案的缺题 JSON（支持 exam_missing.json 加 answer / answer_texts 字段，或 exam_answers 格式）。"""
        data = _read_bank_file(filled_path)
        if not data:
            return 0
        entries: List[Dict[str, Any]] = []
        if isinstance(data.get("by_title"), dict):
            for stem, val in data["by_title"].items():
                if isinstance(val, dict):
                    entries.append({
                        "stem": stem,
                        "type": val.get("type", ""),
                        "answer_texts": val.get("answer_texts") or [],
                    })
                elif isinstance(val, str) and val.strip():
                    entries.append({"stem": stem, "type": "", "answer_texts": [val.strip()]})
        elif isinstance(data.get("items"), list):
            for it in data["items"]:
                if not isinstance(it, dict):
                    continue
                stem = str(it.get("stem") or "").strip()
                if not stem:
                    continue
                qtype = str(it.get("type") or "").strip()
                ans_texts = it.get("answer_texts")
                if not ans_texts and it.get("answer"):
                    raw_ans = str(it.get("answer")).strip()
                    opt_map = {
                        str(o.get("label", "")).strip().upper(): str(o.get("text", "")).strip()
                        for o in (it.get("options") or [])
                        if isinstance(o, dict)
                    }
                    if "判断" in qtype:
                        j = _normalize_judge_text(raw_ans)
                        ans_texts = [j] if j else []
                    elif re.fullmatch(r"[A-Ha-h,\s，、;；]+", raw_ans) and opt_map:
                        letters = [c.upper() for c in re.findall(r"[A-Ha-h]", raw_ans)]
                        ans_texts = [opt_map[l] for l in letters if l in opt_map and opt_map[l]]
                    else:
                        ans_texts = [raw_ans]
                if ans_texts:
                    entries.append({"stem": stem, "type": qtype, "answer_texts": ans_texts})
        return self.upsert_exam_entries(entries, overwrite=overwrite, refresh_exports=True)

    def merge_external_bank(self, source_path: str, *, overwrite: bool = False) -> Dict[str, int]:
        """将另一台电脑或外部路径的题库目录/文件无损合并回本主库。"""
        if not source_path or not os.path.exists(source_path):
            raise FileNotFoundError(f"找不到外部题库：{source_path}")

        files_to_scan: List[str] = []
        if os.path.isdir(source_path):
            for fn in ("exam_answers.json", "quiz_answers.json", "answers.json", "chaoxing_bank_merged.json"):
                fp = os.path.join(source_path, fn)
                if os.path.exists(fp):
                    files_to_scan.append(fp)
        else:
            files_to_scan.append(source_path)

        if not files_to_scan:
            raise ValueError(f"目录内未找到可导入的题库：{source_path}")
        inputs = [_read_bank_file(fp, allow_missing=False) for fp in files_to_scan]
        targets = [self.exam_path, self.quiz_path, self.video_path, self.missing_path]
        if self.mirror_dir:
            targets.extend([os.path.join(self.mirror_dir, os.path.basename(p)) for p in targets])
        with ExitStack() as locks:
            for target in sorted(targets + [self.merged_path, self.csv_path]):
                locks.enter_context(_interprocess_lock(target))
            for target in targets:
                _read_bank_file(target)
            return self._merge_checked(inputs, overwrite)

    def _merge_checked(self, inputs: List[Dict[str, Any]], overwrite: bool) -> Dict[str, int]:
        counts = {"exam": 0, "quiz": 0, "video": 0}
        for data in inputs:
            if not data:
                continue
            # 1) chaoxing_bank_merged.json（完整恢复考试、章节、视频弹题三库）
            if (
                isinstance(data.get("exam_answers"), dict)
                or isinstance(data.get("quiz_answers"), dict)
                or isinstance(data.get("video_answers"), dict)
            ):
                ea = data.get("exam_answers") or {}
                if isinstance(ea.get("by_title"), dict):
                    entries = [
                        {"stem": k, "type": v.get("type", ""), "answer_texts": v.get("answer_texts", [])}
                        for k, v in ea["by_title"].items()
                        if isinstance(v, dict)
                    ]
                    counts["exam"] += self.upsert_exam_entries(entries, overwrite=overwrite, refresh_exports=False)
                qa = data.get("quiz_answers") or {}
                counts["quiz"] += self._merge_quiz_dict(qa, overwrite=overwrite)
                va = data.get("video_answers") or {}
                vq = va.get("questions") if isinstance(va, dict) else None
                if isinstance(vq, dict):
                    counts["video"] += self._write_video_answers(vq, overwrite=overwrite)
                continue

            # 2) exam_answers.json
            if isinstance(data.get("by_title"), dict) and "by_id" not in data:
                sample_vals = list(data["by_title"].values())[:5]
                if any(isinstance(v, dict) and "answer_texts" in v for v in sample_vals):
                    entries = [
                        {"stem": k, "type": v.get("type", ""), "answer_texts": v.get("answer_texts", [])}
                        for k, v in data["by_title"].items()
                        if isinstance(v, dict)
                    ]
                    counts["exam"] += self.upsert_exam_entries(entries, overwrite=overwrite, refresh_exports=False)
                    continue

            # 3) quiz_answers.json
            if isinstance(data.get("by_id"), dict) or isinstance(data.get("by_title"), dict):
                counts["quiz"] += self._merge_quiz_dict(data, overwrite=overwrite)
                continue

            # 4) answers.json (video quiz, including legacy flat maps)
            counts["video"] += self._write_video_answers(_video_questions(data), overwrite=overwrite)

        if any(counts.values()):
            try:
                self.export_index_files()
            except Exception as exc:
                raise RuntimeError(f"数据已合并，但刷新索引失败：{exc}") from exc
        return counts

    def _merge_quiz_dict(self, src: Dict[str, Any], *, overwrite: bool = False) -> int:
        if not isinstance(src, dict):
            return 0
        src_id = src.get("by_id") if isinstance(src.get("by_id"), dict) else {}
        src_title = src.get("by_title") if isinstance(src.get("by_title"), dict) else {}
        added = 0
        with _interprocess_lock(self.quiz_path):
            dst = _read_bank_file(self.quiz_path)
            meta = dst.get("_meta") if isinstance(dst.get("_meta"), dict) else {}
            by_id = dst.get("by_id") if isinstance(dst.get("by_id"), dict) else {}
            by_title = dst.get("by_title") if isinstance(dst.get("by_title"), dict) else {}
            for qid, ans in src_id.items():
                k = str(qid).strip()
                v = str(ans or "").strip()
                if k and v and (overwrite or k not in by_id):
                    if by_id.get(k) != v:
                        by_id[k] = v
                        added += 1
            for title, ans in src_title.items():
                k = normalize_question_key(title)
                v = str(ans or "").strip()
                if k and v and (overwrite or k not in by_title):
                    if by_title.get(k) != v:
                        by_title[k] = v
                        added += 1
            if added > 0:
                meta["updated"] = datetime.now().isoformat(timespec="seconds")
                meta["by_id_count"] = len(by_id)
                meta["by_title_count"] = len(by_title)
                dst["_meta"] = meta
                dst["by_id"] = by_id
                dst["by_title"] = by_title
                _atomic_write_json(self.quiz_path, dst)
                self._sync_mirror_file("quiz_answers.json", dst, overwrite=overwrite)
        return added

    def export_index_files(self) -> Dict[str, Any]:
        """刷新 chaoxing_bank_merged.json 与 chaoxing_bank.csv，便于直接查阅与跨机迁移。"""
        with _interprocess_lock(self.csv_path), _interprocess_lock(self.merged_path):
            return self._export_locked()

    def _export_locked(self) -> Dict[str, Any]:
        exam_data = _read_bank_file(self.exam_path)
        quiz_data = _read_bank_file(self.quiz_path)
        video_data = _read_bank_file(self.video_path)
        now = datetime.now().isoformat(timespec="seconds")

        exam_by_title = exam_data.get("by_title") if isinstance(exam_data.get("by_title"), dict) else {}
        quiz_by_id = quiz_data.get("by_id") if isinstance(quiz_data.get("by_id"), dict) else {}
        quiz_by_title = quiz_data.get("by_title") if isinstance(quiz_data.get("by_title"), dict) else {}
        video_q = _video_questions(video_data)

        merged = {
            "meta": {
                "exported_at": now,
                "source_dir": self.bank_dir,
                "exam_count": len(exam_by_title),
                "quiz_by_id_count": len(quiz_by_id),
                "quiz_by_title_count": len(quiz_by_title),
                "video_count": len(video_q),
            },
            "exam_answers": {"by_title": exam_by_title},
            "quiz_answers": {"by_id": quiz_by_id, "by_title": quiz_by_title},
            "video_answers": {"questions": video_q},
        }
        with _interprocess_lock(self.merged_path):
            _atomic_write_json(self.merged_path, merged)

        with _interprocess_lock(self.csv_path):
            parent = os.path.dirname(os.path.abspath(self.csv_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix="chaoxing_bank.", suffix=".csv.tmp", dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8-sig", newline="") as fp:
                    writer = csv.writer(fp)
                    writer.writerow(["source", "key_type", "key", "question_type", "answer"])
                    for k, v in exam_by_title.items():
                        if isinstance(v, dict):
                            writer.writerow([
                                "exam", "by_title", k,
                                str(v.get("type", "")),
                                " | ".join(str(x) for x in (v.get("answer_texts") or [])),
                            ])
                    for k, v in quiz_by_id.items():
                        writer.writerow(["quiz", "by_id", k, "", str(v)])
                    for k, v in quiz_by_title.items():
                        writer.writerow(["quiz", "by_title", k, "", str(v)])
                    for k, v in video_q.items():
                        text = v.get("answer", "") if isinstance(v, dict) else v
                        writer.writerow(["video", "questions", k, "", str(text)])
                    fp.flush()
                    os.fsync(fp.fileno())
                os.replace(tmp_path, self.csv_path)
            except Exception:
                try:
                    if os.path.exists(tmp_path):
                        os.remove(tmp_path)
                except OSError:
                    pass
                raise

        return merged["meta"]
