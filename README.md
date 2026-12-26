# 超星学习通自动刷课工具（chaoxing-helper）

基于 [Samueli924/chaoxing](https://github.com/Samueli924/chaoxing) 改造的可分发版本。通过超星网页接口完成任务点：视频、视频中途弹题、文档阅读、章节测验/作业、直播回放，并在运行结束后用平台真实任务点接口复核进度。另支持在线考试自动作答（独立题库、自动进入考试、整卷作答、交卷并读取成绩）。

> 本包不含任何账号密码、Cookie、运行日志或视频缓存。第一次使用只需填自己的账号，或直接运行后按提示输入。

## 已实测内容（2026-12）

本包内置了四门课的章节题库与视频弹题答案，账号实测结果：

| 课程 | 课程 ID | 平台任务点 | 章节作业/测验 | 题库题数 |
|---|---|---|---|---|
| 创新思维 | 270025338 | 43/43 | 21 | 79 |
| 劳动教育 | 270025341 | 62/62 | 0 | 0（弹题 4） |
| 形势与政策1 | 270025340 | 59/59 | 28 | 119 |
| 军事理论课 | 270025337 | 230/230 | 115 | 287 |
| 合计 | — | 394/394 | 164 | 485（另有视频弹题 88 条） |

- 平台任务点取自超星课程卡片同源接口 stu-job-info，不是章节 has_finished 口径。
- 不同账号、班级的任务点数量可能不同；题库按题目 ID + 题干匹配，同题可复用，换课/换学期遇到新题需补充题库或配置在线题库。
- 在线考试另带 `data/exam_answers.json` 内置题库（513 道唯一题，来源为 8 套实测试卷），见「在线考试」一节。
- 章节题库在账号 A 的 485 题基础上补齐了账号 B 的劳动 113 题、政策新增 93 题、军事新增 28 题；当前 `data/quiz_answers.json` 去重后为 by_id 659 条、by_title 656 条。

在线考试实测（两个账号，四门各 1 场）：

| 课程 | 账号 A 成绩 | 账号 B 成绩 | 说明 |
|---|---|---|---|
| 创新思维 | 81.0 | 97.0 | 账号 A 是操作误点造成失分，题库答案已校正 |
| 劳动教育 | 100.0 | 98.0 | 题库含 113 道章节题与 85 道考试题 |
| 形势与政策1 | 100.0 | 98.0 | 题库已按错题反馈校正 |
| 军事理论课 | 98.0 | 96.0 | 题库已按错题反馈校正 |

两个账号的「章节测验 / 在线考试 / 任务点」面板均为 100%。超星考试页显示允许重考 1 次且取最高成绩；本工具默认不自动重考，避免误覆盖。

## 包内容

```
chaoxing-helper/
├─ run.bat                     Windows 一键运行（交互选课、刷课）
├─ check.bat                   Windows 一键查询平台真实任务点
├─ exam.bat                    Windows 一键只做在线考试
├─ main.py                     主程序
├─ check_progress.py           查询 stu-job-info 平台任务点
├─ config.ini                  已配好内置题库的配置（填账号或交互输入）
├─ config_template.ini         原版配置模板（含各类在线题库字段说明）
├─ answers.json                视频中途弹题答案（88 条）
├─ data/
│  └─ quiz_answers.json        内置章节题库（485 题，by_id + by_title）
│  └─ exam_answers.json        内置考试题库（513 题，按规范化题干匹配）
├─ tools/
│  └─ export_works.py          导出章节题目、生成待补题库、合并回题库
├─ api/                        接口实现（含本地题库 api/local_tiku.py、弹题 api/video_quiz.py、考试 api/exam.py）
├─ resource/                   字体映射表
├─ tests/                      单元测试（84 项）
├─ requirements.txt
├─ pyproject.toml
└─ LICENSE                     GPL-3.0（沿用原项目）
```

## 环境要求

- Windows 10/11（Linux/macOS 也可手动执行 python 命令）
- Python 3.10 及以上（实测 3.14.3）
- 可访问超星域名：mooc1.chaoxing.com、mooc2-ans.chaoxing.com 等

首次使用安装依赖（在包目录打开 cmd/PowerShell）：

    python -m pip install -r requirements.txt

## 快速开始

1. 解压整个文件夹到任意目录（建议短路径）。
2. 双击 run.bat；或在包目录执行：

       python main.py -c config.ini

3. 按提示输入手机号、密码（密码输入时不回显，回车确认；config.ini 里填了 username/password 则不再询问）。
4. 终端会列出账号下课程及 ID，输入要刷的课程 ID，逗号分隔，例如 270025341,270025337。
5. 程序按章节并发执行视频、弹题、阅读、章节测验/直播，结束后自动查询平台真实任务点并打印每门课 x/y (%)。全部 100% 会打印「所有课程学习任务已完成（平台任务点已核对 100%）」。
6. 随后自动执行「在线考试」阶段（可用 `--no-exam` 关闭）：发现待做考试 → 自动过滑块 → 整卷作答 → 交卷并打印成绩。只想做考试时双击 `exam.bat`，或执行 `python main.py -c config.ini --exam-only`。

run.bat 结束会 pause，便于查看结果。

## 登录方式

### 方式一：账号密码（推荐）

- 直接运行，按终端提示输入手机号和密码。
- 或在 config.ini 的 [common] 中填写 username、password。

### 方式二：Cookie 登录（账号有验证码/滑块时）

1. 浏览器登录超星后，从开发者工具复制 Cookie 请求头。
2. 在包根目录新建 cookies.txt，内容为单行 k=v;k=v 形式（分号分隔，不要带 Cookie: 前缀）。
3. config.ini 设 use_cookies=true，username/password 留空即可。

注意：Cookie 会过期；过期后重新导出。不要把含 Cookie 的文件发给别人。

## 配置说明（config.ini）

### [common]

| 键 | 默认 | 说明 |
|---|---|---|
| use_cookies | false | true 时读包根 cookies.txt 登录 |
| username | 空 | 手机号；留空则交互输入 |
| password | 空 | 密码；留空则交互输入 |
| course_list | 空 | 课程 ID，逗号分隔；all 表示全部；留空则交互选择 |
| speed | 2 | 视频倍速，服务端限制最大 2；直播固定真实等待，不受此项影响 |
| jobs | 8 | 章节并发数；网络不稳定可降到 2~4 |
| notopen_action | continue | 未开放章节：continue 跳过 / retry 重试 |
| retry_interval | 1.0 | 重试间隔秒 |
| auto_sign | false | 自动签到（仅课程支持的签到类型） |
| work_redo_enabled | false | true 时答错章节检测会重做；只允许作答一次的课程保持 false，避免已提交作业被拒或覆盖 |
| work_max_retries | 3 | work_redo_enabled=true 时的最大重做次数 |
| add_learning_count | false | 是否增加学习次数 |
| target_count | 100 | add_learning_count=true 时的目标次数 |

### [tiku]

| 键 | 默认 | 说明 |
|---|---|---|
| provider | Local | 题库来源；多个用英文逗号按顺序回退，如 Local,AI |
| submit | true | 章节检测是否直接提交 |
| cover_rate | 0.8 | 题库覆盖率阈值；低于 80% 只保存不提交（TikuManual 除外） |
| delay | 0.0 | 批量查询题目的间隔秒 |
| local_bank | data/quiz_answers.json | 本地题库路径（相对包根） |
| true_list / false_list | 正确,对,√,是 / 错误,错,×,否,不对,不正确 | 判断题答案归一化词表 |

在线题库（仅在需要覆盖新题时配置，可多个按顺序回退）：

- Local：本包内置 data/quiz_answers.json。
- AI：OpenAI 兼容接口。填 endpoint、key、model；可选 min_interval_seconds、check_llm_connection=true。示例 provider=Local,AI。
- TikuYanxi：填 tokens。
- TikuLike：填 tokens；可调 likeapi_search、likeapi_vision、likeapi_model。
- TikuAdapter：填 url（如 http://127.0.0.1:8060）。
- TikuGo：填 go_authorization。
- SiliconFlow：填 siliconflow_key、siliconflow_model、siliconflow_endpoint。
- TikuManual：手动答题模式，终端逐题询问（manual_mode_default=batch 批量、separator 分隔）。

### [exam]

| 键 | 默认 | 说明 |
|---|---|---|
| enabled | true | 是否在刷课结束后自动处理在线考试 |
| auto_submit | true | 整卷预览作答完成并核对后自动交卷 |
| allow_retake | false | true 时已完成但未满分的考试会尝试重考（超星页面提示重考取最高成绩） |
| min_cover_rate | 1.0 | 考试题库对整卷的覆盖率下限；低于该值整场跳过，不提交 |
| headless | true | 无头运行 Chrome；首次部署或排查滑块问题可设 false 观察 |
| browser_channel | chrome | Playwright 浏览器通道；装的是 Edge 可改为 msedge |
| captcha_ncc_threshold | 0.75 | 拼图滑块模板匹配阈值；低于该值自动换一张验证码 |
| captcha_max_attempts | 9 | 单场考试滑块最多尝试次数 |
| bank | data/exam_answers.json | 考试题库路径（相对包根） |

说明：`--no-exam` 关闭考试阶段；`--exam-only` 只做考试阶段（不刷视频、不做章节作业），适合四门课学习任务已 100%、只差考试的情况。

## 视频弹题如何处理

1. 视频开始播放前，GET mooc1.chaoxing.com/mooc-ans/richvideo/initdatawithviewerV2 拉取该视频全部弹题（style=QUIZ）。
2. 先查 answers.json（按题干归一化匹配），再查外部题库 provider。
3. 外部题库和本地答案都未命中时，用 quiz-validation 接口逐个候选项/组合校验，直到 isRight=true。
4. 播放到弹题时间点后 2 秒再次复核，确保状态已记录。
5. 视频进度按真实时长推进；_isdrag=4 等秒过方式无效，speed 最大 2。

答案若错误或弹题卡住：查看终端日志里的题干，补充到 answers.json（见下）。

## 章节测验/作业与本地题库

- 章节测验题从 api/work 拉取，按题目 ID 查 data/quiz_answers.json 的 by_id；未命中再按归一化题干查 by_title。
- 内置题库未命中的题会随机作答；若整体覆盖率低于 cover_rate（80%），只保存不提交，避免提交低分作业。
- 已批阅的作业平台不允许重交，所以内置答案是实测校对过的版本；首次用于新课程前，建议先小范围试跑或核对。

### 扩充/修订章节题库

题库结构（data/quiz_answers.json）：

    {
      "by_id": { "题目ID字符串": "答案" },
      "by_title": { "归一化题干": "答案" },
      "meta": { ... }
    }

答案格式：单选 A；多选 A,B,C（英文逗号分隔大写字母）；判断 对 / 错。

步骤：

1. 导出当前账号所有章节题目并生成待补文件（空位保留已有填写）：

       python tools/export_works.py -c config.ini --todo

   生成 data/works_export.json（题目、选项、已有答案）和 data/quiz_answers.todo.json（题库缺失题）。
2. 打开 data/quiz_answers.todo.json，在 by_id 下给缺失题填答案，例如 "406085305": "对"。
3. 合并回题库（写前自动备份 data/quiz_answers.json.bak）：

       python tools/export_works.py --merge data/quiz_answers.todo.json

4. 重新运行 run.bat 或 python main.py -c config.ini。

说明：export_works.py 默认导出全部章节测验（包括已通过的），用于换课、换学期补题；--out 可改导出路径，--todo 可指定待补文件路径。生成的 JSON 含账号课程题目，不要外传。

### 视频弹题答案扩充（answers.json）

结构：

    {
      "questions": {
        "题干（标点可省略，匹配时会归一化）": "A",
        "多选题题干": "A,B,C"
      }
    }

直接编辑保存即可，程序每次启动加载。当前 88 条（劳动教育 4、军事理论课 84）。

## 在线考试（自动作答）

适用场景：课程学习任务已经 100%，只差「在线考试」；或刷课结束后自动补考试。使用前确保已安装 `requirements.txt` 里的 playwright、opencv-python、numpy，并有可用的 Chrome（无 Chrome 可执行 `python -m playwright install chromium`，并把 browser_channel 改为 chromium）。

### 用法

1. 自动模式：正常运行 `run.bat`，学习任务跑完后会进入考试阶段；不想考试加 `--no-exam`。
2. 只做考试：双击 `exam.bat`，或执行：

       python main.py -c config.ini --exam-only

   仍会先让选择课程（或读 config.ini 的 course_list）。
3. 终端日志会打印每场考试：考试名、题库覆盖率、作答与复核结果、本次成绩/最终成绩。

### 流程

1. 从课程中间页「考试」页签读取考试列表，筛选待做考试；已完成考试默认跳过。
2. 打开考试入口页，勾选同意并进入；遇到拼图滑块时下载验证码大/小图，用小图 alpha 区域做 ZNCC 与 Canny 轮廓匹配定位目标，拖动滑块并按网页实际 left 值闭环校正；识别分数低于阈值会换一张验证码重试。
3. 进入考试后打开「整卷预览」，按 qid 读取全部题目，再用 `data/exam_answers.json` 按规范化题干匹配答案（先精确、再高相似度），把答案原文映射回当前选项文字。
4. 在预览页按题目 qid 点选对应选项（单选补目标、多选对称差、判断按对错文本），刷新页面复核所有题目选中状态正确后才交卷，读取成绩。
5. 若出现「章节任务点未完成100%，不能参加考试」，说明还有章节任务点未完成，先刷完学习任务再考。

### 安全规则

- 任何一题未在考试题库命中，或覆盖率低于 `min_cover_rate`，整场考试跳过：不作答、不交卷，并在日志列出未覆盖题号与题干。
- 默认 `auto_submit=true` 且 `allow_retake=false`；如需先人工检查，设 `auto_submit=false`（会作答并留在预览页，但不会交卷）。
- 默认不重考。超星页面提示允许重考且取最高成绩时，才可把 `allow_retake` 改为 true。

### 考试题库（data/exam_answers.json）

结构：

    {
      "by_title": {
        "规范化题干": {"type": "单选题", "answer_texts": ["正确选项原文"]}
      }
    }

- key 为规范化题干（去掉题号/【题型】/分值/标点并转小写）；value 的 `answer_texts` 存正确选项原文，判断题存 `对` 或 `错`，多选题存多个选项原文。
- 选项顺序或选项字母不同也能通过原文匹配；匹配不到会整场跳过，不会乱猜。
- 当前内置 513 道唯一题，来自 8 套实测试卷（创新 2×90、劳动 2×85、政策 2×85、军事 2×85），覆盖四门课程的考试题。
- 扩充题库：在 `by_title` 新增条目，题干按 `api/exam.py` 的 `normalize_stem` 规则规范化，答案写选项原文。修改后用 `python -m unittest discover -s tests -v` 验证题库与解析逻辑。

## 进度复核

运行结束后看最后几行，或单独执行：

    python check_progress.py -c config.ini

输出示例（实际数值以账号为准）：

    OK      270025338 创新思维: 43/43 (100.0%)
    ...
    TOTAL 394/394

退出码 0 表示全部课程任务点 100%；非 0 表示仍有未完成任务点（通常是未提交的章节测验、未开放章节或未完成直播）。注意：网页/客户端课程卡片可能有缓存，刷新后显示为准。

## 常见问题

- 登录失败/需要验证码：改用 Cookie 登录；或先在浏览器正常登录一次，再运行。
- 某门课进度不是 100%：看日志中「章节检测题库覆盖率低于80%，不予提交」或未开放/直播提示。用 export_works.py 补题，或改 provider 接在线题库。
- 章节作业显示“待批阅”：主观题（简答/论述）平台需人工批阅，分数暂显示 0 属正常。
- 直播回放很慢：服务端按真实时间累计观看时长，无法加速；同一账号可挂着等完成。
- 题库 provider 配置错误：启动日志会打印初始化失败/回退信息；先用 provider=Local 确认内置题库工作，再加在线题库。
- 不要同时开多个进程刷同一账号；会互相覆盖进度或触发风控。
- 考试阶段被跳过：看日志「题库覆盖 x/y」与「未覆盖题目」。多数是换学期/换班换了题；把缺失题按「考试题库」格式补进 `data/exam_answers.json` 再运行。
- 考试入口提示「章节任务点未完成100%」：先把该课程学习任务刷满，再执行 `exam.bat`。
- 滑块识别不稳定：把 `[exam]` 的 headless 改为 false 观察，或调低 `captcha_ncc_threshold`（如 0.68）后重试；仍失败检查 Chrome 版本与网络。
- 自动考试依赖浏览器环境（Playwright + Chrome）；服务器没有图形界面/Chrome 时会跳过考试阶段并给出日志。

## 来源与许可

- 原项目：Samueli924/chaoxing（GPL-3.0），本包保留 LICENSE 与原有接口实现，新增本地题库、弹题求解与平台进度复核、导出工具等修改。
- 本工具仅用于学习交流与课程进度管理；使用前确认所在学校/平台允许，账号安全与使用后果由使用者自行负责。
