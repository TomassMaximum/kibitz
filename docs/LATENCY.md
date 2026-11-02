# 完整 OpenClaw 调用链优化

## 改动

默认传输从每轮启动 `openclaw agent`，改为一个常驻 Node.js 进程，通过安装包公开导出的 `openclaw/plugin-sdk/gateway-runtime` 调用正常 `agent` RPC。SDK 在进程内只加载一次；每次 RPC 的连接仍由 SDK 建立和关闭，并非复用同一条长连接。

Python 从选定的 OpenClaw 可执行文件解析安装位置及 package.json 的公开 export，不绑定内部哈希文件名。认证与配置解析交给 OpenClaw；不读取、复制或记录凭据，不修改宿主源码、插件或配置。

保持同一个主 agent、固定普通会话、完整人格与启动注入、历史、共享 brain 文件工具及既有模型。请求明确指定 full prompt / full bootstrap / default run kind、thinking off、deliver false。启动报告仍校验必要文件、工具、工作区和会话；不采用原始推理或精简子代理。

每轮 `cleanupBundleMcpOnRunEnd=true` 保留。独立会话中交错比较开关各四轮，关闭清理没有显示稳定收益，不能据此删除生命周期约束，也不能推断真实复杂工具场景中清理没有成本。

请求以唯一 idempotency key 调用，取消按对应 runId 和专用 session key 提交 `chat.abort`，再结束本地请求。超时、SDK 错误、停止、父进程输入关闭都会走取消/回收。SDK 无法提交取消时，Python 尝试官方 CLI 的独立取消调用；它不会重发 agent 请求。错误输出固定化，SDK/插件日志不进入协议或状态。

SDK 不可用或响应未核验时明确失败，不静默切换路径。兼容模式：

```bash
python3 skills/kibitz/scripts/kibitz.py start --agent-transport cli
```

## 对照结果（2026-10-30）

环境为本机 OpenClaw 2026.7.1-2、deepseek/deepseek-v4-flash。用一个独立普通会话先完成正常启动，再对同一条观察消息交替运行 CLI / SDK / SDK / CLI / CLI / SDK。使用两张合成静态图；每轮返回35个输出 token。完整注入与同一 session id 均核验通过，两条路径都保留 MCP 清理。

| 指标，中位数（各3轮） | 每轮 CLI | 常驻 SDK |
| --- | ---: | ---: |
| `agent_turn` 总耗时 | 5172ms | 2375ms |
| 请求耗时 | 5171ms | 2373ms |
| agent 返回的 `meta.durationMs` | 1880ms | 2114ms |
| 请求耗时减 `meta.durationMs` | 2825ms | 271ms |

中位数分别计算，不应把各行中位数相减当作逐轮残差。残差包含调用启动、调度、连接与响应处理，也可能包含 agent 元数据计时之外的服务端步骤，不是纯网络时间；`durationMs` 同样不是纯模型推理时间。

本批启动 SDK 进程559ms，其中模块加载502ms；首次正常启动轮次共6015ms，含读取启动文件等 agent 工作。常驻进程的后续请求不再支付这笔本地进程/模块加载成本。以上样本支持减少反复 CLI 启动的收益，不能据此承诺真实语音响应2秒或长期运行始终快同样比例。

旧真实运行20轮无评论样本的完整调用中位数约15.6秒。根据会话追加时间粗拆的调用前段约7.2秒、消息记录到最终追加约4.8秒、尾段约3.8秒，旧观察事件仅秒级时间戳，边界有约1秒误差；这些区间不是独立函数计时，不能直接认定全部来自 CLI 或清理。

现有真实会话日志约53MB，单独读取与 JSON 解析本次约0.3秒；这不能代表完整历史重放、图像处理或提示构建成本。原生历史克隆因 OpenClaw 的 token 估算超过上限而被拒绝，本轮没有绕过限制、压缩或清空真实会话。因此本批未得到真实长历史下的新旧路径 A/B。仍需用新计时记录检查长期陪伴表现。

## 记录与复现

`state.agent_timing`、`session.json` 的 `timing` 及每轮 observation 的 `agent_timing` 包含：

- `transport`：sdk / cli。
- `transport_startup_ms`：SDK 进程首次启动耗时，复用时为0；CLI 不单独拆分，记 null。
- `sdk_load_ms`：该常驻进程的模块加载耗时，随诊断保留，不表示每轮重新加载。
- `transport_pid`：用于核对 SDK 进程复用。
- `request_ms`：SDK 就绪后到请求结果，或完整 CLI 命令耗时。
- `gateway_duration_ms`：agent 原样返回的 `meta.durationMs`，未知为 null。
- `outside_gateway_ms`：逐轮请求耗时减上述 durationMs，未知为 null。
- `total_ms`：本次完整 agent_turn 的准备、启动和结果核验耗时。

观察事件新增毫秒时间戳。旧 `model_ms` 为兼容保留，仍包含完整 agent 调用而非纯推理。截图、语音识别出句、等待上一轮完成、限频、通知和播报都不包含在该 SDK 请求对照中。本批对照时观察仍串行、目标间隔5秒；后续已按 [连续控频](ADAPTIVE.md) 分离截图与模型调度。

```bash
python3 -m unittest discover -s . -p 'test*.py' -v
python3 verify_integration.py
python3 verify_latency.py
```

`verify_latency.py` 会进行七个真实完整 agent 轮次（一轮启动、六轮对照），使用独立测试会话与合成图片，不采集屏幕或音频，不通知、不写长期记忆。结果在忽略提交的 `.checks/transport-latency-report.json`；合成图片和本地临时状态正常退出后删除，OpenClaw 测试会话历史按宿主规则保留。

## 验证范围

45项本地检查通过，新增检查覆盖进程复用、完整请求参数及上下文校验、模型继承身份、取消、父进程输入关闭、错误脱敏、崩溃后不重放及公开 SDK 定位。真实集成验证通过完整注入、临时 brain 记录读取/写入/编辑/清理、会话续接和随机图片识别，报告为 `.checks/verification-report.json`。

独立真实取消测试在进行中的无工具轮次请求停止，约76ms后确认取消已提交且本地常驻进程已回收；随后 `agent.wait` 确认该 run 终止，不再运行。记录在 `.checks/sdk-cancel-report.json`。该单例不代表所有外部工具都能同样快地结束。

仍未验收真实长视频的理解质量、长时间语音交互延迟或所有异常下的第三方工具回收；这次只优化调用运输与生命周期，不改发言频率、音频出句或活动笔记策略。
