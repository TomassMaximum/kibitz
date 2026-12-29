import AppKit
import Carbon.HIToolbox
import UserNotifications

private let labels = [
    "starting": "正在加载项目上下文或启动采集",
    "recording": "正在采集",
    "paused": "采集已暂停",
    "stopping": "正在停止采集",
    "finalizing": "正在用本场 Codex 会话整理纪要",
    "ready": "采集已结束，请在 Agent 中整理纪要",
    "archived": "会议已归档",
    "failed": "会议处理失败",
    "idle": "尚未开始会议"
]

private final class MeetingPanel: NSPanel {
    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { false }
}

final class MeetingApp: NSObject, NSApplicationDelegate, UNUserNotificationCenterDelegate {
    private let center = UNUserNotificationCenter.current()
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let panel = MeetingPanel(
        contentRect: NSRect(x: 0, y: 0, width: 500, height: 490),
        styleMask: [.titled, .closable, .resizable, .utilityWindow, .nonactivatingPanel],
        backing: .buffered, defer: false
    )
    private let settings = NSStackView()
    private let knowledgeRoot = NSTextField(string: "")
    private let titleField = NSTextField(string: "")
    private let language = NSTextField(string: "zh_CN")
    private let display = NSPopUpButton()
    private let screen = NSButton(checkboxWithTitle: "截屏", target: nil, action: nil)
    private let systemAudio = NSButton(checkboxWithTitle: "系统音轨", target: nil, action: nil)
    private let microphone = NSButton(checkboxWithTitle: "麦克风", target: nil, action: nil)
    private let liveOption = NSButton(checkboxWithTitle: "开启实时窗口", target: nil, action: nil)
    private let status = NSTextField(wrappingLabelWithString: "")
    private let liveStatus = NSTextField(wrappingLabelWithString: "")
    private let liveSpeech = NSTextField(wrappingLabelWithString: "")
    private let liveScroll = NSScrollView()
    private let liveText = NSTextView()
    private let question = NSTextField(string: "")
    private let askButton = NSButton(title: "发送", target: nil, action: nil)
    private let questions = NSStackView()
    private let startButton = NSButton(title: "开始会议  ⌃⌥⌘R", target: nil, action: nil)
    private let stopButton = NSButton(title: "结束会议  ⌃⌥⌘E", target: nil, action: nil)
    private let archiveButton = NSButton(title: "打开知识库纪要", target: nil, action: nil)
    private let retryButton = NSButton(title: "复制整理指令", target: nil, action: nil)
    private let zone = DispatchQueue(label: "kibitz.meeting.cli", qos: .userInitiated)
    private var current: [String: Any] = [:]
    private var polling = false
    private var actionPending = false
    private var asking = false
    private var contextRoot: String?
    private var requestedMeeting: String?
    private var failure: String?
    private var shortcutFailure: String?
    private var hotkeys: [EventHotKeyRef] = []
    private var eventHandler: EventHandlerRef?
    private var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        center.delegate = self
        buildPanel()
        buildMenu()
        installShortcuts()
        refresh()
        let refreshTimer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            self?.refresh()
        }
        RunLoop.main.add(refreshTimer, forMode: .common)
        timer = refreshTimer
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard let url = urls.first,
              let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme == "kibitz-meeting" else { return }
        if parts.host == "live", let id = parts.queryItems?.first(where: { $0.name == "id" })?.value {
            requestedMeeting = id
            showRequestedMeeting()
            refresh()
            return
        }
        guard parts.host == "prepare",
              let path = parts.queryItems?.first(where: { $0.name == "root" })?.value,
              !path.isEmpty else { return }
        guard !isBusy else {
            failure = "请先结束当前会议。"
            showPanel()
            return
        }
        knowledgeRoot.stringValue = path
        titleField.stringValue = parts.queryItems?.first(where: { $0.name == "title" })?.value ?? ""
        liveOption.state = parts.queryItems?.first(where: { $0.name == "live" })?.value == "1" ? .on : .off
        contextRoot = parts.queryItems?.first(where: { $0.name == "context" })?.value
        failure = nil
        showPanel()
    }

    private var phase: String { current["status"] as? String ?? "idle" }
    private var isBusy: Bool {
        actionPending || ["starting", "recording", "paused", "stopping", "finalizing"].contains(phase)
    }

    private func buildMenu() {
        let menu = NSMenu()
        menu.autoenablesItems = false
        for (title, action) in [
            ("打开会议窗口  ⌃⌥⌘M", #selector(showPanel)),
            ("开始会议  ⌃⌥⌘R", #selector(startMeeting)),
            ("结束会议  ⌃⌥⌘E", #selector(stopMeeting)),
            ("退出 Kibitz 会议", #selector(NSApplication.terminate(_:)))
        ] {
            let entry = NSMenuItem(title: title, action: action, keyEquivalent: "")
            entry.target = action == #selector(NSApplication.terminate(_:)) ? NSApp : self
            menu.addItem(entry)
        }
        item.menu = menu
    }

    private func row(_ views: [NSView]) -> NSStackView {
        let stack = NSStackView(views: views)
        stack.spacing = 8
        return stack
    }

    private func buildPanel() {
        panel.title = "Kibitz 会议"
        panel.minSize = NSSize(width: 450, height: 350)
        panel.level = .floating
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient, .ignoresCycle]
        panel.hidesOnDeactivate = false
        panel.isReleasedWhenClosed = false
        panel.center()
        knowledgeRoot.placeholderString = "知识库目录绝对路径"
        titleField.placeholderString = "输入会议标题"
        language.placeholderString = "zh_CN 或 en_US"
        for checkbox in [screen, systemAudio, microphone] { checkbox.state = .on }
        settings.orientation = .vertical
        settings.alignment = .leading
        settings.spacing = 8
        for view in [row([NSTextField(labelWithString: "知识库"), knowledgeRoot]),
                     row([NSTextField(labelWithString: "标题"), titleField]),
                     row([NSTextField(labelWithString: "转写语言"), language]),
                     row([screen, systemAudio, microphone, display]), liveOption] {
            settings.addArrangedSubview(view)
        }
        knowledgeRoot.widthAnchor.constraint(greaterThanOrEqualToConstant: 300).isActive = true
        titleField.widthAnchor.constraint(greaterThanOrEqualToConstant: 300).isActive = true
        language.widthAnchor.constraint(greaterThanOrEqualToConstant: 300).isActive = true
        for (button, action) in [(startButton, #selector(startMeeting)), (stopButton, #selector(stopMeeting)),
                                 (archiveButton, #selector(openArchive)), (retryButton, #selector(retryArchive))] {
            button.target = self
            button.action = action
        }
        let content = NSView()
        panel.contentView = content
        question.placeholderString = "问一下刚才的讨论"
        question.target = self
        question.action = #selector(askQuestion)
        askButton.target = self
        askButton.action = #selector(askQuestion)
        questions.addArrangedSubview(question)
        questions.addArrangedSubview(askButton)
        questions.spacing = 8
        liveText.isEditable = false
        liveText.isSelectable = true
        liveText.font = .systemFont(ofSize: 14)
        liveText.textContainerInset = NSSize(width: 8, height: 8)
        liveText.isVerticallyResizable = true
        liveText.isHorizontallyResizable = false
        liveText.autoresizingMask = [.width]
        liveText.textContainer?.widthTracksTextView = true
        liveScroll.documentView = liveText
        liveScroll.hasVerticalScroller = true
        liveScroll.borderType = .bezelBorder
        liveStatus.font = .monospacedDigitSystemFont(ofSize: 12, weight: .medium)
        liveStatus.textColor = .secondaryLabelColor
        liveSpeech.font = .systemFont(ofSize: 12)
        liveSpeech.maximumNumberOfLines = 3
        liveSpeech.lineBreakMode = .byTruncatingTail
        let buttons = row([startButton, stopButton, retryButton, archiveButton])
        let stack = NSStackView(views: [settings, status, liveStatus, liveSpeech, liveScroll, questions, buttons])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 12
        stack.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: content.topAnchor, constant: 16),
            stack.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -16),
            stack.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 16),
            stack.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -16),
            status.widthAnchor.constraint(equalTo: stack.widthAnchor),
            liveStatus.widthAnchor.constraint(equalTo: stack.widthAnchor),
            liveSpeech.widthAnchor.constraint(equalTo: stack.widthAnchor),
            liveScroll.widthAnchor.constraint(equalTo: stack.widthAnchor),
            liveScroll.heightAnchor.constraint(greaterThanOrEqualToConstant: 140),
            questions.widthAnchor.constraint(equalTo: stack.widthAnchor)
        ])
        refreshDisplays()
        displayState()
    }

    private func refreshDisplays() {
        var count: UInt32 = 0
        guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else {
            if display.numberOfItems == 0 { display.addItem(withTitle: "显示器 1") }
            return
        }
        var displays = [CGDirectDisplayID](repeating: 0, count: Int(count))
        guard CGGetActiveDisplayList(count, &displays, &count) == .success else { return }
        let previous = display.selectedItem?.representedObject as? CGDirectDisplayID
        display.removeAllItems()
        for (offset, ident) in displays.prefix(Int(count)).enumerated() {
            let match = NSScreen.screens.first {
                ($0.deviceDescription[NSDeviceDescriptionKey("NSScreenNumber")] as? NSNumber)?.uint32Value == ident
            }
            display.addItem(withTitle: "\(offset + 1) · \(match?.localizedName ?? "显示器")")
            display.lastItem?.representedObject = ident
            if ident == previous { display.selectItem(at: offset) }
        }
    }

    @objc private func showPanel() {
        if !isBusy { refreshDisplays() }
        displayState()
        panel.orderFrontRegardless()
        panel.makeKey()
    }

    private func showRequestedMeeting() {
        if let requestedMeeting, current["meeting_id"] as? String == requestedMeeting,
           current["live_enabled"] as? Bool == true {
            self.requestedMeeting = nil
            panel.orderFrontRegardless()
        }
    }

    private func togglePanel() {
        if panel.isVisible { panel.orderOut(nil) }
        else { showPanel() }
    }

    @objc private func startMeeting() {
        guard !isBusy else { return }
        let path = knowledgeRoot.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !path.isEmpty else {
            failure = "请输入知识库目录，或通过会议链接打开。"
            showPanel()
            return
        }
        guard [screen, systemAudio, microphone].contains(where: { $0.state == .on }) else {
            failure = "请至少启用一路采集。"
            showPanel()
            return
        }
        var args = ["start", "--knowledge-root", path, "--title", titleField.stringValue,
                    "--display", String(max(1, display.indexOfSelectedItem + 1)),
                    "--language", language.stringValue]
        if screen.state == .off { args.append("--no-screen") }
        if systemAudio.state == .off { args.append("--no-system-audio") }
        if microphone.state == .off { args.append("--no-microphone") }
        if liveOption.state == .on {
            args.append("--live")
            if let contextRoot { args += ["--context-root", contextRoot] }
        }
        liveOption.state = .off
        center.requestAuthorization(options: [.alert, .sound]) { _, _ in }
        panel.orderOut(nil)
        act(args, reopenOnError: true)
    }

    @objc private func stopMeeting() {
        guard ["starting", "recording", "paused"].contains(phase), !actionPending,
              let ident = current["meeting_id"] as? String else { return }
        act(["stop", ident, "--no-wait"])
    }

    @objc private func askQuestion() {
        let text = question.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard phase == "recording", !actionPending, !asking, !text.isEmpty,
              current["live_enabled"] as? Bool == true,
              let ident = current["meeting_id"] as? String else { return }
        guard text.unicodeScalars.count <= 1000 else {
            failure = "请输入 1–1000 字的会议问题。"
            displayState()
            return
        }
        asking = true
        failure = nil
        displayState()
        command(["ask", ident, "--question", "-"], input: text) { [weak self] result in
            guard let self else { return }
            asking = false
            if result["queued"] as? Bool == true { question.stringValue = "" }
            else { failure = result["error"] as? String }
            displayState()
        }
    }

    @objc private func retryArchive() {
        guard ["ready", "failed"].contains(phase),
              let ident = current["meeting_id"] as? String else { return }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString("结束会议 \(ident)，请按 meeting 技能整理并归档。", forType: .string)
    }

    @objc private func openArchive() {
        if let path = current["archive"] as? String { openArchiveFile(path) }
    }

    private func openArchiveFile(_ path: String) {
        if NSWorkspace.shared.urlForApplication(withBundleIdentifier: "md.obsidian") != nil {
            var link = URLComponents()
            link.scheme = "obsidian"
            link.host = "open"
            link.queryItems = [URLQueryItem(name: "path", value: path)]
            if let url = link.url, NSWorkspace.shared.open(url) { return }
        }
        NSWorkspace.shared.open(URL(fileURLWithPath: path))
    }

    private func act(_ args: [String], reopenOnError: Bool = false) {
        actionPending = true
        failure = nil
        displayState()
        command(args) { [weak self] result in
            guard let self else { return }
            actionPending = false
            accept(result)
            if reopenOnError, failure != nil { showPanel() }
        }
    }

    private func refresh() {
        guard !polling, !actionPending else { return }
        polling = true
        command(["status", "--preview"]) { [weak self] result in
            guard let self else { return }
            polling = false
            if !actionPending { accept(result, poll: true) }
        }
    }

    private func accept(_ result: [String: Any], poll: Bool = false) {
        if let error = result["error"] as? String, result["status"] == nil {
            failure = error
        } else {
            let old = phase
            let hadStatus = current["status"] != nil
            current = result
            if !poll { failure = nil }
            if hadStatus && phase != old {
                if phase == "recording" && old == "starting" { notify("会议采集已开始") }
                if phase == "ready" {
                    let message = result["live_enabled"] as? Bool == true
                        ? "会议已停止，请查看纪要恢复指令" : "会议已停止，请在 Agent 中整理纪要"
                    notify(message)
                }
                if phase == "archived" { notify("会议已归档", archive: result["archive"] as? String) }
                if phase == "failed" { notify("会议处理失败，请查看会议面板") }
            }
        }
        displayState()
        showRequestedMeeting()
    }

    private func displayState() {
        let isLive = current["live_enabled"] as? Bool == true
        let headline = isLive && phase == "ready" ? "录制已结束，实时纪要需要恢复" : (labels[phase] ?? phase)
        var lines = [headline]
        if let title = current["title"] as? String, isBusy { lines[0] += " · " + title }
        if let error = failure ?? current["error"] as? String {
            lines.append(error)
        }
        if let shortcutFailure { lines.append(shortcutFailure) }
        if let error = current["window_error"] as? String { lines.append(error) }
        status.stringValue = lines.joined(separator: "\n")
        settings.isHidden = isBusy
        startButton.isHidden = isBusy
        stopButton.isHidden = !["starting", "recording", "paused", "stopping"].contains(phase)
        stopButton.isEnabled = !actionPending && phase != "stopping"
        archiveButton.isHidden = current["archive"] == nil
        retryButton.isHidden = !["ready", "failed"].contains(phase)
        liveStatus.isHidden = !isLive
        liveSpeech.isHidden = !isLive
        liveScroll.isHidden = !isLive
        questions.isHidden = !isLive || !["starting", "recording", "paused"].contains(phase)
        askButton.isEnabled = isLive && phase == "recording" && !asking && !actionPending
        if isLive { renderLive() }
        item.button?.title = phase == "recording" ? "● 会议" : (isBusy ? "◐ 会议" : "会议")
        item.button?.toolTip = headline
    }

    private func renderLive() {
        let live = current["live"] as? [String: Any] ?? [:]
        let parser = ISO8601DateFormatter()
        parser.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        var progress: [String] = []
        if let through = live["through"] as? String, let date = parser.date(from: through) {
            progress.append("已处理至 " + date.formatted(date: .omitted, time: .standard))
        }
        switch live["phase"] as? String {
        case "connecting": progress.append("正在连接 Codex 并加载会前背景")
        case "thinking": progress.append("正在分析新增内容")
        case "error": progress.append("\(live["error"] as? String ?? "分析延迟")")
        default: break
        }
        if let error = live["screen_error"] as? String { progress.append(error) }
        liveStatus.stringValue = progress.joined(separator: " · ")
        liveStatus.isHidden = progress.isEmpty
        let speech = current["recent_speech"] as? [[String: Any]] ?? []
        let spoken = speech.compactMap { $0["text"] as? String }
        let spokenAt = (speech.first?["at"] as? String).flatMap { parser.date(from: $0) }
        let liveLabel = ["实时转写", spokenAt?.formatted(date: .omitted, time: .standard)]
            .compactMap { $0 }.joined(separator: " ")
        liveSpeech.isHidden = spoken.isEmpty
        let transcript = spoken.isEmpty ? "" : liveLabel + "  " + spoken.joined(separator: "  ·  ")
        if liveSpeech.stringValue != transcript { liveSpeech.stringValue = transcript }

        var lines: [String] = []
        if let recent = live["translations"] as? [[String: Any]], !recent.isEmpty {
            lines += ["最新译文"] + recent.suffix(6).reversed().compactMap { $0["text"] as? String }
        }
        if let answer = live["answer"] as? String, !answer.isEmpty {
            lines += ["", "问  " + (live["question"] as? String ?? ""), "答  " + answer]
        }
        if let summary = live["summary"] as? String, !summary.isEmpty {
            lines += ["", "当前要点", summary]
        }
        let kinds = ["decision": "已确认", "action": "行动项", "proposal": "提议", "open": "待确认"]
        if let items = live["items"] as? [[String: Any]] {
            lines += items.prefix(8).compactMap { entry in
                guard let kind = entry["kind"] as? String, let label = kinds[kind],
                      let text = entry["text"] as? String else { return nil }
                let refs = (entry["evidence"] as? [Int] ?? []).map { "#\($0)" }.joined(separator: " ")
                return "\(label) · \(text)  \(refs)"
            }
        }
        let text = lines.isEmpty ? "等待可辨认的语音或截图文字…" : lines.joined(separator: "\n")
        if liveText.string != text {
            liveText.string = text
            liveText.scrollRangeToVisible(NSRange(location: 0, length: 0))
        }
    }

    private func command(_ args: [String], input: String? = nil, complete: @escaping ([String: Any]) -> Void) {
        let script = Bundle.main.object(forInfoDictionaryKey: "KibitzMeetingScript") as? String ?? ""
        let python = Bundle.main.object(forInfoDictionaryKey: "KibitzMeetingPython") as? String ?? "/usr/bin/python3"
        let path = Bundle.main.object(forInfoDictionaryKey: "KibitzMeetingPATH") as? String ?? "/usr/bin:/bin"
        zone.async {
            let result: [String: Any]
            do {
                let process = Process()
                let output = Pipe()
                process.executableURL = URL(fileURLWithPath: python)
                process.arguments = [script] + args
                var env = ProcessInfo.processInfo.environment
                env["PATH"] = path
                process.environment = env
                process.standardOutput = output
                process.standardError = output
                let stdin = input.map { _ in Pipe() }
                process.standardInput = stdin
                try process.run()
                if let stdin, let input {
                    defer { try? stdin.fileHandleForWriting.close() }
                    try stdin.fileHandleForWriting.write(contentsOf: Data(input.utf8))
                }
                let data = output.fileHandleForReading.readDataToEndOfFile()
                process.waitUntilExit()
                result = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
                    ?? ["error": String(data: data, encoding: .utf8) ?? "无法读取会议服务状态"]
            } catch {
                result = ["error": error.localizedDescription]
            }
            DispatchQueue.main.async { complete(result) }
        }
    }

    private func notify(_ title: String, archive: String? = nil) {
        let content = UNMutableNotificationContent()
        content.title = title
        if let archive { content.userInfo["archive"] = archive }
        center.add(UNNotificationRequest(identifier: UUID().uuidString, content: content, trigger: nil))
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                willPresent notification: UNNotification,
                                withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void) {
        completionHandler(.banner)
    }

    func userNotificationCenter(_ center: UNUserNotificationCenter,
                                didReceive response: UNNotificationResponse,
                                withCompletionHandler completionHandler: @escaping () -> Void) {
        DispatchQueue.main.async {
            if let path = response.notification.request.content.userInfo["archive"] as? String {
                self.openArchiveFile(path)
            } else {
                self.showPanel()
            }
            completionHandler()
        }
    }

    private func installShortcuts() {
        var type = EventTypeSpec(eventClass: OSType(kEventClassKeyboard), eventKind: UInt32(kEventHotKeyPressed))
        let owner = Unmanaged.passUnretained(self).toOpaque()
        let installed = InstallEventHandler(GetApplicationEventTarget(), { _, event, context in
            guard let event, let context else { return OSStatus(eventNotHandledErr) }
            var ident = EventHotKeyID()
            let result = GetEventParameter(event, EventParamName(kEventParamDirectObject),
                                           EventParamType(typeEventHotKeyID), nil,
                                           MemoryLayout<EventHotKeyID>.size, nil, &ident)
            guard result == noErr else { return result }
            let app = Unmanaged<MeetingApp>.fromOpaque(context).takeUnretainedValue()
            switch ident.id {
            case 1: app.togglePanel()
            case 2: app.startMeeting()
            case 3: app.stopMeeting()
            default: return OSStatus(eventNotHandledErr)
            }
            return noErr
        }, 1, &type, owner, &eventHandler)
        guard installed == noErr else {
            shortcutFailure = "无法注册全局快捷键，请使用菜单栏。"
            return
        }
        for (offset, key) in [kVK_ANSI_M, kVK_ANSI_R, kVK_ANSI_E].enumerated() {
            var reference: EventHotKeyRef?
            let ident = EventHotKeyID(signature: 0x4B425A4D, id: UInt32(offset + 1))
            let result = RegisterEventHotKey(UInt32(key), UInt32(controlKey | optionKey | cmdKey),
                                             ident, GetApplicationEventTarget(), 0, &reference)
            if result == noErr, let reference { hotkeys.append(reference) }
            else { shortcutFailure = "部分全局快捷键不可用，请使用菜单栏。"}
        }
    }
}

let application = NSApplication.shared
let meeting = MeetingApp()
application.delegate = meeting
application.run()
