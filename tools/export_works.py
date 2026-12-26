# -*- coding: utf-8 -*-
"""导出账号下课程的章节测验题目，便于补充本地离线题库。

用法（在脚本根目录执行）:
  python tools/export_works.py -c config.ini
  python tools/export_works.py -c config.ini --todo
  python tools/export_works.py --merge data/quiz_answers.todo.json

说明:
  * 默认行为：登录后读取所选课程的全部章节测验（包括已完成和未完成），
    导出到 data/works_export.json；题库里已有的题会带出当前答案。
  * --todo：额外生成 data/quiz_answers.todo.json（与 data/quiz_answers.json
    同格式），把题库里没有答案的题列出来，题干在 works_export.json 里查。
  * --merge：把填好答案的 todo 文件合入 data/quiz_answers.json（只合并非空值）。
"""
import argparse
import copy
import json
import os
import re
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from api.base import SessionManager  # noqa: E402
from api.decode import _extract_job_info, decode_questions_info  # noqa: E402
from api.local_tiku import normalize_title  # noqa: E402
from api.logger import logger  # noqa: E402

CARDS_URL = "https://mooc1.chaoxing.com/mooc-ans/knowledge/cards"
WORK_URL = "https://mooc1.chaoxing.com/mooc-ans/api/work"
DEFAULT_BANK = os.path.join(ROOT, "data", "quiz_answers.json")
DEFAULT_EXPORT = os.path.join(ROOT, "data", "works_export.json")
DEFAULT_TODO = os.path.join(ROOT, "data", "quiz_answers.todo.json")


def load_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default if default is not None else {}
    except Exception as exc:
        logger.warning("读取 JSON 失败 {}: {}", path, exc)
        return default if default is not None else {}


def save_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def merge_bank(todo_path, bank_path=DEFAULT_BANK):
    """把 todo 文件里非空的答案合入题库。"""
    todo = load_json(todo_path, {})
    if not isinstance(todo, dict):
        raise SystemExit("todo 文件格式错误：顶层应为 JSON 对象")
    bank = load_json(bank_path, {})
    if not isinstance(bank, dict):
        bank = {}
    added = 0
    for section in ("by_id", "by_title"):
        src = todo.get(section) or {}
        if not isinstance(src, dict):
            continue
        dst = bank.setdefault(section, {})
        for key, value in src.items():
            key = str(key).strip()
            value = str(value or "").strip()
            if not key or not value:
                continue
            if section == "by_title":
                key = normalize_title(key)
                if not key:
                    continue
            if dst.get(key) != value:
                dst[key] = value
                added += 1
    if added:
        if os.path.exists(bank_path):
            backup = bank_path + ".bak"
            try:
                with open(bank_path, "r", encoding="utf-8") as src_f, open(backup, "w", encoding="utf-8") as dst_f:
                    dst_f.write(src_f.read())
            except Exception as exc:
                logger.warning("备份题库失败: {}", exc)
        save_json(bank_path, bank)
    logger.info("合并完成: 更新 {} 条，题库现有 by_id={} 条, by_title={} 条",
                added, len(bank.get("by_id", {})), len(bank.get("by_title", {})))
    return added


def fetch_all_work_cards(session, course, point):
    """读取章节卡片，返回全部作业卡片（不因 isPassed 跳过）。"""
    params = {
        "clazzid": course["clazzId"],
        "courseid": course["courseId"],
        "knowledgeid": point["id"],
        "ut": "s",
        "cpi": course["cpi"],
        "v": "2025-0424-1038-3",
        "mooc2": 1,
    }
    works = {}
    info = {}
    for n in "0123456":
        resp = session.get(CARDS_URL, params=dict(params, num=n), timeout=20)
        if resp.status_code != 200:
            logger.warning("读取章节卡片失败 HTTP {}: {}", resp.status_code, point.get("title"))
            break
        if "章节未开放" in resp.text:
            return [], {"notOpen": True}
        m = re.findall(r"mArg=\{(.*?)\}\;", resp.text.replace(" ", ""))
        if not m:
            continue
        try:
            data = json.loads("{" + m[0] + "}")
        except Exception as exc:
            logger.debug("解析 mArg 失败: {}", exc)
            continue
        info.update({k: v for k, v in _extract_job_info(data).items() if v})
        for card in data.get("attachments") or []:
            prop = card.get("property") or {}
            job = card.get("job") or {}
            jobid = card.get("jobid") or prop.get("_jobid") or prop.get("workid") or job.get("jobid") or ""
            ctype = str(card.get("type") or "").lower()
            if ctype != "workid" and not str(jobid).startswith("work-"):
                continue
            jobid = str(jobid)
            if not jobid.startswith("work-"):
                jobid = "work-" + jobid
            wid = jobid[len("work-"):]
            if not wid or wid in works:
                continue
            works[wid] = {
                "workId": wid,
                "jobid": jobid,
                "title": prop.get("title") or job.get("name") or "",
                "enc": card.get("enc") or job.get("enc") or "",
                "passed": bool(card.get("isPassed", False)),
            }
    return list(works.values()), info


def fetch_work_questions(session, course, point, work, info):
    resp = session.get(
        WORK_URL,
        params={
            "api": "1",
            "workId": work["workId"],
            "jobid": work["jobid"],
            "originJobId": work["jobid"],
            "needRedirect": "true",
            "skipHeader": "true",
            "knowledgeid": str(info.get("knowledgeid") or point["id"]),
            "ktoken": info.get("ktoken", ""),
            "cpi": info.get("cpi") or course["cpi"],
            "ut": "s",
            "clazzId": course["clazzId"],
            "type": "",
            "enc": work.get("enc", ""),
            "mooc2": "1",
            "courseid": course["courseId"],
        },
        timeout=25,
    )
    if "教师未创建完成该测验" in resp.text:
        return None, "教师未创建完成该测验"
    questions = decode_questions_info(resp.text)
    return questions.get("questions") or [], "" if resp.status_code == 200 else f"HTTP {resp.status_code}"


def export_all(config_path, out_path):
    from main import filter_courses, init_chaoxing, load_config_from_file

    common_config, tiku_config, _ = load_config_from_file(config_path)
    chaoxing = init_chaoxing(common_config, tiku_config, config_path=config_path)
    state = chaoxing.login(login_with_cookies=common_config.get("use_cookies", False))
    if not state.get("status"):
        raise SystemExit(f"登录失败: {state.get('msg')}")
    all_course = chaoxing.get_course_list()
    courses = filter_courses(all_course, common_config.get("course_list"))

    bank = load_json(DEFAULT_BANK, {})
    by_id = bank.get("by_id") or {}
    by_title = bank.get("by_title") or {}
    session = SessionManager.get_session()
    result = {"exported_at": datetime.now().isoformat(timespec="seconds"), "courses": []}
    total_works = 0
    total_questions = 0
    for course in courses:
        logger.info("读取课程: {}", course.get("title"))
        point_data = chaoxing.get_course_point(course["courseId"], course["clazzId"], course["cpi"])
        entry = {
            "courseId": course["courseId"], "title": course.get("title"),
            "clazzId": course["clazzId"], "cpi": course.get("cpi"), "works": [],
        }
        for point in point_data.get("points") or []:
            try:
                works, info = fetch_all_work_cards(session, course, point)
            except Exception as exc:
                logger.warning("读取章节失败 {}: {}", point.get("title"), exc)
                continue
            if not works:
                continue
            for work in works:
                try:
                    questions, err = fetch_work_questions(session, course, point, work, info)
                except Exception as exc:
                    logger.warning("读取测验失败 {}: {}", work.get("title"), exc)
                    continue
                if questions is None:
                    logger.info("跳过未创建完成的测验: {} {}", point.get("title"), work.get("title"))
                    continue
                if err:
                    logger.warning("测验 {} 返回异常: {}", work.get("title"), err)
                rows = []
                for q in questions:
                    qid = str(q.get("id", ""))
                    title = q.get("title", "")
                    qtype = q.get("type", "")
                    options = q.get("options", "")
                    ans = by_id.get(qid)
                    if ans is None:
                        ans = by_title.get(normalize_title(title))
                    rows.append({"id": qid, "type": qtype, "title": title, "options": options,
                                 "answer": ans or ""})
                entry["works"].append({
                    "workId": work["workId"], "title": work["title"],
                    "chapterId": point["id"], "chapterTitle": point.get("title"),
                    "passed": work["passed"], "questions": rows,
                })
                total_works += 1
                total_questions += len(rows)
        result["courses"].append(entry)
    save_json(out_path, result)
    logger.info("导出完成: {} 门课程, {} 个测验, {} 道题 -> {}", len(courses), total_works, total_questions, out_path)
    return result


def write_todo(result, todo_path):
    bank = load_json(DEFAULT_BANK, {})
    by_id = bank.get("by_id") or {}
    by_title = bank.get("by_title") or {}
    todo = load_json(todo_path, {})
    todo.setdefault("by_id", {})
    todo.setdefault("by_title", {})
    added = 0
    for course in result.get("courses", []):
        for work in course.get("works", []):
            for q in work.get("questions", []):
                qid = str(q.get("id", "")).strip()
                title_key = normalize_title(q.get("title", ""))
                missing = (qid and not str(by_id.get(qid, "")).strip()) or (
                    title_key and not str(by_title.get(title_key, "")).strip())
                if qid and missing and qid not in todo["by_id"]:
                    todo["by_id"][qid] = ""
                    added += 1
                if title_key and missing and title_key not in todo["by_title"]:
                    todo["by_title"][title_key] = ""
    save_json(todo_path, todo)
    logger.info("待补题库已写入: {}（新增 {} 条空白项，已有填写会保留）", todo_path, added)


def main():
    parser = argparse.ArgumentParser(description="导出超星章节测验题目 / 合并本地题库")
    parser.add_argument("-c", "--config", default="config.ini", help="配置文件路径，默认 config.ini")
    parser.add_argument("-o", "--out", default=DEFAULT_EXPORT, help="题目导出路径")
    parser.add_argument("--todo", nargs="?", const=DEFAULT_TODO, default=None,
                        help="生成本地题库待补模板，默认 data/quiz_answers.todo.json")
    parser.add_argument("--merge", metavar="TODO_JSON", default=None,
                        help="把填好的 todo 模板合入 data/quiz_answers.json")
    args = parser.parse_args()
    args.config = os.path.abspath(args.config)
    args.out = os.path.abspath(args.out)
    if args.merge:
        merge_bank(os.path.abspath(args.merge))
        return
    if args.todo:
        args.todo = os.path.abspath(args.todo)
    os.chdir(ROOT)
    result = export_all(args.config, args.out)
    if args.todo:
        write_todo(result, args.todo)


if __name__ == "__main__":
    main()
