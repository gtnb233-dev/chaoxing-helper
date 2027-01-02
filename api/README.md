## api 核心模块说明

- `base.py`: 超星核心协议与单课串行学习引擎（视频心跳、文档、测验、阅读、签到）
- `cookies.py`: 线程隔离会话池与内存 Cookie 管理
- `direct_net.py`: FlClash TUN Fake-IP (198.18.x.x) 检测、物理网卡源地址绑定与 AliDNS DoH 直连
- `cred_store.py`: Windows 原生凭据管理器（DPAPI）加密账密读写
- `decode.py`: 课程列表、锁章目录、任务卡片与题目表单解析
- `font_decoder.py`: 超星加密字体懒加载哈希解码（整合字形映射与康熙部首归一）
- `bank_store.py`: 唯一本地持久化题库（`E:\Project\chaoxing-bank-local`）读写、跨进程锁、查卷收割与导出
- `answer.py`: 纯本地离线题库适配与答案格式校验
- `video_quiz.py`: 视频中途弹题求解与回写沉淀
- `exam.py`: 在线考试发现、整卷预览作答、安全重考/续考与自动收割
- `captcha.py`: 403 验证码与滑块识别客户端（对齐主会话直连通道）
- `browser_stealth.py`: Playwright 去特征启动与 DoH 主机映射注入
- `browser_video.py`: 仅触发人脸验证时按需弹浏览器过脸并回交协议主链
- `special_read.py`: 专题阅读无头门户停留打点
- `live.py`: 直播状态查询与按真实时间累计心跳提交
- `device_profile.py`: 账号级进程互斥锁与虚拟终端配置
- `process.py` / `progress.py` / `scheduler.py` / `cipher.py` / `config.py` / `exceptions.py` / `logger.py`: 基础运行件
