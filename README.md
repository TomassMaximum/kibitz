# Kibitz

坐在旁边陪你工作、娱乐、打游戏的桌面伙伴。记得前情，有自己的好奇心，适时聊两句，也可以一直安静。

**状态：macOS demo。** Kibitz 支持 OpenClaw 持续会话、共享记忆、多线活动笔记、通知与语音，以及运行复盘。独立 Capture Skill 提供截图、双路音频录制和本地转写。真实长期陪伴质量仍待使用验证。

## 核心流程

**获取当前活动状态 → 综合上下文 → 评论、提问或保持沉默。**

先验证理解是否准确、前情是否连续、交流是否有陪伴价值，再根据实测优化 token、延迟和资源占用。通用处理工作、娱乐和游戏，不逐个应用或游戏做适配，不要求填写 ROI 或游戏类型。

当前角色是好奇的同行者：不装懂、不机械播报画面，不把弹幕或猜测当事实；对值得了解的客观问题按工作区研究协议查证，对用户的目的或选择有明确疑问时自然发问。默认不剧透结局，也不声称已经具备熟悉所有机制的老师型能力。

## 已实现

| 能力 | 当前行为 |
| --- | --- |
| 看屏 | 主屏截图，默认最近两帧；由同一轮模型直接识别并报告所见，不做额外本地 OCR |
| 听声音 | 系统输出、默认麦克风分别持续采集；本地检测人声，按需用 Apple SpeechAnalyzer 转写 |
| 接续上下文 | 视频、项目、聊天分别维护活动线索；只更新有进展的段落，无变化不改写笔记或版本 |
| 对话与输出 | 评论和提问同步 macOS 通知与本地语音；口头回答经麦克风转写关联到对应问题 |
| 完整 agent | 固定普通会话 `agent:main:kibitz`，沿用主 agent 的身份、人格、工具、历史及自定义记忆协议 |
| 控频 | 屏幕、系统音频、麦克风三路关注度分别调节；截图独立于串行模型请求 |
| 系统暂停 | 锁屏、合盖、休眠、会话失活或状态未知时停止监控；恢复后先取新画面、首轮沉默 |
| 运行复盘 | Markdown/HTML 报告，保存画面、转写、模型识别、笔记差异、决策摘要、工具与交付结果 |

长期目标还包括音乐、音效及环境非语言声音的理解，以及详细键鼠、手柄输入。当前语音转写不等于完整听觉理解；只读取近期键鼠活动的空闲时长，不记录按键内容或详细手柄事件。

## 独立采集

Capture Skill 可从终端单独运行，用于会议记录等场景。将 `skills/capture/` 整个目录复制到所用 Agent 的 Skills 目录即可安装。音频采集和转写需要 macOS 26+、Apple Silicon 和相应版本的 Xcode Command Line Tools。首次准备所选语言的转写资源可能需要联网。

从仓库根目录运行。`--screen`、`--system-audio`、`--microphone` 可独立选择，启动时至少启用一路。只录会议音频时可用下面的命令。

```bash
python3 skills/capture/scripts/capture.py start --system-audio --microphone
python3 skills/capture/scripts/capture.py status RUN_ID
python3 skills/capture/scripts/capture.py stop RUN_ID
python3 skills/capture/scripts/capture.py delete RUN_ID
```

用 `start` 返回的 `run_id` 替换 `RUN_ID`。`start` 和 `status` 都会返回会话目录和索引文件路径。用 `status` 确认进入 `recording` 状态。每次运行的文件位于 `~/.capture/runs/<run-id>/`，也可在子命令前用 `--home PATH` 指定其他根目录。`stop` 等待录制结束和文件落盘，`delete` 可删除已结束的会话。

消费者可用 `manifest.json` 核对会话状态，按 `seq` 增量读取 `events.jsonl`，通过事件引用读取 `frames/` 中的截图和 `audio/` 中的录音分段。两个音频通道分别保留最终转写和采集时间。采集文件格式见 [运行记录](docs/LOGGING.md#采集文件)。

开启截图时可加 `--screen-interval` 指定空闲截图间隔上限，默认 5 秒。采集节奏可根据本地信号短时加快。系统暂停保护仍生效。详见 [自动暂停与控频](docs/ADAPTIVE.md) 和 [系统音频与麦克风](docs/SYSTEM_AUDIO.md)。

## 项目会议

Meeting Skill 由当前 Agent 启动 Kibitz 采集，并使用所选项目的知识背景整理会议。用户说「结束会议」后，Agent 停止录制、核对本地证据并归档纪要。macOS 菜单栏可独立控制录制。[使用说明](skills/meeting/SKILL.md)

**实时会议**需要已登录的 Codex CLI。运行 `skills/meeting/macos/build.sh` 构建菜单栏 App，明确选择实时窗口可获得翻译、滚动摘要和会中追问。实时模式会把转写、OCR 和相关背景交给 Codex，图片需单独开启。开始前确认录制和处理权限。普通会议默认不开实时分析。

**数据留存**　归档并回读校验成功后，Kibitz 会清理本场录音和截图，保留转写与纪要。需要原始媒体时请在归档前另存。默认不向共享仓库发布。

## 安装 Kibitz

需要已配置好的 OpenClaw、可读取图像的模型及正常的主 agent 工作区。当前版本在本机 OpenClaw `2026.7.1-2` 验证，其他版本须确认公开 Gateway SDK 与观察钩子兼容；SDK 不兼容时可显式选择 `--agent-transport cli`。

音频输入需要 **macOS 26+、Apple Silicon、对应 SDK 的 Xcode/Command Line Tools**。Python 3、Node.js、`swiftc` 以及 macOS 自带的 `screencapture`、`osascript`、`say` 需可用。原生辅助程序在本机编译签名，二进制和语音资源不随仓库发布。

将 Capture 和 Kibitz 两个 Skill 复制到 OpenClaw 工作区。以下示例使用默认路径；已有安装时建议停止陪伴后更新。

```bash
mkdir -p ~/.openclaw/workspace/skills
cp -R ./skills/capture ./skills/kibitz ~/.openclaw/workspace/skills/
```

仓库不附带个人身份、用户画像、brain 或凭据。完整会话使用工作区自己的启动文件和记忆协议；默认 skill 接续 `brain/README.md`，使用前应配置自己的记忆入口。

完整宿主上下文日志另需安装随项目提供的只读观察插件。在仓库根目录执行：

```bash
openclaw plugins install --link "$PWD/skills/kibitz/observer"
openclaw plugins enable kibitz-observer
openclaw config set plugins.entries.kibitz-observer.hooks '{"allowConversationAccess":true,"allowPromptInjection":false}' --strict-json
openclaw gateway restart
```

链接安装后须保留该源码目录。插件仅记录具体活跃 Kibitz 请求，不修改提示词，不归档其他聊天；不修改 OpenClaw 源码。未安装、未授权或不兼容导致的宿主输入快照缺失会在报告中列出。详情见 [运行记录](docs/LOGGING.md)。

## 开启、停止与状态

在 OpenClaw 中说“开启陪伴模式”“陪我工作”或“陪我玩游戏”；说“停止陪伴”结束。也可直接操作：

```bash
# 首次使用自己的已配置模型，可沿用 agent/会话模型
python3 skills/kibitz/scripts/kibitz.py start --model inherit
python3 skills/kibitz/scripts/kibitz.py status
python3 skills/kibitz/scripts/kibitz.py stop
```

不指定模型时默认 `deepseek/deepseek-v4-flash`，需自己配置对应 provider。`init` 只接续并核验会话，不采屏；`once` 完成一次观察后退出。首次采集可能出现正常的屏幕/系统音频、麦克风权限请求，语音资源首次准备也可能需要下载。

`status.running` 表示控制进程存活，`monitoring` 表示当前是否允许采集。系统暂停时控制进程保留，解锁、开盖且会话活跃后恢复；手动 stop 后不会因解锁重开。没有开机或登录自启。

可选参数：

```bash
# 只弹通知、不播报；默认两者开启，中文音色 Tingting
python3 skills/kibitz/scripts/kibitz.py start --no-speech
# 关闭输入，分别或同时使用
python3 skills/kibitz/scripts/kibitz.py start --no-system-audio --no-microphone
# 保留转写，关闭原音频归档
python3 skills/kibitz/scripts/kibitz.py start --no-audio-archive
# 固定截图和画面观察节奏，音频批次/口头回答入口独立
python3 skills/kibitz/scripts/kibitz.py start --fixed-frequency --interval 5
```

`--no-notify` 同时关闭通知与语音，适合静默验证；`--voice` 可换系统音色。通知实际可见性受 macOS 权限与专注模式影响。播报串行、不积压，停止可中断；截图采集独立于播报。

## 多线活动与口头回答

每个陪伴会话维护一份持久化活动笔记，`status.notebook_path` 指向当前文件。模型返回 `notebook_update` 的局部修改：无进展 `changes=[]`，不改文件或版本；有进展只改对应线索和段落。新进程继续引用笔记，但须重新核对旧活动。后台没有可见证据的进展保持未知，不把切换窗口当成活动结束。

普通评论通常平均约每分钟一条，普通间隔至少60秒；重要新事件可短时多说，不补齐次数或补播过时内容。明确且尚未问过的问题可在画面静止、兴趣低时问一次，仍遵守同一发言额度，首轮与恢复首轮保持沉默。

问题实际提交通知或完成播报后才登记待答。用户可直接口头回答，模型结合语义、来源与发生时间更新对应线索；没回答不追问，来源不清保持未知，不必每次播报确认。文字交接仍可用：

```bash
python3 skills/kibitz/scripts/kibitz.py note --text '明确交给陪伴会话的新消息'
```

普通转写随画面观察一起提交；仅音频触发时采用5—10秒批次，待答问题的新麦克风转写优先处理。1秒只是优先调度下限，不是从说完到回应的延迟保证。完整协议与边界见 [多线活动与口头回答](docs/NOTEBOOK.md)。

## 日志与反馈

每次运行自动建立 `~/.kibitz/runs/<run-id>/`，在 `capture/` 下保存采集数据，持续输出 `report.md`、`report.html`，停止后生成统计。报告展示逐帧识别、两路转写、笔记局部修改、简短决策摘要、候选评论、限频以及实际通知/播报结果。完整笔记按版本单独提供 HTML/JSON，无变化的轮次只引用原版本。

```bash
python3 skills/kibitz/scripts/kibitz.py report
python3 skills/kibitz/scripts/kibitz.py feedback --text '刚才那句认错了对象'
python3 skills/kibitz/scripts/kibitz.py report --run <run-id> --rebuild
```

默认本机保留所有已采截图、原始请求/返回、两路最终转写及实际采集音频；未送给模型的帧不伪造解析。音量状态日志10秒汇总，相同人声状态去重，最终语句与关键缺口保留。默认保留7天、总量20GiB，可用 `--log-retention-days` / `--log-max-gib` 调整；KEEP 标记和活跃运行受到保护。达到预算或写入失败会标记不完整并停止正常监控。

日志不上传 GitHub，但截图、相关上下文与转写会按正常 agent 流程提交给配置的模型 provider；本地转写不意味着整个陪伴链路离线。模型报告的识别结果仍可能看错；决策摘要不是内部思考。宿主组装快照和工具轨迹也不等于每次底层调用最终的网络请求体。详见 [运行记录与覆盖范围](docs/LOGGING.md)。

## 验证与限制

不调用模型、不采集设备的本地检查：

```bash
python3 -m unittest discover -s . -p 'test*.py' -v
node test_observer.mjs
```

当前88项 Python 检查及 Node 插件隔离检查通过，包含独立采集 CLI、文件读取与停止清理。此前对完整 agent 的合成场景验证了多线局部更新、无变化不写、同一轮逐帧识别、上下文/工具记录，以及本机 ASR 回答关联。双路合成音频转写、CAF 解码及停止回收已有本机验证。

可选实机验证脚本见 [验证说明](docs/VERIFICATION.md)，会按脚本分别调用模型、准备语音资源、生成合成音频或测试共享记忆读写。原始报告保存在被忽略的 `.checks/`，不随仓库公开。

当前未实现声纹识别、回声消除、语音打断或边播边听。系统音轨排除辅助进程自身播放；麦克风在自身播报及约0.35秒尾音时屏蔽转写，会漏掉同时说的话。原音频归档不代表这些话已被模型听见。真实多人、嘈杂环境、长时间功耗、评论质量和口头回应端到端延迟仍需使用验证；真实锁屏/合盖硬件往返也尚未完成实测。

## 文档

- [当前设计](docs/INSPIRATION.md)
- [多线活动、局部笔记与口头回答](docs/NOTEBOOK.md)
- [系统音频与麦克风](docs/SYSTEM_AUDIO.md)
- [自动暂停与连续控频](docs/ADAPTIVE.md)
- [运行记录与覆盖范围](docs/LOGGING.md)
- [调用链优化与实测边界](docs/LATENCY.md)
- [验证方式与证据边界](docs/VERIFICATION.md)
- [历史分项测量](docs/MEASUREMENTS.md) · [v1–v4 设计历史](docs/DESIGN_HISTORY.md)
