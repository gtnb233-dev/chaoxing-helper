# -*- coding: utf-8 -*-
"""专题阅读(readjobv2)任务处理。

部分课程的阅读任务点没有顶层 jobid（只有 property._jobid），
旧的 /ananas/job/readv2 接口会返回「无效的请求参数」。这类任务需要在
专题阅读门户中阅读，平台按当天阅读时长统计，并在次日回填完成状态。
本模块用 Playwright 打开门户、启动 addPoint.js 的阅读心跳并模拟滚动，
以记录当天的阅读时长。未安装 Playwright 或打开失败时返回 False，由调用方
记录明确的手动阅读提示。
"""
import os
import random
import re
import threading
import time

from loguru import logger

from api.scheduler import TaskCancelled, wait_or_cancel

PREVIEW_URL = "https://mooc1.chaoxing.com/mooc-ans/readv2job/preview"
PORTAL_BASE = "https://mooc1.chaoxing.com/mooc-ans/zt/portal/"
DEFAULT_WAIT_SECONDS = 60
_BROWSER_LOCK = threading.Lock()


def build_preview_params(course, job, job_info):
    """构造 readjobv2/preview 的查询参数。"""
    return {
        "jobid": job.get("read_jobid", "") or "",
        "djobid": job.get("djobid") or job.get("jobid") or "",
        "type": "read",
        "knowledgeid": str(job_info.get("knowledgeid") or ""),
        "ut": "s",
        "isphone": "false",
        "clazzId": str(course.get("clazzId") or ""),
        "enc": job.get("enc", ""),
        "utenc": "undefined",
        "courseid": str(course.get("courseId") or ""),
    }


def extract_portal(html):
    """从 readjobv2/show 页面中提取专题阅读门户参数；找不到返回 None。"""
    if not html:
        return None
    m = re.search(
        r'id\s*=\s*"([^"]+)"\s*;\s*lookUrl\s*=\s*_HOST_CP2_\s*\+\s*"/zt/portal/"',
        html,
    )
    if not m:
        return None
    portal_id = m.group(1)
    from_m = re.search(r'var\s+from\s*=\s*"([^"]*)"', html)
    rtag_m = re.search(r'var\s+rtag\s*=\s*"([^"]*)"', html)
    fromv2_m = re.search(r'var\s+_fromV2_\s*=\s*"([^"]*)"', html)
    from_val = from_m.group(1) if from_m else ""
    rtag = rtag_m.group(1) if rtag_m else ""
    fromv2 = fromv2_m.group(1) if fromv2_m else ""
    url = f"{PORTAL_BASE}{portal_id}?_from_={from_val}&rtag={rtag}&_fromV2_={fromv2}"
    return {
        "portal_id": portal_id,
        "from": from_val,
        "rtag": rtag,
        "fromV2": fromv2,
        "url": url,
    }


def _launch_browser(p, browser_channel=None):
    from api.browser_stealth import launch_browser_with_fallback
    return launch_browser_with_fallback(p, preferred_channel=browser_channel or "msedge", headless=True)


def open_special_read(session, course, job, job_info, wait_seconds=None, browser_channel=None):
    """打开专题阅读门户并记录当天阅读时长。

    返回 True 表示已成功发送至少一次阅读打点；False 表示无法记录
    （未安装 Playwright、找不到门户或未触发打点），调用方应记录提示。
    """
    if wait_seconds is None:
        try:
            wait_seconds = int(os.environ.get("CHAOXING_SPECIAL_READ_SECONDS", str(DEFAULT_WAIT_SECONDS)))
        except ValueError:
            wait_seconds = DEFAULT_WAIT_SECONDS
    wait_seconds = max(10, int(wait_seconds))

    params = build_preview_params(course, job, job_info)
    try:
        resp = session.get(PREVIEW_URL, params=params, timeout=25)
        resp.raise_for_status()
    except Exception as exc:
        logger.warning(f"专题阅读页面打开失败: {exc}")
        return False
    portal = extract_portal(resp.text)
    if not portal:
        logger.warning(
            f"专题阅读页面未找到阅读门户地址（{job.get('title', '')}），URL={getattr(resp, 'url', '')[:200]}"
        )
        return False

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        logger.warning(
            f"未安装 Playwright，无法自动打开专题阅读《{job.get('title', '')}》: {exc}；"
            f"请手动访问阅读页: {portal['url']}"
        )
        return False

    uid = ""
    cookies = []
    seen = set()
    try:
        for c in session.cookies:
            if not c.value:
                continue
            dom = str(getattr(c, "domain", "") or "")
            if dom and "chaoxing.com" not in dom:
                continue
            name = str(c.name)
            if name == "_uid":
                uid = str(c.value)
            if name in seen:
                continue
            seen.add(name)
            cookies.append({
                "name": name,
                "value": str(c.value),
                "domain": ".chaoxing.com",
                "path": "/",
            })
    except Exception as exc:
        logger.warning(f"读取会话 Cookie 失败，无法打开专题阅读: {exc}")
        return False

    book_id = str(job.get("id") or "")
    mark_events = []

    def on_response(r):
        if "ac_mark" in r.url and "readPoint" in r.url and 200 <= getattr(r, "status", 0) < 300:
            mark_events.append(r.status)

    try:
        with _BROWSER_LOCK:
            wait_or_cancel()
            with sync_playwright() as p:
                from api.browser_stealth import create_stealth_context
                browser = None
                ctx = None
                try:
                    browser = _launch_browser(p, browser_channel=browser_channel)
                    ctx = create_stealth_context(
                        browser,
                        cookies,
                        headless=True,
                    )
                    page = ctx.new_page()
                    page.on("response", on_response)
                    page.goto(portal["url"], wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(4000)

                    # 部分专题页进入后未自动触发 setSetting，这里按页面原逻辑启动阅读心跳
                    state = None
                    for _ in range(4):
                        wait_or_cancel()
                        try:
                            state = page.evaluate(
                                """({bookId, uid}) => {
                                    try {
                                        if (typeof window.setSetting !== 'function') return 'no_setSetting';
                                        const kid = window.curKid;
                                        if (!kid) return 'no_kid';
                                        const t = window['t-' + kid];
                                        const token = window['token-' + kid];
                                        const sp = new URLSearchParams(location.search);
                                        const ext = {_from_: sp.get('_from_') || '', rtag: sp.get('rtag') || ''};
                                        if (sp.get('_fromV2_')) ext._fromV2_ = sp.get('_fromV2_');
                                        window.setSetting({
                                            resourceID: String(bookId) + ',' + kid,
                                            resourceType: 'special',
                                            from: 0,
                                            passportUID: String(uid),
                                            t: t,
                                            ext: JSON.stringify(ext),
                                            token: token
                                        });
                                        return 'ok';
                                    } catch (e) { return 'ERR:' + e; }
                                }""",
                                {"bookId": book_id, "uid": uid},
                            )
                        except Exception as exc:
                            state = f"ERR:{exc}"
                        if state == "ok" or (state and state.startswith("ERR")):
                            break
                        wait_or_cancel(2)
                    logger.debug(f"专题阅读心跳启动: {state}")

                    try:
                        scroll_height = page.evaluate(
                            "() => Math.max(document.documentElement ? document.documentElement.scrollHeight : 0, document.body ? document.body.scrollHeight : 0, 1)"
                        )
                    except Exception:
                        scroll_height = 3000
                    scroll_height = max(1000, int(scroll_height))
                    cur_y = 0
                    deadline = time.time() + wait_seconds
                    while time.time() < deadline:
                        wait_or_cancel()
                        step = random.randint(180, 420)
                        cur_y = cur_y + step if cur_y + step < scroll_height - 120 else random.randint(80, 260)
                        try:
                            page.evaluate(
                                "(y) => { window.scrollTo({top: y, behavior: 'smooth'}); if (document.documentElement) document.documentElement.scrollTop = y; if (document.body) document.body.scrollTop = y; }",
                                cur_y,
                            )
                        except Exception:
                            pass
                        try:
                            page.mouse.move(320 + random.randint(0, 680), 180 + random.randint(0, 480))
                        except Exception:
                            pass
                        wait_or_cancel(random.uniform(1.8, 3.2))
                    page.wait_for_timeout(1500)
                finally:
                    if ctx is not None:
                        try:
                            ctx.close()
                        except Exception:
                            pass
                    if browser is not None:
                        try:
                            browser.close()
                        except Exception:
                            pass
    except TaskCancelled:
        raise
    except Exception as exc:
        logger.warning(f"打开专题阅读《{job.get('title', '')}》失败: {exc}；请手动访问: {portal['url']}")
        return False

    if mark_events:
        logger.info(
            f"专题阅读《{job.get('title', '')}》已停留阅读 {wait_seconds} 秒并发送 {len(mark_events)} 次打点；"
            "平台按【当天阅读时长】统计，任务点状态会在【次日】回填为已完成。"
            "今天页面仍显示未完成属于平台机制，请勿重复刷；建议明天再点一次检查。"
        )
        return True
    logger.warning(
        f"专题阅读《{job.get('title', '')}》未触发阅读打点，请手动打开阅读页并停留: {portal['url']}"
    )
    return False
