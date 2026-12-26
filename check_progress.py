# -*- coding: utf-8 -*-
"""查询超星课程首页卡片使用的真实任务点进度（stu-job-info）。
用法: python check_progress.py -c config.ini
"""
import argparse
import os
import sys
import io

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from loguru import logger
from main import init_chaoxing, load_config_from_file


def main():
    parser = argparse.ArgumentParser(description="查询平台真实任务点进度")
    parser.add_argument("-c", "--config", default="config.ini", help="配置文件路径，默认 config.ini")
    args = parser.parse_args()
    config_path = os.path.abspath(args.config)
    os.chdir(ROOT)

    logger.remove()
    logger.add(sys.stdout, level="WARNING")
    common_config, tiku_config, _ = load_config_from_file(config_path)
    cx = init_chaoxing(common_config, tiku_config, config_path=config_path)
    state = cx.login(login_with_cookies=common_config.get("use_cookies", False))
    if not state.get("status"):
        print("登录失败:", state.get("msg"))
        return 1
    courses = cx.get_course_list()
    prog = cx.get_platform_job_progress(courses)
    total_done = total_all = 0
    ok = True
    for c in courses:
        cj = prog.get(str(c["clazzId"])) or {}
        done = int(cj.get("jobFinishCount", 0))
        total = int(cj.get("jobCount", 0))
        rate = cj.get("jobRate", 0)
        total_done += done
        total_all += total
        flag = "OK" if total and done >= total else "PENDING"
        if flag != "OK":
            ok = False
        print(f"{flag:7s} {c['courseId']} {c['title']}: {done}/{total} ({rate}%)")
    print(f"TOTAL {total_done}/{total_all}")
    return 0 if ok and total_all else 1


if __name__ == "__main__":
    sys.exit(main())
