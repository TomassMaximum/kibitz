---
name: kibitz
description: 开启、停止或调整 macOS 桌面陪伴模式；在 OpenClaw 主 agent 的独立持续会话中看屏、查询与更新同一份自定义记忆，适时弹系统通知并用本地语音读出评论。适用于“开启陪伴模式”“陪我工作/玩游戏/看视频”、陪伴反馈、停止或查询状态。
metadata:
  openclaw:
    os: [darwin]
    requires:
      bins: [python3, node, openclaw, screencapture, osascript, say]
---

# Kibitz

入口：`{baseDir}/scripts/kibitz.py`。使用同一个 `main` agent、同一个 workspace，固定普通会话 `agent:main:kibitz`；完整启动注入、工具和会话历史由 OpenClaw 管理。
安装时让 [capture Skill](../capture/SKILL.md) 与 Kibitz 同级。Kibitz 通过同一采集模块读取实时截图和两路转写，活动笔记、评论和记忆继续由陪伴会话处理。只需录制供会议纪要等任务读取时，可单独使用 capture Skill。
模式协议见 [session.md](references/session.md)，发言偏好见 [context.md](references/context.md)，多线笔记与口头回答协议见 [notebook.md](references/notebook.md)。不把主会话启动文件或 brain 整份复制成另一份交接。

默认 `--agent-transport sdk`：一个常驻 Node.js 进程复用已加载的 OpenClaw 公开 SDK，按正常 agent RPC 调用；每次 RPC 的连接仍由 SDK 管理，并保留每轮 MCP 清理。完整启动上下文和工具不精简。SDK 不可用时可显式选 `--agent-transport cli`，不自动重发结果不确定的请求。`status.agent_timing`、`agent_session.timing` 和每轮事件记录启动、请求及 agent 返回的 durationMs，区分调用外层与 agent 内部耗时；旧 model_ms 仍指完整调用，不能当纯推理时间。

当前采用好奇的同行者角色，不充当熟知一切的老师：先观察，值得了解的具体问题主动按 web-access 协议查公开资料，适合交流时才问用户。少复述画面与弹幕，不把猜测说成事实，不连续盘问；默认只了解眼前用途和支线关联，不主动剧透未来结局。查到的要点、来源与未决问题记入活动笔记；搜索失败不能伪装已查。研究只读、不动用户当前页面、不外传截图或私人记忆，仍受原有超时、沉默与发言频率约束。

## 开启与验证

```bash
python3 "{baseDir}/scripts/kibitz.py" start
python3 "{baseDir}/scripts/kibitz.py" status
```

默认主屏、最近两帧；截图独立于模型请求。模型每轮返回 attention.screen / system_audio / microphone 三路0—100关注度，按连续曲线调节截图1—300秒、模型目标间隔2—300秒，升快降慢。标定点为0/10/25/50/75/100分对应截图300/90/20/5/2/1秒、调用300/120/30/10/4/2秒，点间对数插值。新的人声/键鼠活动可提前唤醒，模型处理过相应输入后可修正关注度；无新信息时跳过模型，最长约5分钟复查。`--fixed-frequency --interval 5` 固定截图和画面观察节奏，音频批次/回答入口独立，仍保留系统保护。模型为 `deepseek/deepseek-v4-flash` 的完整 agent，可用 `--model inherit` 沿用会话模型。
默认持续采集全部系统音频和默认麦克风，分别以 SoundAnalysis 检测人声，再用 Apple SpeechAnalyzer 按需转写中文；静音3—60秒后结束转写器，保留声音检测和3秒内存预滚，恢复识别准备时最多保留12秒，溢出记 gap。连续语音按1—3秒目标确认较早内容，实际人声期间不慢于约1.4秒确认一次，保留0.8秒尾部；这些是配置而非端到端延迟保证。需要 macOS 26+、Apple Silicon 和对应 SDK 的 swiftc。status 两通道应 ready，transcription_mode 可为 detecting/transcribing；权限或采集失败明确报错。`--no-microphone` / `--no-system-audio` 分别彻底关闭通道，模型不能重开；两者同时指定仅看屏。语言和应用过滤参数沿用。只检测近期有无键鼠活动，不记录按键内容；详细键鼠/手柄事件未实现。
评论默认在弹通知时同步用 macOS `say` 播报，中文音色 `Tingting`。`--no-speech` 只保留通知，`--voice <系统音色>` 可换声；`--no-notify` 同时禁用通知和语音。播报串行完成，不叠音或积压，stop 会中断正在播放的语音；不启用任何云端TTS。
系统音频启用时，say 只合成本机临时文件，由音频辅助进程播放；采集排除该进程自己的播放，避免自听循环。音频持续采集不等待模型或播报，运行日志默认保存实际采集音频（可用 --no-audio-archive 关闭）；临时合成文件播报后清理。
麦克风在自身播报和约0.35秒尾音期间暂时屏蔽转写，并记录 kibitz_speech_suppression 缺口；可能漏掉同时说话的内容，不宣称已实现回声消除或语音打断。麦克风可能听到旁人或扬声器，不自动把它当用户本人或明确指令。stop 同时回收两路采音进程。
`start` 只确认进程启动；用 status 确认首轮成功，`agent_session` 应有完整启动文件、记忆工具、workspace 和固定 session id。重复 start 不多开。

锁屏/合盖/休眠/会话不活跃时硬暂停：停止截图、所有采音和人声检测、播报，取消请求。系统状态未知也暂停。保持后台系统监听，确认已解锁、盖子打开、系统醒来且会话活跃后恢复；亮屏或单纯唤醒不等于解锁。手动 stop 撤销用户开启意图并退出监听，解锁不能重开。未新增登录自启。running=true 且 monitoring=false 表示进程存活但系统暂停，查看 pause_reasons；不要把它说成正在采集。恢复保留活动笔记/暂停前未确认语句、标明缺口，首轮沉默。合盖接外屏仍按合盖暂停。

只初始化完整会话、不采屏：

```bash
python3 "{baseDir}/scripts/kibitz.py" init
```

仅检查或测试系统音频，不调用模型、通知或自动播报：

```bash
python3 "{baseDir}/scripts/kibitz.py" audio-setup
python3 "{baseDir}/scripts/kibitz.py" audio-test --seconds 15
python3 "{baseDir}/scripts/kibitz.py" audio-test --microphone --seconds 15
```

系统音频测试时播放内容，麦克风测试时对默认麦克风说话；查看 source、转写语句及 start_at/end_at。audio-setup --download-assets --audio-language en_US 可提前准备其他语言。麦克风有独立系统授权；系统若要求屏幕/系统音频或麦克风权限，按明确提示授权后重启，不能擅自修改权限。

身份、SOUL、USER、TOOLS、AGENTS 走正常启动注入；本机自定义 BOOTSTRAP 与 brain/README 由会话首次接续时显式读取。会话允许按记忆协议使用 read/edit/write 等工具；编译产物仍只由 memory-curator 流程更新，不写脚本搬运事实。

## 新消息、记忆与偏好

用户对陪伴的反馈、提问或记忆要求，用 note 传入这个持续会话：

```bash
python3 "{baseDir}/scripts/kibitz.py" note --file - <<'NOTE'
这里写用户刚刚明确交给陪伴会话的内容。
NOTE
```

运行时在下一轮处理；停止时排队到下一次 start 或 init。可从 status 的 pending_notes 查看是否仍待处理；处理结果在 summary，具体记忆写入应核对目标文件。共享磁盘记忆可直接查询，但主聊天未落记忆的新对话不会自动复制过来。

临时调整本次偏好可用 `context --file <UTF-8文件>`，每轮重新读取；它只补充偏好和相关前情，不替代启动人格/用户信息。不要默认注入待办或督促职责。长期偏好按记忆协议保存，并更新项目内偏好底稿，防止下次启动倒退。

## 发言与生命周期

观察间隔与发言频率分开。通常平均每分钟约一条，普通评论至少间隔60秒；额度每60秒补一条、最多存两条，有趣的新事件可用短时额度。普通评论在画面无实质变化且无新的有效台词、低兴趣、首轮或重复时沉默；明确而尚未问过的问题可在无视觉变化/低兴趣时问一次，仍遵守限频；受限候选丢弃，不排队补发。模型收到实际额度、近期评论及时间。

活动笔记改为同一会话的一份持久化多线 notebook；status.notebook_path 指向当前 JSON，notebook_revision/activity_threads/pending_questions 显示版本和概要。模型按 notebook_update 仅改有进展的 thread/section，无变化 changes=[]，不改文件和版本、不重写其他活动。上限48000字符/24条线索，版本冲突拒绝覆盖，不自动截断。新进程沿用，但旧活动须重新核对；后台没有新证据不编造进展，不自动写 brain。完整协议见 [notebook.md](references/notebook.md)。

有明确且值得交流的疑问时用 dialogue.ask 和同一条 comment 发问；通知或语音成功提交后才登记待答问题，首轮/限频/重复/静音候选不能当已问。用户可以直接口头回答，麦克风转写随上下文进入同一 agent，模型按语义关联并局部更新对应线索，来源不清保留 uncertain，不要求再打字。提问后60秒提高麦克风关注度；有待答问题与新转写时优先调用，1秒只是调度下限，不是端到端延迟保证。回答处理与评论限频独立，不必播报确认。通知与语音继续默认开启；问句与评论同样受发言额度限制。自身播报转写屏蔽仍在，尚不支持边播边听。

连续音频采集不变；普通转写随观察一起提交，仅音频触发时批量间隔5—10秒，待答口头回复优先。音量5秒上报、日志10秒汇总，人声变化即时保留、重复心跳不反复写入；不降低声音采样率、不改成间歇录音。

```bash
python3 "{baseDir}/scripts/kibitz.py" stop
python3 "{baseDir}/scripts/kibitz.py" once
python3 "{baseDir}/scripts/kibitz.py" notify-test
```

“停止陪伴”“别看了”“闭嘴”执行 stop，确认 running=false；停止会取消进行中的 agent 请求或本地播报。停止观察不删除 OpenClaw 会话或已写入的记忆，下次开启继续同一会话。当前 agent 身份的普通会话不能换成精简上下文的子代理。内部观察事件不触发每日任务询问、workbar，模型也不自行调用额外TTS；语音由外层对最终评论统一处理。

## 运行位置与排错

- 程序/提示词在 Kibitz 项目；`~/.kibitz/` 保存状态、会话诊断、偏好补充、消息队列和耗时/用量记录。直接读写同一 workspace/brain，不建第二套长期记忆。
- 临时图片在 `workspace/state/kibitz/`，正常停止时删除；OpenClaw 持续会话可能保留图像、文字和工具历史，按既有会话管理规则处理，不能声称停止就清掉全部历史。
- 复用现有 Gateway 和凭据，不读取/复制密钥，不改 OpenClaw 源码或配置。图片与启动上下文按正常 agent 流程提交给所选 provider。
- 截图失败检查屏幕录制权限；通知提交不等于一定可见，受通知权限与专注模式影响。后台允许三次连续失败后停止。
- 语音失败查看 speech_error，通知失败查看 notification_error；两路分别记录。系统音量与输出设备会影响是否听得见，不擅自改系统音量。
- 完整上下文、工具调用和历史可能增加耗时；请求串行，截图和音频独立继续，保留有限帧并记录缓冲溢出。status.adaptive 显示实际关注度及目标间隔，agent_timing 显示调用耗时；目标间隔不代表保证响应速度。
- 若启动报告缺关键文件、记忆工具、session key/workspace 不匹配或出现嵌入式回退，视为失败，不把它当作完整陪伴已接入。
- agent_session.research_tools 显示本轮实际暴露的研究相关工具；它是工具清单，不代表搜索服务或网络连通性已通过验证。

## 运行记录与反馈

每次 run/start/once/init 默认建立 `~/.kibitz/runs/<run-id>/`，持续写入 `report.md`、`report.html` 和可重建的原始事件。`status` 返回 run_directory、report_markdown、report_html。运行采集时另有 capture_directory，其中的 `events.jsonl` 与原始媒体可按需要读取。截图包含未提供给模型的帧；逐帧观察由实际看图的同一轮模型返回，不运行本地 OCR。决策摘要是模型自述，不能当作完整内部思考。停止时生成 summary.html，统计评论、拦截、延迟和宿主快照缺口。详情见项目 docs/LOGGING.md。

```bash
python3 "{baseDir}/scripts/kibitz.py" report
python3 "{baseDir}/scripts/kibitz.py" report --run <run-id> --rebuild
python3 "{baseDir}/scripts/kibitz.py" feedback --text "刚才这句认错了对象"
```

反馈默认关联最近实际通过限频的候选评论，可用 `--run` / `--turn` 指定。它只进入复盘日志，不自动改变人格或写长期记忆。运行中报告持续追加，重新打开/刷新可看新记录；停止后可重建。所有实际采集的两路原音频默认分来源归档为本地 CAF，保留采集时间，捕获于自身播报转写屏蔽之前，故回听可能包含同时说话；系统音轨仍排除辅助进程自身声音。`--no-audio-archive` 仅关闭原音频落盘，保留转写日志。暂停状态不继续采集，不能把缺口当作无声。

宿主上下文观察插件源码在 `{baseDir}/observer/`，需安装并启用 `kibitz-observer`，只注册当前运行请求。非内置插件必须允许 hooks.allowConversationAccess=true；本插件配置 allowPromptInjection=false，不修改输入。记录 llm_input 组装快照、工具及 agent_end 等可见数据，不承诺每次底层调用的最终网络载荷；缺失快照和无法获取的内部思考必须明确展示。日志默认保留7天、总量20GiB，可用 --log-retention-days / --log-max-gib 调整；只清理无活进程且未放置 KEEP 文件的运行；达到预算或写入失败会停止正常监控并留下不完整标记。运行内容只在本机，不提交到公开仓库。
