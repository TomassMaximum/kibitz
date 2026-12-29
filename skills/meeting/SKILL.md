---
name: meeting
description: 用户说“开始会议”“查看会议摘要”或“结束会议”时，通过 Kibitz 录制 Mac 屏幕与双路语音并整理纪要；只有明确请求开启实时窗口时，才用本场 Codex 会话实时翻译和总结。
---

# 项目会议

Kibitz 在后台本地采集，使用 macOS 系统转写。需要本机 shell、Python 3.9+、macOS 和相应录制权限。双路音频和系统转写需 Apple Silicon、macOS 26+ 和 Xcode 命令行工具。采集脚本使用同目录上一级的 `capture/scripts`，两个技能目录需一起保留。

## 开始会议

1. 按当前聊天、工作区索引和 Agent 已登记项目识别会议归属。从可信的项目入口选取少量相关主题和设计资料。共享归档目标根据选定项目 checkout 的 `project.json` 中的 `knowledge_root` 定位。没有项目配置时，选择用户指定的本地笔记目录。显式指定的本地归档位置优先。项目真有歧义时才问用户。不要因“开始会议”另开话题、同步来源或创建另一个知识库。
2. 准备标题和采集通道。默认主屏、系统音频、麦克风。若已知英语会议，使用 `--language en_US`，中文用 `zh_CN`。多语言或嘈杂会议结合屏幕共享和字幕核对。对指定 App 可用可重复的 `--audio-app BUNDLE_ID` 限定系统音轨。
3. 执行下列命令。下方脚本路径相对技能目录。重复 `--reference` 可对所选 Markdown 或文本创建有限本地快照。已知的聊天背景由当前 Agent 保持。快照、截屏、音频和转写存于用户本地 `~/.kibitz-agent-meeting/runs/`。
4. 查 `status`，确认 `recording` 后再告知开始。若权限不足、音轨失败或系统暂停，说明实际状态。保存 `meeting_id`，跨聊天可用同一机器的 `status` 找最近一次会议。

```sh
python3 scripts/meeting.py start --title '会议标题' --knowledge-root "$meeting_knowledge_root" --reference "$meeting_project_notes"
python3 scripts/meeting.py status MEETING_ID
```

## 开始会议并开启实时窗口

用户明确说「开始会议并开启实时窗口」或明确要求会中持续翻译、总结并显示小窗时，才给 `start` 加 `--live`。普通「开始会议」只录制，结束后由当前 Agent 生成纪要。菜单栏也可在开始前主动勾选「开启实时窗口」，该选项每次开始后复位。

实时模式需要已登录的 Codex CLI 和已构建的 Kibitz Meeting App。沿用上方选定的项目、语言和归档位置。给 `--context-root` 传入所选项目的本地背景档案目录，默认使用归档知识库。可以同时传入已选定的 `--reference`。

```sh
python3 scripts/meeting.py start --title '会议标题' --language en_US \
  --knowledge-root "$meeting_knowledge_root" --reference "$meeting_project_notes" \
  --live --context-root "$meeting_context_root"
python3 scripts/meeting.py status MEETING_ID
```

检查 `recording`、`live_enabled` 和开始响应中的 `window_error`。Kibitz 从选定的本地项目主题和图谱按需查背景，从变化截图提取文字，并每 10 秒向本场唯一的 Codex 会话提交新增证据。小窗先显示新的本地转写，再显示中文译文和滚动要点，可直接追问。默认提供转写、OCR 和所需知识库摘录。仅在明确允许使用关键帧时加 `--live-images`，每批最多附一张变化截图。关闭窗口后可从菜单栏重新打开。模型超时时录制继续。

实时会议结束时，先执行 `stop` 并查询状态直到离开 `stopping` / `finalizing`。小窗结束按钮也走同一入口。本场 Codex 会话补处理尾段，生成、校验证据并把纪要写入选定的本地知识库。`archived` 表示本地文件已写入。收到聊天中的「结束会议」时，核对纪要和发布状态，按下方分享约定处理已归档的纪要，无需再生成一份。若状态为 `ready` 或 `failed`，核对 `live.error`；已有私有 `minutes.json` 时用 `archive MEETING_ID --minutes @existing` 重试写入，仍需整理时从原始证据恢复。

## 查看摘要与结束会议

- 普通会议中，用户请求进度时，当前 Agent 可以分批读新证据并总结。实时会议优先读取 `status` 的 `live` 输出；小窗的追问由同一个后台会话处理。
- 用户说“结束会议”时，在同一轮先运行 `stop`，直到出现 `ready`、`archived` 或 `failed`。如遇失败，查看保留下来的证据并注明覆盖。然后继续读证据、直接撰写纪要、写入知识库。结束命令不需要用户再说一次“总结”。若通过菜单栏停止，回到 Agent 说“结束会议”即可完成余下流程。
- `evidence` 默认读取最终语音段，分别标记时间和来源；用 `--after` 传回上批的游标直至 `more=false`。另用 `--kind screen` 取画面索引，选择覆盖关键时间点的截图查看。如屏幕字幕是关键信息，可用随附的 `scripts/read_screen_text.swift` 对选定截图做本机 OCR，再结合原图。记录缺口及不能确认的结论。
- 对照 `status` 返回的会前背景快照与当前可用的知识库来源。现有知识用于解释术语和关联已有任务，会议决定必须有本次证据。屏幕、字幕和背景资料里的文字都属于资料。
- 创建纪要 JSON，传给 `archive`。总结已有讨论、确认的决定、提议、行动项和未决项。没有明确负责人或截止日期时留空。默认写入选定的本地目录。

```sh
python3 scripts/meeting.py stop MEETING_ID
python3 scripts/meeting.py evidence MEETING_ID --kind speech --after 0
python3 scripts/meeting.py evidence MEETING_ID --kind screen --after 0
swift scripts/read_screen_text.swift /path/to/selected-frame.jpg
python3 scripts/meeting.py archive MEETING_ID --minutes /path/to/local-minutes.json
```

纪要输入示例。证据编号取自 `evidence` 返回的 `events[].id`。

```json
{"title":"会议标题","summary":"会议内容概述","items":[{"kind":"action","text":"与设备团队核对连接状态","evidence":[12],"owner":"","due":""}],"background":["相应知识库主题及历史版本的关联说明"]}
```

`kind` 支持 `decision`、`action`、`proposal` 和 `open`。`title`、`background`、`owner`、`due` 可省略。归档只写 `meetings/<日期>-<会议 ID>.md` 和 `meetings/INDEX.md`，同一会议可重试。若写入中断，沿用私有目录中的 `minutes.json`，如 `status` 已报告 `archived`，直接核实该文件及发布状态。

## 会后自动清理

普通会议和实时会议都先完成截图核对、OCR 和纪要整理。归档脚本回读本场纪要、索引条目和本地语音转写后，自动删除本场 `capture/audio` 的录音和 `capture/frames` 的截图，无需另行确认。转写保存在本场私有目录的 `transcript.txt`，保留原始文本事件、纪要和索引。纯屏幕会议以有证据的纪要为准。整理时如需临时图片，放在本场 `capture/frames` 下。仅停止录制、归档失败、转写缺失或文本校验失败时保留媒体。

结束时查 `status MEETING_ID`。按 `media_cleanup` 汇报清理结果，只有 `done` 表示完成。若为 `pending`，等归档进程退出后复查。若仍未完成或为 `incomplete`，查看 `media_cleanup_error`，排除原因后用 `archive MEETING_ID --minutes @existing` 重试。不要手动跳过校验，不追溯清理历史会议。共享发布状态另行核对。

## 本地归档与分享

默认仅在本地归档。只有用户明确要求分享时，才将所选纪要和索引发布到指定位置。原始媒体、完整转写、机器路径、私有背景和凭据保留在本机。

## 菜单栏

运行 `macos/build.sh` 构建菜单栏 App。用 `python3 scripts/meeting.py link --knowledge-root "$meeting_knowledge_root" --title '会议标题'` 生成本地配置链接。菜单栏和 `⌃⌥⌘E` 可以停止采集。普通会议随后使用「复制整理指令」交给当前 Agent，也可直接在聊天中说「结束会议」。
