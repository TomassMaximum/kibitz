# Kibitz 可复盘运行记录

2026-11-02 实现。模型观察与程序行为记录在同一条时间线；没有本地 OCR，也不为了日志额外调用一次视觉模型。

## 输出

每次运行默认创建 `~/.kibitz/runs/YYYYMMDD-HHMMSS-随机后缀/`：

- `report.html`、`report.md`：运行中持续追加的可读记录；浏览器刷新即可看到新内容。
- `summary.html`、`summary.json`：停止时的事件统计、候选评论选择频率、限频原因、完整 agent 调用延迟中位值/P95，以及缺失宿主输入快照的请求编号。调用延迟不是纯推理或语音端到端延迟。
- `manifest.json`：配置、会话键、运行状态、记录范围、错误和宿主覆盖情况。
- `events.jsonl`：追加式原始时间线；失败、取消和未消费数据同样保留。
- `capture/`：采集事件、按文件内容去重的截图、系统输出与麦克风各自约60秒分段的 CAF 音频。
- `artifacts/`：Kibitz 发送的完整请求、解析前保存的原始响应和按版本归档的活动笔记。
- `observer/`：宿主事件、按内容去重的上下文/历史消息/工具定义与结果，以及展开引用后的可读详情页。
- `recording-error.json`：写入失败、队列超限或磁盘预算不足时的明确标记（磁盘完全不可写时无法保证该文件能建立）。

报告按事件时间追加，并用同一请求 UUID 关联观察输入、宿主模型/工具事件、原始返回和执行结果；宿主钩子异步到达，因此文档的追加顺序可能晚于事件的实际时间，查看 time/runId 可对齐。截图编号贯穿整个运行，不会把模型没见过的帧补写成已解析。

## 采集文件

独立 Capture 默认写入 `~/.capture/runs/<run-id>/`，Kibitz 写入运行目录下的 `capture/`。两者使用同一套采集格式。独立 Capture 命令管理它自己的会话。拆分前的 Kibitz 运行将截图保存在 `artifacts/`，录音保存在 `audio/`。

独立 Capture 会话的 `manifest.json` 记录采集状态。Kibitz 的运行清单通过 `capture_events` 指向采集索引。两者的采集索引 `events.jsonl` 每行包含 `seq`、`event`、`time`、`data`。活跃会话可按 `seq` 增量读取完整行，使用采集发生时间对齐各通道。截图事件的 `data` 有 `frame_id`、`captured_at` 和相对采集目录的 `artifact`。音频事件在 `data` 中提供 `source`、`capture_epoch` 与原生 `payload`，包含最终转写、缺口和录音分段状态。读录音时使用已关闭分段的 `artifact`。Kibitz 的报告链接到本次运行的采集文件，并保留模型输入、返回和宿主工具轨迹。

## 模型字段

当前为九字段协议：summary、notebook_update、screen_changed、interest、comment、attention、frame_observations、decision、dialogue。完整笔记改为按版本局部维护，见 [多线活动与口头回答](NOTEBOOK.md)。其中逐帧与决策字段为：

```json
{
  "frame_observations": [
    {"frame_id":"F000001","status":"read","observed":"直接看到的活动相关内容","visible_text":"清晰读到的相关文字","uncertainties":"无法确认的内容"}
  ],
  "decision": {"action":"silent","basis":"简短的结论与依据，不是内部推理过程","evidence":["F000001"]}
}
```

每张实际提供的截图必须恰好返回一项，编号不能重复、缺失或冒用；无法读取用 unavailable 并说明原因。逐帧内容只来自对应图片，音频/前情/研究不能伪装成从图中所见。activity_notebook 维护多线连续活动理解，输出 notebook_update 的局部修改。报告只展示版本差异，每个新版本提供完整 HTML/JSON，不重复铺全文；原始模型输入仍完整保留实际快照。决策摘要与模型候选评论先保存于原始响应；程序随后单独记录首轮静默、重复、兴趣、限频、通知和播报等实际行为。模型自述仍可能漏报或看错，不等于完整还原视觉内部表征。未暴露的内部思考不可获取，默认不为日志开启 thinking。

## 音频

两路最终转写和关键事件在入模型队列之前记录，包含原生 received_at、发生时间、Python 收到时间、source 和 capture_epoch；即使队列后来消费、运行停止或缓冲溢出也保留已有日志。模型输入也带 epoch，避免重启后重复的 segment id 混淆。音量记录改为10秒汇总，持续相同的人声状态去重；原生电平5秒、人声同状态10秒心跳，变化立即记录。最终转写、缺口与原音频归档不因这些汇总而丢弃，见 [音频节奏](NOTEBOOK.md)。

原音频记录的是系统实际采到的信号，不是整个声学世界。保留原采样格式的 CAF，未承诺压缩；磁盘占用依采样率与通道数变化。保存点在 ASR 自身播报屏蔽之前，因此可回听被屏蔽时同时发生的话语，但这些话语未被当作模型已经听见。系统输出依旧排除辅助进程自己的播放，不凭空补入。关闭输入通道时没有相应录音；锁屏/合盖/休眠/会话失活时硬停止采集与录音，解锁另起 capture_epoch。写入队列有界，失败显式报告。`--no-audio-archive` 不保存原音频，仍记录转写和状态。

## 宿主观察与边界

插件源码随 skill 位于 `skills/kibitz/observer/`。本机通过官方 CLI 链接安装，只开启本插件的会话观察权限，禁止提示词注入：

```bash
openclaw plugins install --link /绝对路径/kibitz/skills/kibitz/observer
openclaw plugins enable kibitz-observer
openclaw config set plugins.entries.kibitz-observer.hooks '{"allowConversationAccess":true,"allowPromptInjection":false}' --strict-json
openclaw gateway restart
```

插件仅接受由活着的 Kibitz worker 为具体请求建立的短期登记，校验请求编号、独立会话键、进程、运行 manifest 和过期时间；不归档其他聊天。登记在正常退出后移除，崩溃后会因进程失活/过期而失效。工具钩子未提供 runId 时，仅沿用该会话中已经确认的活动请求。插件不调用模型、不改变提示词、不读取认证配置或记录请求认证头。已知认证结构字段会被省略；屏幕/普通文字里可能有私人内容，本机原始记录不是脱敏分享包。

`llm_input` 捕获宿主的组装阶段 systemPrompt、当前 prompt、historyMessages、tools 和图片数量；图片原件由 Kibitz 归档。`llm_output`、`agent_end`、工具前后钩子和压缩事件保留宿主实际暴露的数据；model_call_started/ended 记录各次底层调用编号及耗时。一个观察轮次可能有多次底层调用。

**当前公开钩子不提供每一次工具续接后、经过提供商适配后的完整网络请求体。** 组装快照和最终会话轨迹不能冒充最终网络载荷；manifest/报告固定标注 provider_wire_payloads_recorded=false。缺失 llm_input 的请求逐项列出。提供商未返回的内部系统提示、隐式处理及内部思考不在可观察范围内。尚未做最终网络载荷跟踪，不为这一功能改写宿主源码或替换模型提供商。

## 使用

```bash
python3 skills/kibitz/scripts/kibitz.py start
python3 skills/kibitz/scripts/kibitz.py report
python3 skills/kibitz/scripts/kibitz.py feedback --text "刚才那句把视频玩家当成我了"
python3 skills/kibitz/scripts/kibitz.py feedback --run <run-id> --turn <请求UUID> --text "具体反馈"
python3 skills/kibitz/scripts/kibitz.py report --run <run-id> --rebuild
```

report 返回可点击的文件路径，不自动启动浏览器或外部服务。反馈没有可关联评论时保留为运行级反馈；不会自动注入下一轮陪伴或修改长期 brain。当前运行报告由后台写入，不支持同时重建；停止后可从完整 JSONL 事件恢复，忽略崩溃时末尾未写完的一行。

文件目录私有（700/600），原始事件、图片、音频和宿主上下文不进入 Git。默认7天/20GiB，可用 --log-retention-days / --log-max-gib 调整；仅清理无活进程且未放 KEEP 的运行，正在运行及 KEEP 保护数据不会被静默删除。若保护数据使预算无法满足，则停止记录及正常监控；可移走旧数据后再次启动。KEEP 是本地文件标记，不意味着备份或加密。清理以整次运行为单位，不拆掉某轮的关联证据。

## 验证

运行 `python3 -m unittest discover -s . -p 'test*.py' -q` 和 `node test_observer.mjs`。测试覆盖帧归档/去重、同轮编号校验、解析失败保留、两路转写时间、网页转义、反馈、日志失败、保留策略及原有暂停/回收行为。

`python3 verify_run_log.py` 使用本机 TTS 合成文件，经同一流式路径送入两路识别和录音，不播放声音、不捕获设备；检查两路转写、CAF 可解码、记录事件及进程回收。`python3 verify_log_context.py` 使用两轮合成色块图和一个临时 read 工具标记，实际调用完整普通 agent，核验逐帧报告、宿主上下文和工具调用记录。结果保存在忽略提交的 `.checks/run-log-*.json`。
