# -*- coding: utf-8 -*-
"""Plan B 极简交互式主控菜单（无参数双击 cx.cmd 启动，所有动作统一转发至 main.py 子命令）。"""
from __future__ import annotations

import configparser
import os
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

from api.exceptions import LoginError

ROOT = Path(__file__).resolve().parent


def _header(title: str) -> None:
    print("\n" + "=" * 60)
    print(f"  {title}")
    print("=" * 60)


def _read_menu_settings(config_path: str) -> Tuple[str, bool, str]:
    """返回 (profile, use_cookies, bank_dir)。"""
    cp = configparser.ConfigParser(interpolation=None)
    if os.path.isfile(config_path):
        try:
            cp.read(config_path, encoding="utf-8-sig")
        except Exception:
            pass
    profile = cp.get("common", "profile", fallback="").strip() if cp.has_section("common") else ""
    raw_uc = cp.get("common", "use_cookies", fallback="false").strip().lower() if cp.has_section("common") else "false"
    use_cookies = raw_uc in ("1", "true", "yes", "y", "on")
    bank_dir = cp.get("tiku", "bank_dir", fallback="").strip() if cp.has_section("tiku") else ""
    return profile, use_cookies, bank_dir


def _run_cli(args: List[str], config_path: str) -> int:
    cmd = [sys.executable, "-u", "-B", str(ROOT / "main.py"), "-c", config_path, *args]
    try:
        return subprocess.call(cmd, cwd=str(ROOT))
    except KeyboardInterrupt:
        print("\n当前任务已中止，返回菜单。")
        return 130


def _ensure_saved_credential(config_path: str) -> bool:
    from api.cred_store import has_credential, is_supported
    profile, use_cookies, _ = _read_menu_settings(config_path)
    if use_cookies or not is_supported() or has_credential(profile=profile):
        return True
    print("\n尚未在 Windows 凭据管理器保存学习通账号密码。")
    try:
        ans = input("是否现在加密保存一次（项目目录零明文，以后免重复输入）？[Y/n]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消。")
        return False
    if ans in ("", "y", "yes"):
        from main import run_auth_command
        try:
            return run_auth_command("set", profile=profile) == 0
        except (LoginError, OSError, ValueError) as exc:
            print(f"保存凭据失败: {exc}")
            return False
        except (KeyboardInterrupt, EOFError):
            print("\n已取消保存。")
            return False
    return True


def _is_exam_enabled(config_path: str) -> bool:
    cp = configparser.ConfigParser(interpolation=None)
    if os.path.isfile(config_path):
        try:
            cp.read(config_path, encoding="utf-8-sig")
        except Exception:
            return False
    if not cp.has_section("exam"):
        return False
    raw = cp.get("exam", "enabled", fallback="false").strip().lower()
    return raw in ("1", "true", "yes", "y", "on")


def _menu_study_and_exam(config_path: str) -> None:
    while True:
        _header("一键全自动学习与在线考试")
        exam_enabled = _is_exam_enabled(config_path)
        opt1_desc = (
            "单课多线程刷完课程 + 自动完成在线考试"
            if exam_enabled
            else "单课多线程刷完课程（config.ini 当前未开启自动考试）"
        )
        print(f"  1. 一键全自动（{opt1_desc}）[默认回车]")
        print("  2. 仅执行全部待做在线考试 (exam，低覆盖率保草稿)")
        print("  3. 单科安全重考 (exam retake，自动校验剩余重考与取最高分)")
        print("  4. 单科续考交卷 (exam resume，不重置进行中试卷)")
        print("  5. 查卷收割正确答案回主库 (exam harvest)")
        print("  0. 返回主菜单")
        try:
            sel = input("请选择 [0-5, 直接回车=1]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            return
        if sel == "0":
            return
        if sel in ("", "1"):
            if not _ensure_saved_credential(config_path):
                continue
            try:
                cid = input("课程 ID（直接回车处理 config.ini 全部课程）: ").strip()
            except (EOFError, KeyboardInterrupt):
                print("")
                continue
            args = ["study"]
            if cid:
                args.extend(["-l", cid])
            _run_cli(args, config_path)
            continue
        act_map = {"2": "all", "3": "retake", "4": "resume", "5": "harvest"}
        if sel not in act_map:
            print("无效选项，请输入 0-5。")
            continue
        if not _ensure_saved_credential(config_path):
            continue
        act = act_map[sel]
        if act == "all":
            _run_cli(["exam", "--pause-on-low-cover"], config_path)
            continue
        try:
            cid = input("输入课程 ID（留空则依次处理全部课程）: ").strip()
            args = ["exam", act]
            if cid:
                args.append(cid)
            if act in ("retake", "resume"):
                force = input("题库覆盖不足时是否强制补全交卷？[y/N]: ").strip().lower()
                if force in ("y", "yes"):
                    args.append("--force-submit")
        except (EOFError, KeyboardInterrupt):
            print("")
            continue
        _run_cli(args, config_path)


def _menu_bank(config_path: str) -> None:
    while True:
        _header("本地持久化题库中心")
        _run_cli(["bank", "stats"], config_path)
        print("\n  1. 离线关键词搜题")
        print("  2. 登录并从全部已交考卷与已批阅测验收割答案回主库")
        print("  3. 合并外部题库目录或 JSON 文件回主库")
        print("  4. 刷新导出 CSV 与 Merged JSON")
        print("  0. 返回主菜单")
        try:
            ch = input("请选择 [0-4]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            return
        if ch in ("", "0"):
            return
        try:
            if ch == "1":
                kw = input("请输入题目关键词: ").strip()
                if kw:
                    _run_cli(["bank", "search", kw], config_path)
            elif ch == "2":
                if _ensure_saved_credential(config_path):
                    _run_cli(["bank", "harvest"], config_path)
            elif ch == "3":
                src = input("请输入外部题库目录或 JSON 路径: ").strip().strip('"')
                if src:
                    _run_cli(["bank", "merge", src], config_path)
            elif ch == "4":
                _run_cli(["bank", "export"], config_path)
        except (EOFError, KeyboardInterrupt):
            print("\n已返回题库菜单。")


def _menu_auth(config_path: str) -> None:
    from main import run_auth_command
    profile, _, _ = _read_menu_settings(config_path)
    while True:
        _header("账号凭据管理（Windows 凭据管理器加密存储）")
        run_auth_command("status", profile=profile)
        print("\n  1. 保存 / 更新学习通账号密码（隐藏输入，零明文落盘）")
        print("  2. 清除已保存凭据")
        print("  0. 返回主菜单")
        try:
            ch = input("请选择 [0-2]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("")
            return
        if ch in ("", "0"):
            return
        if ch == "1":
            try:
                run_auth_command("set", profile=profile)
            except (LoginError, OSError, ValueError) as exc:
                print(f"保存失败: {exc}")
            except (KeyboardInterrupt, EOFError):
                print("\n已取消保存。")
        elif ch == "2":
            run_auth_command("clear", profile=profile)


def _cred_badge(config_path: str) -> str:
    profile, use_cookies, _ = _read_menu_settings(config_path)
    if use_cookies:
        return "Cookie 模式 (use_cookies=true)"
    try:
        from api.cred_store import load_credential, mask_username
        cred = load_credential(profile=profile)
        return f"已保存 {mask_username(cred[0])}" if cred else "未保存（选 4 加密保存）"
    except Exception:
        return "不可用"


def _bank_badge(config_path: str) -> str:
    try:
        from api.bank_store import BankStore, resolve_bank_dir
        _, _, raw_dir = _read_menu_settings(config_path)
        st = BankStore(resolve_bank_dir(raw_dir, project_root=str(ROOT)), project_root=str(ROOT)).stats()
        return f"考试 {st['exam_count']} / 章节 {st['quiz_by_id']} / 弹题 {st['video_count']}"
    except Exception:
        return "读取失败"


def run_menu(config_path: Optional[str] = None) -> int:
    cfg_path = os.path.abspath(config_path or str(ROOT / "config.ini"))
    while True:
        _header("超星学习助手 · 控制台")
        print(f"  账号凭据: {_cred_badge(cfg_path)}")
        print(f"  本地题库: {_bank_badge(cfg_path)}")
        print("-" * 60)
        print("  1. 查看全部课程任务点进度")
        print("  2. 一键全自动学习与在线考试（单课多线程刷课 + 自动考试/重考/续考）")
        print("  3. 本地题库中心（统计 / 搜题 / 收割 / 合并 / 导出）")
        print("  4. 账号凭据管理（Windows 加密保存 / 清除）")
        print("  0. 退出")
        try:
            choice = input("\n请选择 [0-4]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            return 0
        if choice == "0":
            return 0
        try:
            if choice == "1":
                if _ensure_saved_credential(cfg_path):
                    _run_cli(["status"], cfg_path)
            elif choice == "2":
                _menu_study_and_exam(cfg_path)
            elif choice == "3":
                _menu_bank(cfg_path)
            elif choice == "4":
                _menu_auth(cfg_path)
            else:
                print("无效选项，请输入 0-4。")
        except (KeyboardInterrupt, EOFError):
            print("\n已返回主菜单。")


if __name__ == "__main__":
    sys.exit(run_menu(sys.argv[1] if len(sys.argv) > 1 else None))
