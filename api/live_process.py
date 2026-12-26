import time

from api.live import Live
from api.logger import logger


class LiveProcessor:
    @staticmethod
    def run_live(live: Live, speed: float = 1.0):
        """循环提交直播时长，直到达到总时长"""
        # 获取直播状态（包含总时长）
        live_status = live.get_status()
        if not live_status:
            logger.error("直播状态获取失败，无法继续")
            return False

        # 解析直播总时长（单位：秒）
        try:
            duration = live_status.get("temp", {}).get("data", {}).get("duration", 0)
            if not duration:
                logger.warning("无法获取直播总时长，默认按30分钟处理")
                duration = 30 * 60  # 默认30分钟
        except Exception as e:
            logger.error(f"解析直播时长失败: {str(e)}")
            return False

        # 直播时长按服务端真实时间累计，不能按视频倍速缩短等待时间
        adjusted_duration = duration
        total_minutes = (int(adjusted_duration) + 59) // 60  # 转换为分钟（向上取整）
        logger.info(f"开始刷取直播'{live.name}'，总时长{total_minutes}分钟（按真实时间累计，speed={speed} 不生效）")

        # 循环提交时长（每59秒一次，模拟持续观看）
        for i in range(total_minutes):
            logger.info(f"直播'{live.name}'已观看{i + 1}/{total_minutes}分钟")
            success = live.do_finish()  # 提交当前时长
            if not success:
                logger.warning(f"第{i + 1}分钟时长提交失败，将重试")
                # 失败重试一次
                time.sleep(5)
                live.do_finish()

            # 按真实时间等待，保证服务端累计时长与总时长一致
            time.sleep(59)

        logger.success(f"直播'{live.name}'时长刷取完成")
        return True
