---
name: meeting
description: 从项目知识库开始会议，实时总结 Mac 截图与双路语音，在结束时写入纪要和项目结论。
metadata:
  openclaw:
    os: [darwin]
    requires:
      bins: [python3, node, swiftc, openclaw]
---

# 项目会议

从 Kibitz 仓库运行这些命令。Meeting 复用同一仓库的 Capture 和 OpenClaw Gateway。选择一个支持图像的模型。项目上下文、截图和转写会随总结请求发送给所选模型；原始录音保存在本机。

## 从知识库控制

1. 运行 `skills/meeting/macos/build.sh`，然后打开生成的 `~/Applications/Kibitz Meeting.app`。App 引用当前仓库里的脚本。
2. 用下面的 `link` 命令生成链接，把它贴到对应的 Markdown 项目页。链接打开配置面板，按「开始会议」后才加载项目上下文并开启采集。
3. 在面板选择显示器及音轨。截图按显示器采集，使用整屏共享时让面板保持收起，或在副屏查看。
4. `⌃⌥⌘R` 从已选项目开始；`⌃⌥⌘M` 展开或收起结论；`⌃⌥⌘E` 结束会议。菜单栏也可以查看状态和控制会议。面板默认显示最近的结果，可切换到完整时间线。
5. 看到「会议已归档」后，在面板或通知打开纪要。整理失败时可在面板重试。

```sh
python3 skills/meeting/scripts/meeting.py link --project 'entities/projects/项目.md'
```

面板默认使用 OpenClaw 当前配置的模型。启用截图时可在面板的「模型」栏选择一个支持图像的模型，或使用命令行的 `--model`。

## 从命令行控制

```sh
python3 skills/meeting/scripts/meeting.py start --project 'entities/projects/项目.md' --title '发布同步'
python3 skills/meeting/scripts/meeting.py status
python3 skills/meeting/scripts/meeting.py follow
python3 skills/meeting/scripts/meeting.py stop
python3 skills/meeting/scripts/meeting.py retry
```

- 默认知识库为 `~/.openclaw/workspace/brain`，可用 `--workspace` 或 `--brain` 指定。项目路径相对于知识库。用 `--reference` 增加项目资料，用 `--display` 选择显示器。
- 默认采集系统音轨、麦克风和屏幕。可用 `--no-screen`、`--no-microphone` 或 `--no-system-audio` 关闭对应输入，或用 `--audio-app BUNDLE_ID` 限定系统音轨来源。首次运行按 macOS 提示授予对应采集权限。
- 从会前项目页及其一跳链接准备有限上下文，每五秒检查新增转写和截图。模型忙时采集继续，未消费的内容会在后续批次处理。面板的「已总结至」指模型已处理的证据时间。
- 停止后先等待转写写完，再整理全部转写与代表性画面。最终纪要写入知识库 `events/meetings/`，项目页保留纪要链接和已确认的决定及行动项。原始资料、摘要时间线及开始前的上下文快照保存在 `~/.kibitz-meeting/runs/`。
