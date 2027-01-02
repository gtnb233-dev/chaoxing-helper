# -*- coding: utf-8 -*-
"""2026-12-29 统一本地题库自动收割、虚拟终端设备/代理隔离、三轨滑块与高危缺陷修复回归测试。"""
import json
import os
import tempfile
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import main as main_mod
from api import browser_stealth, browser_video
from api.answer import Tiku, TikuLocal
from api.bank_store import BankStore, extract_exam_detail_url, normalize_question_key, parse_exam_look_answers
from api.base import Account, Chaoxing, StudyResult
from api.captcha import CaptchaApiClient, CxCaptcha
from api.cookies import SessionManager
from api.device_profile import (
    AccountProcessLock,
    ProfileManager,
    build_profile_init_script,
    check_exit_ip_guard,
    generate_device_profile,
)
from api.exam import ExamAutomator, ExamBank
from api.live import LiveProcessor


class AutonomyUpgradeTests(unittest.TestCase):
    def tearDown(self):
        SessionManager.set_use_env_proxy(False)
        SessionManager.clear()

    def test_bank_store_exam_look_harvest_and_prune_missing(self):
        html = """
        <div class="questionLi">
          <h3 class="mark_name">1. (单选题, 1.0 分) （）是我军新质作战能力的重要增长点。</h3>
          <ul class="mark_letter">
            <li>A. 火箭军</li>
            <li>B. 空军</li>
            <li>C. 战略支援部队</li>
            <li>D. 海军</li>
          </ul>
          <div class="mark_answer">
            <div class="mark_key"><span class="stuAnswerContent">C</span></div>
            <div class="mark_score">1.0 分</div>
          </div>
        </div>
        <div class="questionLi">
          <h3 class="mark_name">2. (单选题, 1.0 分) 这道答错了不应该被收割</h3>
          <ul class="mark_letter"><li>A. 错选项</li><li>B. 真选项</li></ul>
          <div class="mark_answer">
            <div class="mark_key"><span class="stuAnswerContent">A</span></div>
            <div class="mark_score">0.0 分</div>
          </div>
        </div>
        <div class="questionLi">
          <h3 class="mark_name">3. (判断题, 1.0 分) 2020年我国实现了脱贫攻坚目标。</h3>
          <ul class="mark_letter"><li>A. 对</li><li>B. 错</li></ul>
          <div class="mark_answer">
            <div class="mark_key"><span class="stuAnswerContent">对</span></div>
            <div class="mark_score">1.0 分</div>
          </div>
        </div>
        """
        parsed = parse_exam_look_answers(html)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["answer_texts"], ["战略支援部队"])
        self.assertEqual(parsed[1]["answer_texts"], ["对"])
        look_snip = '<a href="/exam-ans/mycourse/transfer?refer=%2Fexam-ans%2Fexam%2Ftest%2FreVersionPaperMarkContentNew%3Fid%3D1">查看试卷详情</a>'
        self.assertTrue(extract_exam_detail_url(look_snip).startswith("https://mooc1.chaoxing.com/exam-ans/mycourse/transfer"))

        with tempfile.TemporaryDirectory() as td:
            bank_dir = os.path.join(td, "bank")
            mirror_dir = os.path.join(td, "mirror")
            os.makedirs(bank_dir)
            missing_file = os.path.join(bank_dir, "exam_missing.json")
            with open(missing_file, "w", encoding="utf-8") as f:
                json.dump({
                    "updated": "2026-12-28",
                    "items": [
                        {"stem": "（）是我军新质作战能力的重要增长点。", "type": "单选题"},
                        {"stem": "尚未解决的新题", "type": "单选题"},
                    ],
                }, f, ensure_ascii=False)
            store = BankStore(bank_dir, mirror_dir=mirror_dir)
            added = store.harvest_exam_look_html(html)
            self.assertEqual(added, 2)
            self.assertTrue(os.path.isfile(store.csv_path))
            self.assertTrue(os.path.isfile(store.merged_path))
            self.assertTrue(os.path.isfile(os.path.join(mirror_dir, "exam_answers.json")))
            # 已入库题目应自动从 exam_missing.json 清理
            with open(missing_file, "r", encoding="utf-8") as mf:
                rem = json.load(mf)["items"]
            self.assertEqual(len(rem), 1)
            self.assertEqual(rem[0]["stem"], "尚未解决的新题")

    def test_bank_store_work_harvest_video_upsert_and_merge(self):
        with tempfile.TemporaryDirectory() as td:
            d1 = os.path.join(td, "main_bank")
            d2 = os.path.join(td, "other_pc")
            os.makedirs(d1)
            os.makedirs(d2)
            s1 = BankStore(d1)
            added_q = s1.harvest_work_detail([
                {"id": "1001", "title": "1. 测试单选题", "type_label": "单选题", "correct_answer": "B", "parse_ok": True},
                {"id": "1002", "title": "2. 测试判断题", "type_label": "判断题", "correct_answer": "正确", "parse_ok": True},
                {"id": "1003", "title": "3. 解析失败题", "type_label": "单选题", "correct_answer": "", "parse_ok": False},
            ])
            self.assertEqual(added_q, 2)
            self.assertTrue(s1.upsert_video_answer("视频弹题测试⻛险", "A,C"))
            # 另一台电脑的题库合并回主库
            s2 = BankStore(d2)
            s2.upsert_exam_entries([{"stem": "跨机新题", "type": "单选题", "answer_texts": ["选项甲"]}])
            merged = s1.merge_external_bank(d2)
            self.assertEqual(merged["exam"], 1)
            st = s1.stats()
            self.assertEqual(st["quiz_by_id"], 2)
            self.assertGreaterEqual(st["exam_count"], 2)  # 判断题自动晋升 + 跨机新题
            self.assertEqual(st["video_count"], 1)

    def test_local_tiku_query_and_removed_online_provider_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            qpath = os.path.join(td, "quiz_answers.json")
            with open(qpath, "w", encoding="utf-8") as f:
                json.dump({"by_id": {"99": "B"}, "by_title": {"测试本地优先级": "B"}}, f, ensure_ascii=False)
            local = TikuLocal()
            local.config_set({
                "submit": "true",
                "cover_rate": "0.8",
                "true_list": "对",
                "false_list": "错",
                "local_bank": qpath,
            })
            local.init_tiku()
            self.assertEqual(local.query({"id": "99", "title": "1. 测试本地优先级", "type": "single"}), "B")
            self.assertEqual(local.query_all([{"id": "99", "title": "1. 测试本地优先级", "type": "single"}]), ["B"])
            # 已移除的在线题库配置安全降级为禁用 DummyTiku
            removed = Tiku.get_tiku_from_config({"provider": "AI"})
            self.assertTrue(removed.DISABLE)

    def test_device_profile_isolation_proxy_alignment_lock_and_ip_guard(self):
        with tempfile.TemporaryDirectory() as td:
            pm = ProfileManager(profiles_dir=td)
            p1 = pm.get_or_create("13800138001", proxy_mode="direct")
            p2 = pm.get_or_create("13800138002", proxy_mode="custom", proxy_url="http://127.0.0.1:7891")
            # 同账号持久化一致
            p1_again = pm.get_or_create("13800138001")
            self.assertEqual(p1.to_dict(), p1_again.to_dict())
            self.assertNotEqual(p1.profile_id, p2.profile_id)
            self.assertIn("hardwareConcurrency", build_profile_init_script(p1))

            # direct 模式：SessionManager 禁用 env proxy，浏览器附加 --no-proxy-server
            SessionManager.set_active_profile(p1)
            self.assertEqual(SessionManager.get_proxy_config(), (False, ""))
            proxy_dict, direct_flag = browser_stealth._resolve_proxy_for_browser()
            self.assertIsNone(proxy_dict)
            self.assertTrue(direct_flag)
            self.assertIn("--no-proxy-server", browser_stealth.build_launch_args(direct_no_proxy=direct_flag))

            # custom proxy 模式：主会话、验证码、浏览器全通道一致
            SessionManager.set_active_profile(p2)
            self.assertEqual(SessionManager.get_proxy_config(), (False, "http://127.0.0.1:7891"))
            self.assertEqual(SessionManager.get_session().proxies.get("https"), "http://127.0.0.1:7891")
            cap = CxCaptcha("UA", "a=1", ocr=None)
            self.assertEqual(cap.s.proxies.get("https"), "http://127.0.0.1:7891")
            cap.close()
            proxy_dict2, direct_flag2 = browser_stealth._resolve_proxy_for_browser()
            self.assertEqual(proxy_dict2, {"server": "http://127.0.0.1:7891"})
            self.assertFalse(direct_flag2)

            # 账号互斥锁正常获取与释放
            lk = AccountProcessLock(td, p1.profile_id)
            ok, msg = lk.acquire()
            self.assertTrue(ok, msg)
            lk.release()

            # 出口 IP 预警：海外 IP + 同 IP 多账号聚集
            fake_sess = Mock()
            fake_sess.get.return_value = Mock(
                status_code=200,
                json=lambda: {"ip": "1.2.3.4", "country": "US", "region": "California", "org": "Cloud"},
            )
            g1 = check_exit_ip_guard(fake_sess, p1.profile_id, td)
            self.assertTrue(any("非中国大陆" in w for w in g1["warnings"]))
            g2 = check_exit_ip_guard(fake_sess, p2.profile_id, td)
            self.assertTrue(any("其他账号档案" in w for w in g2["warnings"]))

    def test_high_risk_bug_fixes(self):
        # 1. browser_video #chapterFaceState 必须带 :visible
        self.assertIn("#chapterFaceState:visible", browser_video._FACE_POP_SELECTORS)
        self.assertNotIn("#chapterFaceState", browser_video._FACE_POP_SELECTORS)

        # 2. study_document 缺 nodeId 不抛 IndexError
        cx = Chaoxing(account=Account("u", "p"))
        with patch.object(SessionManager, "get_session", return_value=Mock()):
            self.assertEqual(cx.study_document({"courseId": "1", "clazzId": "2"}, {"jobid": "j", "otherinfo": "bad", "jtoken": "t"}), StudyResult.ERROR)

        # 3. study_work tiku=None 不抛 AttributeError
        cx.tiku = None
        self.assertEqual(cx.study_work({}, {}, {}), StudyResult.ERROR)

        # 4. CxCaptcha.submitCaptcha 跳回 processVerify 判失败
        cap = CxCaptcha("UA", "a=1", ocr=None, use_env_proxy=False)
        cap.s = Mock()
        cap.s.get.return_value = Mock(status_code=302, headers={"Location": "/html/processVerify.ac"})
        self.assertFalse(cap.submitCaptcha("1234"))
        cap.s.get.return_value = Mock(status_code=302, headers={"Location": "/mooc-ans/ok"})
        self.assertTrue(cap.submitCaptcha("1234"))

        # 5. LiveProcessor 服务端未满 100% 不得假成功
        live = Mock(name="直播1")
        live.name = "直播1"
        live.get_status.return_value = {"temp": {"data": {"duration": 60, "timeLong": 0, "percentValue": 50}}}
        live.do_finish.return_value = True
        with patch("api.live.wait_or_cancel"):
            self.assertFalse(LiveProcessor.run_live(live))

    def test_exam_pause_on_low_cover_saves_draft_without_submit(self):
        bank = ExamBank.__new__(ExamBank)
        bank.by_title = {}
        bank._keys = []
        auto = ExamAutomator(bank, {
            "min_cover_rate": "0.9",
            "pause_on_low_cover": "true",
            "auto_submit": "true",
            "fill_missing": "true",
            "headless": "true",
        })
        fake_page = Mock()
        fake_page.url = "https://mooc1.chaoxing.com/exam/preview"
        fake_page.content.return_value = "<html></html>"
        fake_page.locator.return_value.count.return_value = 0
        fake_ctx = Mock()
        fake_ctx.new_page.return_value = fake_page
        fake_ctx.pages = [fake_page]
        sample_qs = [
            {"qid": "q1", "num": "1", "type": "单选题", "stem": "未知题1", "options": [{"label": "A", "text": "甲"}]},
            {"qid": "q2", "num": "2", "type": "单选题", "stem": "未知题2", "options": [{"label": "A", "text": "乙"}]},
        ]
        with patch.object(auto, "_enter_exam", return_value=(True, "")), \
                patch.object(auto, "_dismiss_continue"), \
                patch("api.exam.parse_preview_html", return_value=sample_qs), \
                patch.object(auto, "_record_missing") as mock_rec, \
                patch.object(auto, "_answer_preview", return_value=(True, "")), \
                patch.object(auto, "_submit_exam") as mock_sub:
            res = auto._run_attempt(fake_ctx, {"courseId": "1", "clazzId": "2", "cpi": "3", "title": "测试课"}, {"exam_id": "9", "title": "期末考"})
        self.assertEqual(res["status"], "paused_low_cover", msg=res)
        mock_rec.assert_called_once()
        mock_sub.assert_not_called()

    def test_captcha_api_client_parses_slider_response(self):
        client = CaptchaApiClient("http://127.0.0.1:6688")
        with patch.object(client, "_post_json", return_value={"ok": True, "x": 142}):
            self.assertEqual(client.solve_slider(b"t", b"b"), 142)

    def test_review_fixes_merged_video_and_look_adversarial(self):
        # 1. chaoxing_bank_merged.json 三库（含 video_answers）无损恢复
        with tempfile.TemporaryDirectory() as td:
            d1 = os.path.join(td, "src")
            d2 = os.path.join(td, "dst")
            os.makedirs(d1)
            os.makedirs(d2)
            s1 = BankStore(d1)
            s1.upsert_exam_entries([{"stem": "考试题一", "type": "单选题", "answer_texts": ["选项一"]}], refresh_exports=False)
            s1.upsert_video_answer("视频弹题一", "B")
            s1.export_index_files()

            s2 = BankStore(d2)
            res = s2.merge_external_bank(s1.merged_path)
            self.assertEqual(res["exam"], 1)
            self.assertEqual(res["video"], 1)
            self.assertEqual(s2.stats()["video_count"], 1)

        # 2. 显式正确答案含“分”“数”字正常提取，且无满分标注的多选部分分绝不被收割
        adv_html = """
        <div class="questionLi">
          <h3 class="mark_name">1. (简答题, 5.0 分) 简述系统类型</h3>
          <div class="mark_answer">
            <div>我的答案: 未知 正确答案: 分布式数据库系统 5.0 分</div>
          </div>
        </div>
        <div class="questionLi">
          <h3 class="mark_name">2. (多选题) 缺少满分标注的少选部分分</h3>
          <ul class="mark_letter"><li>A. 甲</li><li>B. 乙</li></ul>
          <div class="mark_answer">
            <div class="mark_key"><span class="stuAnswerContent">A</span></div>
            <div class="mark_score">1.0 分</div>
          </div>
        </div>
        """
        parsed = parse_exam_look_answers(adv_html)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["answer_texts"], ["分布式数据库系统"])

    def test_review_fixes_proxy_auth_session_clear_and_login_proxy(self):
        # 1. 带账密代理拆解为 Playwright 结构
        p = browser_stealth.parse_playwright_proxy("http://user%401:p%3Ass@10.0.0.8:8080")
        self.assertEqual(p, {"server": "http://10.0.0.8:8080", "username": "user@1", "password": "p:ss"})

        # 2. SessionManager.clear() 必须重置 _use_env_proxy=False
        SessionManager.set_use_env_proxy(True)
        self.assertEqual(SessionManager.get_proxy_config(), (True, ""))
        SessionManager.clear()
        self.assertEqual(SessionManager.get_proxy_config(), (False, ""))

        # 3. Chaoxing.login() 继承专属代理与档案 UA
        prof = generate_device_profile("acc_proxy_test", proxy_mode="custom", proxy_url="http://127.0.0.1:7899")
        SessionManager.set_active_profile(prof)
        ep = SessionManager.new_ephemeral_session()
        try:
            self.assertEqual(ep.proxies.get("https"), "http://127.0.0.1:7899")
            self.assertEqual(ep.headers.get("User-Agent"), prof.user_agent)
        finally:
            ep.close()

    def test_review_fixes_headful_reuse_playwright(self):
        # _retry_attempt_headful 直接复用外层 _playwright，不二次调用 sync_playwright()
        bank = ExamBank.__new__(ExamBank)
        bank.by_title = {}
        bank._keys = []
        auto = ExamAutomator(bank, {"headless": "true", "face_auto_capture": "true"})
        fake_pw = Mock()
        fake_browser = Mock()
        fake_ctx = Mock()
        auto._playwright = fake_pw
        orig_ctx = Mock()
        orig_ctx.cookies.return_value = [{"name": "_uid", "value": "123", "domain": ".chaoxing.com", "path": "/"}]
        with patch.object(auto, "launch", return_value=fake_browser) as mock_launch, \
                patch("api.browser_stealth.create_stealth_context", return_value=fake_ctx), \
                patch.object(auto, "_run_attempt", return_value={"status": "submitted", "score": "100"}) as mock_run:
            res = auto._retry_attempt_headful(orig_ctx, {"courseId": "1"}, {"exam_id": "2"})
        self.assertEqual(res["status"], "submitted")
        mock_launch.assert_called_once_with(fake_pw, headless=False)
        mock_run.assert_called_once()

    def test_review_fixes_atomic_lock_and_bank_reload(self):
        # 1. 同一账号二次争锁被阻止，释放后可再次获取
        with tempfile.TemporaryDirectory() as td:
            lk1 = AccountProcessLock(td, "acc_mutex")
            lk2 = AccountProcessLock(td, "acc_mutex")
            ok1, _ = lk1.acquire()
            self.assertTrue(ok1)
            ok2, msg2 = lk2.acquire()
            self.assertFalse(ok2)
            self.assertIn("运行中", msg2)
            lk1.release()
            ok3, _ = lk2.acquire()
            self.assertTrue(ok3)
            lk2.release()

            # 2. ExamBank.reload() 刷新内存新题
            ep = os.path.join(td, "exam_answers.json")
            with open(ep, "w", encoding="utf-8") as f:
                json.dump({"by_title": {"旧题": {"type": "单选题", "answer_texts": ["甲"]}}}, f, ensure_ascii=False)
            eb = ExamBank(ep)
            self.assertEqual(len(eb.by_title), 1)
            with open(ep, "w", encoding="utf-8") as f:
                json.dump({
                    "by_title": {
                        "旧题": {"type": "单选题", "answer_texts": ["甲"]},
                        "新收割题": {"type": "单选题", "answer_texts": ["乙"]},
                    }
                }, f, ensure_ascii=False)
            eb.reload()
            self.assertEqual(len(eb.by_title), 2)
            self.assertIn("新收割题", eb.by_title)

    def test_review_fixes_video_quiz_unified_bank_dir_and_no_root_pollution(self):
        from api.video_quiz import VideoQuizSolver
        with tempfile.TemporaryDirectory() as td:
            bdir = os.path.join(td, "unified_bank")
            os.makedirs(bdir)
            cx = Mock()
            cx.kwargs = {"bank_dir": bdir, "auto_harvest_bank": True}
            cx.tiku = None
            solver = VideoQuizSolver(cx, Mock(), {"courseId": "1", "clazzId": "2"}, {"objectid": "o"})
            solver._persist_video_answer("统一目录测试弹题", "A", {"A": "答案原文甲"}, "单选题")
            self.assertTrue(os.path.isfile(os.path.join(bdir, "answers.json")))
            self.assertTrue(os.path.isfile(os.path.join(bdir, "exam_answers.json")))
            # 重开新 solver 读取同一 bank_dir 能命中刚沉淀的弹题
            solver2 = VideoQuizSolver(cx, Mock(), {"courseId": "1", "clazzId": "2"}, {"objectid": "o"})
            self.assertEqual(solver2.bank.lookup("统一目录测试弹题"), "A")


if __name__ == "__main__":
    unittest.main()
