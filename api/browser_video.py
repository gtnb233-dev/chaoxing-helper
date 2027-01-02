# -*- coding: utf-8 -*-
"""真实有头浏览器视频托管与人脸识别联动模块。

适用于开启 startCapture=1 / playingCapture=1 人脸抓拍或禁倍速的课程：
1. 直接用去特征的有头 Edge/Chrome 打开真实章节页播放视频，所有 setlog、monitor 心跳与
   multimedia/log 均由超星官方前端播放器发出，消除协议模拟特征与 TLS 指纹分裂；
2. 不预授予摄像头权限，访问权限由用户在浏览器中决定；
3. 若未配摄像头或需要手机学习通扫码，自动置顶窗口并响铃提醒，待弹窗消失后自动续播；
4. 自动静音播放（1.0 倍速）并自动识别作答视频中途弹题。
"""
from __future__ import annotations

import random
import re
import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from loguru import logger

from api.scheduler import TaskCancelled, wait_or_cancel

STUDENT_COURSE_URL = (
    "https://mooc2-ans.chaoxing.com/mooc2-ans/mycourse/studentcourse"
    "?courseid={course_id}&clazzid={clazz_id}&cpi={cpi}&ut=s"
)
STUDY_PAGE_URL = (
    "https://mooc1.chaoxing.com/mycourse/studentstudy"
    "?chapterId={chapter_id}&courseId={course_id}&clazzid={clazz_id}&cpi={cpi}"
    "&enc={enc}&mooc2=1&hidetype=0&fanyaVersion=0"
)
TRANSFER_URL = (
    "https://mooc1.chaoxing.com/mycourse/transfer"
    "?moocId={course_id}&clazzid={clazz_id}&linkTime={link_time}&ut=s&refer={refer}"
)
_BROWSER_VIDEO_LOCK = threading.Lock()
_FACE_KEYWORDS = (
    "人脸识别",
    "人脸采集",
    "开始采集",
    "请正对摄像头",
    "扫码验证",
    "扫码识别",
    "重新识别",
    "面部识别",
)
_FACE_POP_SELECTORS = (
    ".faceCollectStartPop1:visible",
    ".faceRecognition_0:visible",
    ".faceRecognition_1:visible",
    ".faceRecognition_2:visible",
    "#faceRecognitionComparePop:visible",
    "#chapterFaceState:visible",
)
_STUDY_ERROR_KEYWORDS = (
    "enc校验失败",
    "参数错误",
    "章节id不可用",
    "无权限",
)
_FACE_BUTTON_SELECTORS = (
    'a:has-text("开始采集"):visible',
    'button:has-text("开始采集"):visible',
    'a:has-text("开始识别"):visible',
    'button:has-text("开始识别"):visible',
    'a:has-text("拍照"):visible',
    'button:has-text("拍照"):visible',
    'a:has-text("重新识别"):visible',
)


def detect_face_prompt(text: Any) -> bool:
    """判断页面或弹窗文本是否包含人脸识别/摄像头采集提示。"""
    s = str(text or "")
    if not s.strip():
        return False
    return any(kw in s for kw in _FACE_KEYWORDS)


def build_study_navigation_url(
    chapter_id: str,
    course_id: str,
    clazz_id: str,
    cpi: str,
    enc: str,
    *,
    link_time_ms: Optional[int] = None,
) -> str:
    """按超星 studentcourse.toOld() 逻辑构造带 enc 的 transfer 跳转 URL。"""
    refer_url = STUDY_PAGE_URL.format(
        chapter_id=str(chapter_id),
        course_id=str(course_id),
        clazz_id=str(clazz_id),
        cpi=str(cpi),
        enc=str(enc),
    )
    ts_ms = int(time.time() * 1000) if link_time_ms is None else int(link_time_ms)
    return TRANSFER_URL.format(
        course_id=str(course_id),
        clazz_id=str(clazz_id),
        link_time=ts_ms,
        refer=quote(refer_url, safe=""),
    )


def fetch_course_enc(session: Any, course_id: str, clazz_id: str, cpi: str) -> str:
    """从 studentcourse 页面实时获取课程章节跳转所需的 enc 校验值。"""
    from api.decode import extract_course_enc

    url = STUDENT_COURSE_URL.format(
        course_id=str(course_id),
        clazz_id=str(clazz_id),
        cpi=str(cpi),
    )
    try:
        resp = session.get(
            url,
            headers={"Referer": "https://mooc2-ans.chaoxing.com/mooc2-ans/visit/interaction"},
            timeout=15,
        )
        if getattr(resp, "status_code", 200) != 200:
            return ""
        return extract_course_enc(getattr(resp, "text", "") or "")
    except Exception as exc:
        logger.debug("[浏览器托管] 获取课程 enc 失败: {}", exc)
        return ""


def _detect_study_page_error(page: Any) -> str:
    """识别超星学习页错误提示（如 enc校验失败、参数错误），避免无意义干等超时。"""
    # 页面保留旧播放器时，也不能忽略新出现的拒绝提示。
    texts: List[str] = []
    for sel in (".font_top", "body"):
        try:
            loc = page.locator(sel)
            if loc.count() > 0:
                t = str(loc.first.inner_text(timeout=1500) or "").strip()
                if t:
                    texts.append(t)
        except Exception:
            continue
    combined = "\n".join(texts)
    if not combined:
        return ""
    for kw in _STUDY_ERROR_KEYWORDS:
        if kw in combined:
            return kw
    return ""


def _open_study_via_course_page(
    page: Any,
    student_course_url: str,
    course_id: str,
    chapter_id: str,
    clazz_id: str,
) -> bool:
    """兜底方案：在浏览器打开目录页并执行页面原生 toOld() 或点击章节项。"""
    try:
        page.goto(student_course_url, wait_until="domcontentloaded", timeout=60000)
        wait_or_cancel(2.0)
        triggered = page.evaluate(
            """({courseId, chapterId, clazzId}) => {
                if (typeof window.toOld === 'function') {
                    window.toOld(String(courseId), String(chapterId), String(clazzId), 0);
                    return 'toOld';
                }
                const el = document.getElementById('cur' + String(chapterId));
                if (el) {
                    el.click();
                    return 'click';
                }
                return '';
            }""",
            {"courseId": str(course_id), "chapterId": str(chapter_id), "clazzId": str(clazz_id)},
        )
        if not triggered:
            return False
        try:
            page.wait_for_url("**/mycourse/studentstudy**", timeout=30000)
        except Exception:
            pass
        wait_or_cancel(3.0)
        return True
    except TaskCancelled:
        raise
    except Exception as exc:
        logger.debug("[浏览器托管] 通过目录页兜底跳转失败: {}", exc)
        return False


def _switch_to_job_card_tab(page: Any, job: dict, object_id: str) -> None:
    """若目标视频不在默认第 0 个卡片 tab，按 cardid 或索引自动切换到对应 tab。"""
    card_id = str(job.get("_card_id") or "").strip()
    try:
        card_num = int(job.get("_card_num") or 0)
    except (TypeError, ValueError):
        card_num = 0
    if not card_id and card_num <= 0:
        return
    vstate = _ensure_video_playing(page, object_id)
    if vstate.get("found"):
        return
    try:
        tabs = page.locator("#prev_tab .prev_ul li")
        count = tabs.count()
        if count <= 1:
            return
        clicked = False
        if card_id:
            target = page.locator(f'#prev_tab .prev_ul li[cardid="{card_id}"]')
            if target.count() > 0:
                target.first.click(timeout=2500)
                clicked = True
        if not clicked and 0 <= card_num < count:
            tabs.nth(card_num).click(timeout=2500)
            clicked = True
        if clicked:
            wait_or_cancel(1.5)
    except TaskCancelled:
        raise
    except Exception as exc:
        logger.debug("[浏览器托管] 切换卡片 tab 跳过: {}", exc)


def _beep_alert() -> None:
    try:
        import winsound
        winsound.Beep(1000, 350)
    except Exception:
        pass


def _all_frames(page: Any) -> List[Any]:
    out = [page]
    try:
        for fr in page.frames:
            if fr not in out:
                out.append(fr)
    except Exception:
        pass
    return out


def _find_face_prompt(page: Any) -> Optional[Any]:
    """扫描主页面与各 iframe，定位当前可见的人脸识别弹窗所在 frame/page。"""
    for target in _all_frames(page):
        for sel in _FACE_POP_SELECTORS:
            try:
                if target.locator(sel).count():
                    return target
            except Exception:
                continue
        try:
            body_text = target.locator("body").inner_text(timeout=1200)
        except Exception:
            continue
        if detect_face_prompt(body_text):
            # 仅在确实存在可见弹窗/按钮时判定为激活的人脸拦截，避免页面静态文字误判
            for btn_sel in _FACE_BUTTON_SELECTORS:
                try:
                    if target.locator(btn_sel).count():
                        return target
                except Exception:
                    continue
            try:
                if target.locator('[class*="face"]:visible, [id*="face"]:visible').count():
                    return target
            except Exception:
                continue
    return None


def _try_auto_click_face(target: Any) -> bool:
    for sel in _FACE_BUTTON_SELECTORS:
        try:
            loc = target.locator(sel)
            if loc.count():
                loc.first.click(timeout=2500)
                return True
        except Exception:
            continue
    return False


def _try_solve_inline_quiz(page: Any, chaoxing: Any) -> bool:
    """检测并自动作答视频播放器内的可见弹题弹窗。"""
    from api.video_quiz import _get_cached_bank, normalize_stem

    bank = _get_cached_bank()
    tiku = getattr(chaoxing, "tiku", None) if chaoxing is not None else None
    for target in _all_frames(page):
        try:
            quiz_loc = target.locator(".ans-videoquiz:visible, .tkTopic:visible")
            if not quiz_loc.count():
                continue
            stem_el = target.locator(".ans-videoquiz-title:visible, .tkTopic_title:visible")
            stem = stem_el.first.inner_text(timeout=1500).strip() if stem_el.count() else ""
            if not stem:
                continue
            opt_loc = target.locator(".ans-videoquiz-opt:visible, .tkTopic ul li:visible")
            count = opt_loc.count()
            if count <= 0:
                continue
            letters: List[str] = []
            descs = {}
            for idx in range(count):
                txt = opt_loc.nth(idx).inner_text(timeout=1000).strip()
                m = re.match(r"^\s*([A-Ha-h])\s*[.、．:：)）]?\s*(.*)$", txt, re.S)
                if m:
                    lab, body = m.group(1).upper(), m.group(2).strip()
                else:
                    lab, body = chr(65 + idx), txt
                letters.append(lab)
                descs[lab] = body

            raw_ans = bank.lookup(stem)
            if raw_ans is None and tiku is not None and not getattr(tiku, "DISABLE", False):
                opts_text = "\n".join(f"{l} {descs[l]}" for l in letters)
                inferred_type = "single"
                try:
                    if target.locator(".ans-videoquiz input[type='checkbox']:visible, .tkTopic input[type='checkbox']:visible").count() > 0 or "多选" in stem:
                        inferred_type = "multiple"
                    elif len(letters) == 2 and all(descs[l] in ("对", "错", "正确", "错误") for l in letters):
                        inferred_type = "judgement"
                except Exception:
                    pass
                raw_ans = tiku.query({"title": stem, "type": inferred_type, "options": opts_text})

            chosen: List[str] = []
            if raw_ans:
                s = str(raw_ans).strip()
                if re.fullmatch(r"[A-Za-z\s,，、;；/|]+", s):
                    chosen = [ch.upper() for ch in re.findall(r"[A-Za-z]", s) if ch.upper() in letters]
                else:
                    norm_s = normalize_stem(s)
                    for l in letters:
                        if norm_s and (norm_s in normalize_stem(descs[l]) or normalize_stem(descs[l]) in norm_s):
                            chosen.append(l)
            if not chosen and letters:
                chosen = [letters[0]]

            for idx, lab in enumerate(letters):
                if lab in chosen:
                    try:
                        opt_loc.nth(idx).click(timeout=2000)
                    except Exception:
                        pass
            wait_or_cancel(random.uniform(0.6, 1.5))
            submit = target.locator(
                ".ans-videoquiz-submit:visible, a:has-text('提交'):visible, button:has-text('提交'):visible"
            )
            if submit.count():
                submit.first.click(timeout=2000)
                logger.info("浏览器托管视频已自动作答弹题: {} -> {}", stem[:40], ",".join(chosen))
                return True
        except TaskCancelled:
            raise
        except Exception as exc:
            logger.debug("浏览器弹题自动作答跳过: {}", exc)
    return False


def _find_target_video_frame(page: Any, object_id: str, job_id: str = "") -> Optional[Any]:
    """在 knowledge/cards 内按 iframe[data] 精确定位目标视频子 frame，避免多视频卡片误判。"""
    if not (object_id or job_id):
        return None
    for target in _all_frames(page):
        try:
            url = getattr(target, "url", "") or ""
            if "knowledge/cards" not in url:
                continue
            iframes = target.locator(".ans-attach-ct iframe")
            cnt = iframes.count()
            for idx in range(cnt):
                fr_loc = iframes.nth(idx)
                data_attr = str(fr_loc.get_attribute("data") or "")
                if (object_id and object_id in data_attr) or (job_id and job_id in data_attr):
                    el = fr_loc.element_handle(timeout=1000)
                    if el is not None:
                        cf = el.content_frame()
                        if cf is not None:
                            return cf
        except Exception:
            continue
    return None


def _ensure_video_playing(page: Any, object_id: str, job_id: str = "") -> dict:
    """在所有 iframe 中查找目标视频，静音锁定 1.0 倍速，暂停时自动恢复播放并返回状态。"""
    best = {"found": False, "ended": False, "currentTime": 0.0, "duration": 0.0, "paused": True}
    exact_frame = _find_target_video_frame(page, object_id, job_id)
    candidates = [exact_frame] if exact_frame is not None else _all_frames(page)
    for target in candidates:
        try:
            url = getattr(target, "url", "") or ""
            if exact_frame is None:
                is_video_frame = ("video" in url.lower()) or ("audio" in url.lower()) or (object_id and object_id in url)
                if not is_video_frame:
                    has_v = target.locator("video").count() > 0
                    if not has_v:
                        continue
            state = target.evaluate(
                """() => {
                    const v = document.querySelector('video');
                    if (!v) return {found: false};
                    try { v.muted = true; } catch (e) {}
                    try { if (v.playbackRate !== 1) v.playbackRate = 1.0; } catch (e) {}
                    if (v.paused && !v.ended) {
                        const btn = document.querySelector('.vjs-big-play-button, .vjs-play-control');
                        if (btn && btn.offsetParent !== null) {
                            try { btn.click(); } catch (e) {}
                        }
                        try { const p = v.play(); if (p && p.catch) p.catch(() => {}); } catch (e) {}
                    }
                    return {
                        found: true,
                        ended: Boolean(v.ended),
                        paused: Boolean(v.paused),
                        currentTime: Number(v.currentTime || 0),
                        duration: Number(v.duration || 0)
                    };
                }"""
            )
            if isinstance(state, dict) and state.get("found"):
                best = state
                if exact_frame is not None or (object_id and object_id in url):
                    return best
        except Exception:
            continue
    return best


def _is_job_finished_in_dom(page: Any, object_id: str, job_id: str) -> bool:
    """检测章节 cards iframe 内对应视频任务点是否已标记 ans-job-finished。"""
    for target in _all_frames(page):
        try:
            url = getattr(target, "url", "") or ""
            if "knowledge/cards" not in url:
                continue
            finished = target.evaluate(
                """({oid, jid}) => {
                    const wraps = document.querySelectorAll('.ans-attach-ct');
                    for (const w of wraps) {
                        const fr = w.querySelector('iframe');
                        const data = fr ? (fr.getAttribute('data') || '') : '';
                        const hit = (oid && data.includes(oid)) || (jid && data.includes(jid));
                        if (hit && w.classList.contains('ans-job-finished')) {
                            return true;
                        }
                    }
                    return false;
                }""",
                {"oid": object_id, "jid": job_id},
            )
            if finished:
                return True
        except Exception:
            continue
    return False


def study_video_in_browser(
    chaoxing: Any,
    session: Any,
    course: dict,
    job: dict,
    job_info: dict,
    *,
    point: Optional[dict] = None,
    course_enc: str = "",
    browser_channel: str = "msedge",
    headless: bool = True,
    face_auto_capture: bool = True,
    face_wait_timeout: int = 600,
    estimated_duration: int = 1800,
    auto_switch_headful_on_face: bool = False,
    out_state: Optional[Dict[str, Any]] = None,
) -> bool:
    """使用去特征浏览器托管播放单个视频；默认静默后台运行（headless=True），可按需切换前台。"""
    from playwright.sync_api import sync_playwright
    from api.browser_stealth import create_stealth_context, launch_browser_with_fallback
    from api.exam import cookies_from_session

    def _mark_reason(reason: str) -> None:
        if isinstance(out_state, dict):
            out_state["reason"] = reason

    cookies = cookies_from_session(session)
    if not cookies:
        logger.warning("[浏览器托管] 会话无可用 Cookie，无法启动浏览器挂机")
        _mark_reason("page_error")
        return False

    chapter_id = str((point or {}).get("id") or job_info.get("knowledgeid") or "")
    course_id = str(course.get("courseId") or "")
    clazz_id = str(course.get("clazzId") or "")
    cpi = str(course.get("cpi") or job_info.get("cpi") or "")
    if not (chapter_id and course_id and clazz_id and cpi):
        logger.warning("[浏览器托管] 缺少章节/课程参数，已停止")
        _mark_reason("page_error")
        return False

    cache = getattr(chaoxing, "_course_enc_cache", None)
    enc = str(course_enc or "").strip()
    if not enc and isinstance(cache, dict):
        enc = str(cache.get((course_id, clazz_id)) or "").strip()
    if not enc:
        enc = fetch_course_enc(session, course_id, clazz_id, cpi)
        if enc and isinstance(cache, dict):
            cache[(course_id, clazz_id)] = enc

    student_course_url = STUDENT_COURSE_URL.format(
        course_id=course_id,
        clazz_id=clazz_id,
        cpi=cpi,
    )
    object_id = str(job.get("objectid") or "")
    job_id = str(job.get("jobid") or "")
    video_name = str(job.get("name") or object_id or "视频")

    with _BROWSER_VIDEO_LOCK:
        try:
            with sync_playwright() as p:
                use_headless = bool(headless)
                switched_to_headful = False
                while True:
                    browser = None
                    context = None
                    need_reopen_headful = False
                    try:
                        browser = launch_browser_with_fallback(
                            p, preferred_channel=browser_channel, headless=use_headless
                        )
                        context = create_stealth_context(
                            browser,
                            cookies,
                            headless=use_headless,
                            grant_camera=bool(face_auto_capture),
                        )
                        page = context.new_page()
                        mode_tag = "静默后台浏览器" if use_headless else "前台浏览器"
                        logger.info("[{}] 正在播放视频: {} (1.0x 静音)", mode_tag, video_name)
                        if enc:
                            nav_url = build_study_navigation_url(
                                chapter_id, course_id, clazz_id, cpi, enc
                            )
                            response = page.goto(
                                nav_url,
                                wait_until="domcontentloaded",
                                timeout=60000,
                                referer=student_course_url,
                            )
                            if response is None or response.ok is False:
                                logger.error("[浏览器托管] 页面请求未成功，已停止")
                                _mark_reason("page_error")
                                return False
                            wait_or_cancel(3.5)
                            err_msg = _detect_study_page_error(page)
                        else:
                            err_msg = "缺少课程 enc 参数"

                        if err_msg:
                            logger.error("[浏览器托管] 学习页打开失败（{}），已停止", err_msg)
                            _mark_reason("page_error")
                            return False

                        _switch_to_job_card_tab(page, job, object_id)

                        start_ts = time.monotonic()
                        max_run_sec = max(300, int(estimated_duration or 1800) + 420)
                        face_start: Optional[float] = None
                        ended_at: Optional[float] = None
                        auto_clicked_face = False
                        warned_face = False
                        last_cli_progress_at = 0.0
                        last_video_pos: float = -1.0
                        last_video_advance_at: float = start_ts
                        stall_nudge_done = False
                        reload_used = 0

                        while True:
                            wait_or_cancel(2.0)
                            err_msg = _detect_study_page_error(page)
                            if err_msg:
                                logger.error("[浏览器托管] 学习页异常（{}），已停止", err_msg)
                                _mark_reason("page_error")
                                return False
                            face_target = _find_face_prompt(page)
                            now = time.monotonic()
                            if now - start_ts >= max_run_sec:
                                logger.warning("[浏览器托管] 视频《{}》等待超时，未确认完成", video_name)
                                _mark_reason("max_run_timeout")
                                return False

                            # 以首次提示时刻计算连续等待时间，包含轮询间隔与弹窗操作。
                            if face_start is not None and face_wait_timeout > 0 and now - face_start >= face_wait_timeout:
                                logger.error("[浏览器托管] 人脸识别等待超时: {}", video_name)
                                _mark_reason("face_timeout")
                                return False
                            if face_target is not None:
                                # 人脸弹窗等待期间暂停停滞计时，避免过脸完成后立刻误判 90s 卡滞重载页面
                                last_video_advance_at = now
                                stall_nudge_done = False
                                if use_headless and auto_switch_headful_on_face and not switched_to_headful:
                                    _sync_cookies_to_session(context, session)
                                    cookies = cookies_from_session(session)
                                    logger.warning(
                                        "[人脸验证] 《{}》触发人脸识别，正在从静默后台自动弹出前台浏览器供你手动过脸...",
                                        video_name,
                                    )
                                    need_reopen_headful = True
                                    break
                                if face_start is None:
                                    face_start = now
                                    ended_at = None
                                if face_auto_capture and not auto_clicked_face:
                                    auto_clicked_face = True
                                    if _try_auto_click_face(face_target):
                                        logger.info("[浏览器托管] 检测到人脸识别弹窗，已自动点击采集/识别（请确保摄像头或 OBS 虚拟摄像头已开启）")
                                        wait_or_cancel(4.0)
                                        continue
                                if not warned_face:
                                    warned_face = True
                                    _beep_alert()
                                    try:
                                        page.bring_to_front()
                                    except Exception:
                                        pass
                                    logger.warning(
                                        "[人脸验证] 《{}》弹出人脸识别，请在弹出的浏览器窗口中手动完成拍照/扫码验证（最长等待 {} 秒）",
                                        video_name, face_wait_timeout,
                                    )
                                continue
                            else:
                                if face_start is not None:
                                    last_video_advance_at = now
                                    stall_nudge_done = False
                                face_start = None
                                auto_clicked_face = False
                                warned_face = False

                            # 2. 完成判定（DOM 绿点优先）
                            if _is_job_finished_in_dom(page, object_id, job_id):
                                _sync_cookies_to_session(context, session)
                                wait_or_cancel(random.uniform(3.0, 5.0))
                                logger.info("[浏览器托管] 视频《{}》已完成（平台任务点已绿）", video_name)
                                _mark_reason("finished")
                                return True

                            # 3. 视频中途弹题自动作答
                            _try_solve_inline_quiz(page, chaoxing)

                            # 4. 确保静音 1.0x 播放并在命令行单行原地更新进度（不刷屏 + 停滞自愈）
                            vstate = _ensure_video_playing(page, object_id, job_id)
                            if vstate.get("found"):
                                cur_f = float(vstate.get("currentTime") or 0.0)
                                if cur_f > last_video_pos + 0.5:
                                    last_video_pos = cur_f
                                    last_video_advance_at = now
                                    stall_nudge_done = False
                                elif not vstate.get("ended"):
                                    stalled_sec = now - last_video_advance_at
                                    if stalled_sec >= 45.0 and not stall_nudge_done:
                                        stall_nudge_done = True
                                        try:
                                            _try_solve_inline_quiz(page, chaoxing)
                                            for fr in _all_frames(page):
                                                fr.evaluate(
                                                    """() => {
                                                        const v = document.querySelector('video');
                                                        if (v && !v.ended) {
                                                            try { v.muted = true; v.play(); } catch (e) {}
                                                        }
                                                    }"""
                                                )
                                        except Exception:
                                            pass
                                    elif stalled_sec >= 90.0:
                                        if reload_used < 1:
                                            reload_used += 1
                                            logger.warning("[浏览器托管] 视频《{}》进度停滞 90s，自动重载页面续播", video_name)
                                            try:
                                                page.reload(wait_until="domcontentloaded", timeout=45000)
                                                wait_or_cancel(3.0)
                                                _switch_to_job_card_tab(page, job, object_id)
                                                last_video_advance_at = time.monotonic()
                                                stall_nudge_done = False
                                                continue
                                            except Exception:
                                                pass
                                        logger.warning("[浏览器托管] 视频《{}》播放持续停滞，退出浏览器托管并交由协议引擎接续", video_name)
                                        _mark_reason("stalled")
                                        return False
                            if vstate.get("found") and (now - last_cli_progress_at >= 5.0):
                                last_cli_progress_at = now
                                cur_t = int(vstate.get("currentTime") or 0)
                                tot_t = int(vstate.get("duration") or estimated_duration or 0)
                                pct = min(100.0, (cur_t / tot_t * 100.0)) if tot_t > 0 else 0.0
                                bar_w = 20
                                filled = int(pct / 100.0 * bar_w)
                                bar = "#" * filled + "-" * (bar_w - filled)
                                mode_tag = "静默后台进度" if use_headless else "浏览器进度"
                                from api.logger import emit_inline_progress
                                emit_inline_progress(
                                    f"[{mode_tag}] {video_name} |{bar}| {pct:5.1f}% "
                                    f"({cur_t // 60:02d}:{cur_t % 60:02d}/{tot_t // 60:02d}:{tot_t % 60:02d})"
                                )
                            if vstate.get("ended"):
                                if ended_at is None:
                                    ended_at = time.monotonic()
                                elif time.monotonic() - ended_at >= 5.0:
                                    logger.warning("[浏览器托管] 播放结束但平台未确认完成，将自动切换协议接续确认: {}", video_name)
                                    _mark_reason("ended_unconfirmed")
                                    return False
                            else:
                                ended_at = None
                    finally:
                        try:
                            from api.logger import clear_inline_progress
                            clear_inline_progress()
                        except Exception:
                            pass
                        if context is not None:
                            try:
                                context.close()
                            except Exception:
                                pass
                        if browser is not None:
                            try:
                                browser.close()
                            except Exception:
                                pass
                    if need_reopen_headful:
                        use_headless = False
                        switched_to_headful = True
                        continue
                    return False
        except TaskCancelled:
            raise
        except Exception as exc:
            logger.warning("[浏览器托管] 运行异常 ({})，已停止", type(exc).__name__)
            _mark_reason("exception")
            return False


def _sync_cookies_to_session(context: Any, session: Any) -> None:
    """将浏览器完成人脸核验后的最新超星 Cookie 去重同步回命令行会话与全局 SessionManager。"""
    try:
        browser_cookies = context.cookies()
    except Exception:
        return
    if not isinstance(browser_cookies, (list, tuple)) or not browser_cookies:
        return
    jar = getattr(session, "cookies", None)
    if jar is None:
        return

    time_fn = getattr(time, "time", None)
    now_ts = float(time_fn()) if callable(time_fn) else 0.0
    # 仅保留 chaoxing.com 相关域且未过期的 Cookie，按 name 去重避免 RequestsCookieJar 抛 CookieConflictError
    merged: Dict[str, Tuple[int, str, str, str]] = {}
    for ck in browser_cookies:
        if not isinstance(ck, dict):
            continue
        name = str(ck.get("name") or "").strip()
        value = ck.get("value")
        if not name or value is None:
            continue
        domain = str(ck.get("domain") or "").strip().lower()
        if domain and not (domain == "chaoxing.com" or domain.endswith(".chaoxing.com")):
            continue
        expires = ck.get("expires")
        try:
            if now_ts > 0 and expires is not None and float(expires) > 0 and float(expires) < now_ts:
                continue
        except (TypeError, ValueError):
            pass
        norm_domain = domain or ".chaoxing.com"
        path = str(ck.get("path") or "/")
        priority = (2 if norm_domain == ".chaoxing.com" else 1) + (1 if path == "/" else 0)
        prev = merged.get(name)
        if prev is None or priority >= prev[0]:
            merged[name] = (priority, str(value), norm_domain, path)

    if not merged:
        return

    for name, (_, val, norm_domain, path) in merged.items():
        try:
            stale = [(c.domain, c.path) for c in list(jar) if c.name == name]
            for dom, pth in stale:
                try:
                    jar.clear(domain=dom, path=pth, name=name)
                except Exception:
                    pass
        except Exception:
            pass
        try:
            jar.set(name, val, domain=norm_domain, path=path)
        except Exception:
            try:
                jar.set(name, val)
            except Exception:
                pass

    try:
        from api.cookies import SessionManager
        SessionManager.replace(jar)
    except Exception:
        pass


def verify_start_face_and_handoff(
    chaoxing: Any,
    session: Any,
    course: Dict[str, Any],
    job: Dict[str, Any],
    job_info: Dict[str, Any],
    *,
    course_enc: str = "",
    browser_channel: str = "msedge",
    headless: bool = True,
    face_auto_capture: bool = False,
    face_wait_timeout: int = 300,
    initial_probe_seconds: float = 12.0,
    out_state: Optional[Dict[str, Any]] = None,
) -> str:
    """仅起播人脸场景（startCapture / chapterCapture，且无播中随机抓拍）：
    先按 headless 模式探活；若真的弹出人脸弹窗且当前为静默无头模式，立即自动切为前台有头浏览器让用户手动过脸；
    验证通过（或未触发弹窗）后同步去重 Cookie 并立即关闭浏览器，切回命令行协议继续播完视频。

    返回值:
      - "finished": 任务点在浏览器内已确认完成（绿点）
      - "handoff": 起播人脸已通过（或未触发拦截），浏览器已关闭，可安全切回命令行协议继续跑
      - "failed": 页面校验异常或人脸等待超时，需要停止止损
    """
    from playwright.sync_api import sync_playwright
    from api.browser_stealth import create_stealth_context, launch_browser_with_fallback
    from api.exam import cookies_from_session

    cookies = cookies_from_session(session)
    course_id = str(course.get("courseId") or "")
    clazz_id = str(course.get("clazzId") or "")
    cpi = str(job_info.get("cpi") or course.get("cpi") or "")
    chapter_id = str(job_info.get("knowledgeid") or "")
    if not (course_id and clazz_id and chapter_id and cpi):
        logger.warning("[人脸验证] 缺少课程/章节/cpi 参数，无法唤起起播人脸验证页面")
        return "failed"

    cache = getattr(chaoxing, "_course_enc_cache", None)
    enc = str(course_enc or "").strip()
    if not enc and isinstance(cache, dict):
        enc = str(cache.get((course_id, clazz_id)) or "").strip()
    if not enc:
        enc = fetch_course_enc(session, course_id, clazz_id, cpi)
        if enc and isinstance(cache, dict):
            cache[(course_id, clazz_id)] = enc

    student_course_url = STUDENT_COURSE_URL.format(
        course_id=course_id,
        clazz_id=clazz_id,
        cpi=cpi,
    )
    object_id = str(job.get("objectid") or "")
    job_id = str(job.get("jobid") or "")
    video_name = str(job.get("name") or object_id or "视频")

    with _BROWSER_VIDEO_LOCK:
        try:
            with sync_playwright() as p:
                use_headless = bool(headless)
                switched_to_headful = False
                max_pos = 0.0
                while True:
                    browser = None
                    context = None
                    need_reopen_headful = False
                    try:
                        browser = launch_browser_with_fallback(
                            p, preferred_channel=browser_channel, headless=use_headless
                        )
                        context = create_stealth_context(
                            browser,
                            cookies,
                            headless=use_headless,
                            grant_camera=bool(face_auto_capture),
                        )
                        page = context.new_page()
                        logger.info(
                            "[人脸验证] 检测到起播人脸检查，正在{}探活: {}（验证通过/未触发后立即关闭并回命令行）",
                            "静默后台" if use_headless else "前台浏览器",
                            video_name,
                        )
                        if enc:
                            nav_url = build_study_navigation_url(
                                chapter_id, course_id, clazz_id, cpi, enc
                            )
                            response = page.goto(
                                nav_url,
                                wait_until="domcontentloaded",
                                timeout=60000,
                                referer=student_course_url,
                            )
                            if response is None or response.ok is False:
                                logger.error("[人脸验证] 学习页请求未成功，已停止")
                                return "failed"
                            wait_or_cancel(3.0)
                            err_msg = _detect_study_page_error(page)
                        else:
                            err_msg = "缺少课程 enc 参数"

                        if err_msg:
                            logger.error("[人脸验证] 学习页打开失败（{}），已停止", err_msg)
                            return "failed"

                        _switch_to_job_card_tab(page, job, object_id)

                        def _probe_video_pos() -> dict:
                            nonlocal max_pos
                            st = _ensure_video_playing(page, object_id, job_id) or {}
                            try:
                                ct = float(st.get("currentTime") or 0.0)
                                if ct > max_pos:
                                    max_pos = ct
                            except (TypeError, ValueError):
                                pass
                            return st

                        # 主动轻触起播以尽快触发起播人脸弹窗
                        _probe_video_pos()

                        probe_start = time.monotonic()
                        saw_face = False
                        face_start: Optional[float] = None
                        clear_since: Optional[float] = None
                        auto_clicked_face = False
                        warned_face = False

                        while True:
                            wait_or_cancel(1.5)
                            err_msg = _detect_study_page_error(page)
                            if err_msg:
                                logger.error("[人脸验证] 学习页异常（{}），已停止", err_msg)
                                return "failed"

                            if _is_job_finished_in_dom(page, object_id, job_id):
                                _sync_cookies_to_session(context, session)
                                logger.info("[人脸验证] 视频《{}》在浏览器内已确认完成，关闭浏览器", video_name)
                                return "finished"

                            now = time.monotonic()
                            face_target = _find_face_prompt(page)
                            if face_target is not None:
                                if use_headless and not switched_to_headful:
                                    _sync_cookies_to_session(context, session)
                                    cookies = cookies_from_session(session)
                                    logger.warning(
                                        "[人脸验证] 视频《{}》触发起播人脸，正在从静默后台自动弹出前台浏览器供你手动过脸...",
                                        video_name,
                                    )
                                    need_reopen_headful = True
                                    break
                                saw_face = True
                                clear_since = None
                                if face_start is None:
                                    face_start = now
                                if face_wait_timeout > 0 and now - face_start >= face_wait_timeout:
                                    logger.error("[人脸验证] 起播人脸等待超时（{} 秒）: {}", face_wait_timeout, video_name)
                                    return "failed"
                                if face_auto_capture and not auto_clicked_face:
                                    auto_clicked_face = True
                                    if _try_auto_click_face(face_target):
                                        logger.info("[人脸验证] 已尝试点击采集按钮，等待核验结果...")
                                        wait_or_cancel(3.5)
                                        continue
                                if not warned_face:
                                    warned_face = True
                                    _beep_alert()
                                    try:
                                        page.bring_to_front()
                                    except Exception:
                                        pass
                                    logger.warning(
                                        "[人脸验证] 视频《{}》需要手动过人脸，请在弹出的浏览器窗口中完成拍照/扫码验证（通过后自动关闭浏览器并切回命令行，最长等待 {} 秒）",
                                        video_name,
                                        face_wait_timeout,
                                    )
                                continue

                            # 当前未检测到人脸弹窗
                            if saw_face:
                                vstate = _probe_video_pos()
                                if clear_since is None:
                                    clear_since = now
                                elif now - clear_since >= 4.0:
                                    _sync_cookies_to_session(context, session)
                                    if isinstance(out_state, dict):
                                        out_state["current_time"] = max_pos
                                        out_state["video_found"] = bool(vstate.get("found"))
                                    logger.info(
                                        "[人脸验证] 视频《{}》起播人脸验证已通过（当前 {:.0f}s），关闭浏览器并切回命令行协议继续学习",
                                        video_name,
                                        max_pos,
                                    )
                                    return "handoff"
                            else:
                                # 观察 initial_probe_seconds 秒仍未弹人脸，说明本小节无需再次过脸，直接回命令行
                                if now - probe_start >= max(3.0, float(initial_probe_seconds)):
                                    vstate = _probe_video_pos()
                                    _sync_cookies_to_session(context, session)
                                    if isinstance(out_state, dict):
                                        out_state["current_time"] = max_pos
                                        out_state["video_found"] = bool(vstate.get("found"))
                                    logger.info(
                                        "[人脸验证] 视频《{}》起播未触发人脸弹窗（当前 {:.0f}s），关闭浏览器并切回命令行协议继续学习",
                                        video_name,
                                        max_pos,
                                    )
                                    return "handoff"
                    finally:
                        if context is not None:
                            try:
                                context.close()
                            except Exception:
                                pass
                        if browser is not None:
                            try:
                                browser.close()
                            except Exception:
                                pass
                    if need_reopen_headful:
                        use_headless = False
                        switched_to_headful = True
                        continue
                    return "failed"
        except TaskCancelled:
            raise
        except Exception as exc:
            logger.warning("[人脸验证] 起播人脸唤起异常 ({})，已停止", type(exc).__name__)
            return "failed"
