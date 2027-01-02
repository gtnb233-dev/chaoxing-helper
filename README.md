# 超星学习控制台（chaoxing-helper）

基于 [Samueli924/chaoxing](https://github.com/Samueli924/chaoxing) 演进而来的超星学习通全功能桌面端与命令行核心（GPL-3.0）。采用 **Graphite 纯平暗黑桌面端（Tauri v2 + React + shadcn/ui）+ 进程内 Rust 核心 + 便携 Python 浏览器桥接层** 双轨架构，覆盖自动学习、视频弹题、章节测验、专题阅读、平台真实任务点复核、在线考试（待做 / 安全重考 / 续考交卷 / 查卷收割）及本地离线题库管理。

## 下载开箱即用（Windows x64）

前往 [Releases](https://github.com/gtnb233-dev/chaoxing-helper/releases) 下载最新 `v1.0.3` 完整版（已内置便携 Python 3.14 运行时、Playwright Stealth / OpenCV / ddddocr 浏览器桥接层与离线 WebView2 引导）：

| 分发形式 | 说明 |
| :--- | :--- |
| `ChaoxingDesktop-Graphite-Full-Portable-r3-x64.zip` | 绿色便携包，解压至任意目录（支持中文与空格路径）后双击 `Start.cmd` 直接运行 |
| `ChaoxingDesktop-Graphite-Full-Setup-r3-x64.exe` | Windows x64 用户级安装包，免管理员权限、缺 WebView2 自动离线补装、拒绝覆盖已有目录、卸载保留 `config.ini` 与 `bank/` |
| `SHA256SUMS.txt` | 成品 SHA-256 校验清单 |

> **Windows 11 智能应用控制（Smart App Control）提示**：若目标机器手动开启了 Windows 11“智能应用控制 = 开启”，系统会拦截未签名的开源安装包与 Python 原生扩展（如 `numpy`）。请先在“Windows 安全中心 -> 应用和浏览器控制 -> 智能应用控制”中关闭后再运行。

## 核心能力

- **Graphite 墨黑 / 纸白桌面控制台**：支持学习总览、自动学习、本地题库中心、在线考试与查卷收割、凭据与直连设置、全局 `Ctrl+K` 命令搜索与实时日志抽屉。
- **双轨引擎（Rust + 便携 Python 浏览器桥）**：
  - 进程内 Rust 引擎承担课程进度同步、纯协议自动学习、离线题库检索与 Windows 凭据管理。
  - 遇到强人脸验证（`video_mode=auto` / `browser`）、在线考试自动作答、安全重考、续考交卷、查卷收割及滑块验证码时，自动桥接至内置便携 Python Playwright Stealth 浏览器层。
- **默认 Plan A 策略**：跨课严格单课串行，单课默认 `jobs=4`、`speed=1.0`、`video_mode=protocol`，自动识别顺序锁课程并降为单线程，禁用高危第 0 秒秒过试探。
- **零明文凭据保护**：账密统一由 Windows DPAPI 凭据管理器加密保存（独立发行版默认隔离键 `ChaoxingHelper:graphite-full`），项目目录与 `config.ini` 零明文；同时支持 `CX_RUN_USER` / `CX_RUN_PASS` 环境变量。
- **FlClash TUN 直连穿透**：检测到系统 DNS 返回 `198.18.0.0/15` Fake-IP 时，自动绑定物理网卡 IPv4 并经 AliDNS DoH（`223.5.5.5`）直连国内超星节点。
- **在线考试低覆盖保护**：默认开启 `min_cover_rate=0.9` 与 `pause_on_low_cover=true`，题库覆盖不足时仅保存草稿并写入 `exam_missing.json`，绝不盲交。

## 命令行快速入口

便携包或源码目录均提供 `cx.cmd`（Python 核心）与 `cx-fast.cmd`（Rust 原生加速，考试自动桥接）：

| 命令 | 说明 |
| :--- | :--- |
| `cx.cmd` | 打开 4 项交互式菜单（进度查询 / 学习与考试 / 题库中心 / 账号凭据管理） |
| `cx.cmd auth set` / `status` / `clear` | 通过 Windows 凭据管理器保存、查看或清除加密账密 |
| `cx.cmd status [课程ID...]` | 按平台 `stu-job-info` 真实口径查询全部或指定课程进度 |
| `cx.cmd study [课程ID...]` | 自动学习（可附 `--video-mode auto\|browser\|browser_silent\|protocol`） |
| `cx.cmd exam` | 扫描并完成待做在线考试（低覆盖率自动暂停保草稿） |
| `cx.cmd exam retake <课程ID>` | 单科安全重考（校验剩余次数与取最高分规则） |
| `cx.cmd exam resume <课程ID>` | 补库后继续作答进行中试卷并交卷 |
| `cx.cmd exam harvest [课程ID]` | 从已交考卷收割正确答案回写本地题库 |
| `cx.cmd bank stats / search / harvest / merge / export` | 统计、全文检索、在线收割、合并与导出本地题库 |

## 仓库目录结构

```text
chaoxing-helper/
├── api/                 # Python 协议层、Playwright Stealth 浏览器视频/考试/滑块与字体还原模块
├── native/              # Rust 原生学习核心、网络直连与一致性回归测试
├── desktop/             # Graphite Tauri v2 + React + TypeScript + shadcn/ui 桌面前端与壳层
├── packaging/           # Windows 便携启动器（Start.cmd）、NSIS 安装脚本（setup.nsi）与发布配置模板
├── resource/            # 字体映射表等静态资源
├── tests/               # Python 单元测试套件
├── main.py              # CLI 主入口
├── cli_menu.py          # 交互式终端菜单
├── cx.cmd / cx-fast.cmd # Windows 命令行启动脚本
└── config_template.ini  # 配置模板（运行期复制为 config.ini，已被 .gitignore 忽略）
```

## 从源码构建

### 1. Python 命令行核心（Python >= 3.10）

```powershell
pip install -r requirements.txt
Copy-Item config_template.ini config.ini
python -B -X utf8 -m unittest discover -s tests -p "test_*.py"
```

### 2. Rust 原生核心与 Tauri 桌面端

需预先安装 Rust 工具链、Node.js（`pnpm`）与 Microsoft Edge WebView2：

```powershell
# 运行 Rust 核心测试
cargo test --manifest-path native/Cargo.toml

# 构建桌面前端与 Tauri 桌面端可执行文件
pnpm --dir desktop install
pnpm --dir desktop build
cargo build --release --manifest-path desktop/src-tauri/Cargo.toml
```

## 开源许可

本项目遵循 [GPL-3.0](LICENSE) 开源协议，衍生自 [Samueli924/chaoxing](https://github.com/Samueli924/chaoxing)。
