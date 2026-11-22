---
name: capture
description: 在本机 Mac 上按需采集屏幕截图、系统音轨和麦克风录音，实时读取采集时间线，或在结束后整理会议、课程等内容。
metadata:
  openclaw:
    os: [darwin]
    requires:
      bins: [python3, swiftc]
---

# 本机采集

用 `scripts/capture.py` 开始、查询、停止和清理采集。在 Skill 目录下执行下面的命令，或使用脚本的绝对路径。按用户的任务选择需要的通道。音频采集与本地转写需要 Apple Silicon、macOS 26+ 和相应 SDK 的 Xcode 命令行工具。遇到屏幕、系统音频或麦克风权限错误，查看运行状态并按 macOS 提示处理。

```sh
# 线上会议，采集对方音轨和本机麦克风。
python3 scripts/capture.py start --system-audio --microphone
# 需要屏幕证据时可加 --screen。
python3 scripts/capture.py status RUN_ID
python3 scripts/capture.py stop RUN_ID
python3 scripts/capture.py delete RUN_ID
```

`start` 后保存输出中的 `run_id`、`directory` 和 `events`。后台进程持续采集。`status` 用于区分启动、采集、暂停、停止和失败，按返回状态判断录制是否已开始。默认存放在 `~/.capture/runs/RUN_ID/`。如需自定义目录，每个命令都在子命令之前加 `--home PATH`。用 `--audio-language` 设置转写语言，默认 `zh_CN`。用 `--audio-app BUNDLE_ID` 限定系统音轨来源，参数可重复。`--screen-interval SECONDS` 设置空闲时的截图间隔上限，默认 5 秒。

## 读取和整理

- `manifest.json` 记录采集状态，`events.jsonl` 按行追加截图、最终转写、音频分段和缺口事件。事件携带时间和来源，媒体路径相对于本次采集目录。原始录音与系统音轨分开保存。
- 实时使用时按需读取 `events.jsonl` 新增的完整行，末尾未写完的一行留给下次读取。按事件里的文件路径取证；需要回放原音时选择已封口的音频分段。
- 事后使用时先执行 `stop`，等它返回 `active: false` 和 `status: stopped`，再读完时间线。可先筛转写，再用来源和时间核对关键录音或截图。暂停或失败的时段以事件记录为准。
- 将摘录、纪要或记忆写到采集目录外的目标位置。按任务要求清理原始资料时，先核对整理结果已经保存，再对相同 `run_id` 执行 `delete`。删除以本次采集目录为单位。
