# 更新记录

## v1.0.3 (2027-01-02)

- **全新 Graphite 墨黑桌面端完整版**：基于 Tauri v2 + React + shadcn/ui 重构为纯平高对比桌面控制台，支持墨黑 / 纸白主题切换、全局 `Ctrl+K` 搜索与实时日志抽屉。
- **恢复完整便携 Python 浏览器桥接层**：桌面端与 CLI 完整支持 `video_mode=auto/browser/browser_silent` 强人脸处理、在线考试自动作答、安全重考、续考交卷、查卷收割及滑块验证码识别。
- **进程内 Rust 原生引擎与稳定性修复**：保留 15 项 R2 质量与并发安全修复（跨账号凭据切换视图隔离、浏览器桥就绪状态探测、顺序锁自动降并发、人脸等待停滞保护与 FlClash DoH 直连 Session 复用）。
- **跨机免配置 Windows 分发包**：提供绿色便携 ZIP 与用户级 NSIS x64 安装包（内嵌微软官方离线 WebView2 安装器与 VC++ 运行库依赖，已通过空白 Windows 11 沙盒零依赖全链路实测）。
- **独立安全隔离**：发行版默认使用隔离凭据键 `ChaoxingHelper:graphite-full` 与目录内相对路径 `bank/`，拒绝覆盖已有安装目录，卸载自动保留配置与题库。

## v1.0.0 (2026-12-26)

- 首次开源发布：包含 Python 核心源码、离线题库、Playwright + OpenCV 滑块识别、在线考试自动作答与 `stu-job-info` 平台真实任务点复核（基于 `Samueli924/chaoxing`，GPL-3.0）。
