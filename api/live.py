# -*- coding: utf-8 -*-
"""超星直播任务状态查询与按真实时间累计心跳提交（合并原 live 与 live_process）。"""
from __future__ import annotations

import json
import random
import time

from api.cookies import SessionManager
from api.logger import logger
from api.scheduler import wait_or_cancel


class Live:
    def __init__(self, attachment: dict, defaults: dict, course_id: str):
        self.attachment = attachment
        self.defaults = defaults
        self.course_id = course_id
        self.name = self.attachment.get("property", {}).get("title", "未知直播")
        self.headers = SessionManager.get_active_headers()
        self.headers.update({
            "Referer": "https://mooc1.chaoxing.com/ananas/modules/live/index.html?v=2025-0725-1842"
        })

    def do_finish(self):
        """提交直播观看时长。"""
        stream_name = self.attachment.get("property", {}).get("streamName")
        vdoid = self.attachment.get("property", {}).get("vdoid")
        user_id = self.defaults.get("userid")
        if not all([stream_name, vdoid, user_id]):
            logger.error("缺少直播必要参数，无法提交时长")
            return False

        url = (
            f"https://zhibo.chaoxing.com/saveTimePc?streamName={stream_name}&vdoid={vdoid}"
            f"&userId={user_id}&isStart=0&t={int(time.time() * 1000)}&courseId={self.course_id}"
        )
        session = SessionManager.get_session()
        try:
            response = session.get(url, headers=self.headers, timeout=10)
            response.raise_for_status()
            text = response.text.strip()
            logger.debug(f"直播时长提交响应: {text}")
            if text == "@success":
                return True
            try:
                data = json.loads(text)
            except (TypeError, ValueError):
                return False
            if not isinstance(data, dict):
                return False
            if data.get("result") == 1 or data.get("legacy") == "@success":
                return True
            payload = data.get("data")
            if isinstance(payload, dict) and payload.get("accepted") is True:
                return True
            status = data.get("status")
            return status is True or str(status).lower() in ("true", "success", "1")
        except Exception as e:
            logger.error(f"提交直播时长失败: {str(e)}")
            return False

    def get_status(self) -> dict | None:
        """获取直播状态（总时长与已观看时长）。"""
        live_id = self.attachment.get("property", {}).get("liveId")
        user_id = self.defaults.get("userid")
        clazz_id = self.defaults.get("clazzId")
        knowledge_id = self.defaults.get("knowledgeid")
        if not all([live_id, user_id, clazz_id, knowledge_id]):
            logger.error("缺少直播状态查询必要参数")
            return None

        status_url = (
            f"https://mooc1.chaoxing.com/ananas/live/liveinfo?liveid={live_id}&userid={user_id}"
            f"&clazzid={clazz_id}&knowledgeid={knowledge_id}&courseid={self.course_id}"
            f"&jobid={self.attachment.get('property', {}).get('_jobid', '')}&ut=s"
        )
        session = SessionManager.get_session()
        try:
            response = session.get(status_url, headers=self.headers, timeout=10)
            response.raise_for_status()
            return json.loads(response.text)
        except Exception as e:
            logger.error(f"获取直播状态失败: {str(e)}")
            return None


class LiveProcessor:
    @staticmethod
    def run_live(live: Live, speed: float = 1.0):
        """循环提交直播时长，按服务端已有进度扣除剩余分钟，抖动心跳并严格核验完成状态。"""
        live_status = live.get_status()
        if not live_status:
            logger.error("直播状态获取失败，无法继续")
            return False

        try:
            data = live_status.get("temp", {}).get("data", {}) or {}
            duration = float(data.get("duration", 0) or 0)
            time_long_sec = float(data.get("timeLong", 0) or 0) / 1000.0
            percent = float(data.get("percentValue", 0) or 0)
            if percent >= 100 or (duration > 0 and time_long_sec >= duration):
                logger.success(f"直播'{live.name}'已完成，跳过重复刷取")
                return True
            if not duration:
                logger.warning("无法获取直播总时长，默认按30分钟处理")
                duration = 30 * 60
        except Exception as e:
            logger.error(f"解析直播时长失败: {str(e)}")
            return False

        remaining_sec = max(60.0, duration - max(0.0, time_long_sec))
        total_minutes = (int(remaining_sec) + 59) // 60
        logger.info(
            f"开始刷取直播'{live.name}'，剩余约 {total_minutes} 分钟（总时长 {int(duration // 60)} 分钟，按真实时间累计，speed={speed} 不生效）"
        )

        for i in range(total_minutes):
            logger.info(f"直播'{live.name}'已推进 {i + 1}/{total_minutes} 分钟")
            success = live.do_finish()
            if not success:
                logger.warning(f"第 {i + 1} 分钟时长提交失败，将重试")
                wait_or_cancel(5)
                if not live.do_finish():
                    logger.error("直播任务重试失败")
                    return False

            finished, status = LiveProcessor.is_finished(live)
            if finished:
                logger.success(f"直播'{live.name}'观看时长已达要求，任务完成")
                return True

            wait_or_cancel(random.uniform(56.0, 63.0))

        finished, status = LiveProcessor.is_finished(live)
        if finished:
            logger.success(f"直播'{live.name}'观看时长已达要求，任务完成")
            return True
        sdata = (status or {}).get("temp", {}).get("data") or {} if isinstance(status, dict) else {}
        if "percentValue" in sdata or "timeLong" in sdata:
            logger.warning(
                f"直播'{live.name}'本轮提交结束但服务端明确显示进度未满 100% ({sdata.get('percentValue')}%)，返回未完成以待复查"
            )
            return False
        logger.warning(f"直播'{live.name}'全部时长已提交，服务端未返回进度明细，请稍后复查")
        return True

    @staticmethod
    def is_finished(live: Live):
        """读取 liveinfo，判断服务端累计观看时长是否已满足总时长。"""
        status = live.get_status()
        if not status:
            return False, None
        data = status.get("temp", {}).get("data") or {}
        try:
            percent = float(data.get("percentValue") or 0)
            time_long = float(data.get("timeLong") or 0)
            duration = float(data.get("duration") or 0)
        except (TypeError, ValueError):
            return False, status
        if percent >= 100:
            return True, status
        if duration > 0 and time_long >= duration * 1000:
            return True, status
        return False, status
