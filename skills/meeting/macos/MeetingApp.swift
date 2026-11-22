import AppKit
import Carbon.HIToolbox
import UserNotifications

private let labels = [
    "starting": "正在加载项目上下文或启动采集",
    "recording": "正在采集",
    "paused": "采集已暂停",
    "stopping": "正在停止采集",
    "archiving": "采集已停止，正在整理纪要",
    "archived": "会议已归档",
    "failed": "会议处理失败",
    "stopped": "会议已停止",
    "idle": "尚未开始会议"
]

private let categories = [
    "decision": "已确认决定", "action": "行动项", "proposal": "提议", "open": "待确认"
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
    private let project = NSTextField(string: "")
    private let titleField = NSTextField(string: "")
    private let modelField = NSTextField(string: "")
    private let display = NSPopUpButton()
    private let screen = NSButton(checkboxWithTitle: "截屏", target: nil, action: nil)
    private let systemAudio = NSButton(checkboxWithTitle: "系统音轨", target: nil, action: nil)
    private let microphone = NSButton(checkboxWithTitle: "麦克风", target: nil, action: nil)
    private let status = NSTextField(wrappingLabelWithString: "")
    private let notes = NSTextView()
    private let historyButton = NSButton(checkboxWithTitle: "完整时间线", target: nil, action: nil)
    private let startButton = NSButton(title: "开始会议  ⌃⌥⌘R", target: nil, action: nil)
    private let stopButton = NSButton(title: "结束会议  ⌃⌥⌘E", target: nil, action: nil)
    private let archiveButton = NSButton(title: "打开知识库纪要", target: nil, action: nil)
    private let retryButton = NSButton(title: "重试整理", target: nil, action: nil)
    private let zone = DispatchQueue(label: "kibitz.meeting.cli", qos: .userInitiated)
    private var current: [String: Any] = [:]
    private var workspace: String?
    private var brain: String?
    private var polling = false
    private var actionPending = false
    private var fullHistory: [[String: Any]]?
    private var failure: String?
    private var shortcutFailure: String?
    private var hotkeys: [EventHotKeyRef] = []
    private var eventHandler: EventHandlerRef?
    private var timer: Timer?

    private let dateParser: ISO8601DateFormatter = {
        let format = ISO8601DateFormatter()
        format.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return format
    }()
    private let displayTime: DateFormatter = {
        let format = DateFormatter()
        format.dateFormat = "HH:mm:ss"
        return format
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        center.delegate = self
        buildPanel()
        buildMenu()
        installShortcuts()
        refresh()
        timer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
            self?.refresh()
        }
    }

    func application(_ application: NSApplication, open urls: [URL]) {
        guard let url = urls.first,
              let parts = URLComponents(url: url, resolvingAgainstBaseURL: false),
              parts.scheme == "kibitz-meeting", parts.host == "prepare",
              let path = parts.queryItems?.first(where: { $0.name == "project" })?.value,
              !path.isEmpty else { return }
        guard !isBusy else {
            failure = "请先结束当前会议。"
            showPanel()
            return
        }
        project.stringValue = path
        titleField.stringValue = parts.queryItems?.first(where: { $0.name == "title" })?.value ?? ""
        workspace = parts.queryItems?.first(where: { $0.name == "workspace" })?.value
        brain = parts.queryItems?.first(where: { $0.name == "brain" })?.value
        failure = nil
        showPanel()
    }

    private var phase: String { current["status"] as? String ?? "idle" }
    private var isBusy: Bool {
        actionPending || ["starting", "recording", "paused", "stopping", "archiving"].contains(phase)
    }

    private func buildMenu() {
        let menu = NSMenu()
        menu.autoenablesItems = false
        for (title, action) in [
            ("打开实时结论  ⌃⌥⌘M", #selector(showPanel)),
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
        project.placeholderString = "例如 entities/projects/项目.md"
        titleField.placeholderString = "默认使用项目页标题"
        modelField.placeholderString = "留空沿用 OpenClaw 模型"
        for checkbox in [screen, systemAudio, microphone] { checkbox.state = .on }
        settings.orientation = .vertical
        settings.alignment = .leading
        settings.spacing = 8
        for view in [row([NSTextField(labelWithString: "项目"), project]),
                     row([NSTextField(labelWithString: "标题"), titleField]),
                     row([NSTextField(labelWithString: "模型"), modelField]),
                     row([screen, systemAudio, microphone, display])] {
            settings.addArrangedSubview(view)
        }
        project.widthAnchor.constraint(greaterThanOrEqualToConstant: 300).isActive = true
        titleField.widthAnchor.constraint(greaterThanOrEqualToConstant: 300).isActive = true
        modelField.widthAnchor.constraint(greaterThanOrEqualToConstant: 300).isActive = true
        for (button, action) in [(startButton, #selector(startMeeting)), (stopButton, #selector(stopMeeting)),
                                 (archiveButton, #selector(openArchive)), (retryButton, #selector(retryArchive))] {
            button.target = self
            button.action = action
        }
        notes.isEditable = false
        notes.isSelectable = true
        notes.isRichText = false
        notes.font = NSFont.systemFont(ofSize: 14)
        notes.textContainerInset = NSSize(width: 9, height: 8)
        notes.isVerticallyResizable = true
        notes.autoresizingMask = [.width]
        notes.textContainer?.widthTracksTextView = true
        let scroller = NSScrollView()
        scroller.hasVerticalScroller = true
        scroller.documentView = notes
        scroller.borderType = .bezelBorder
        let content = NSView()
        panel.contentView = content
        let buttons = row([startButton, stopButton, retryButton, archiveButton])
        historyButton.target = self
        historyButton.action = #selector(changeHistory)
        let stack = NSStackView(views: [settings, status, historyButton, scroller, buttons])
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
            scroller.widthAnchor.constraint(equalTo: stack.widthAnchor),
            scroller.heightAnchor.constraint(greaterThanOrEqualToConstant: 92),
            status.widthAnchor.constraint(equalTo: stack.widthAnchor)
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

    private func togglePanel() {
        if panel.isVisible { panel.orderOut(nil) }
        else { showPanel() }
    }

    @objc private func startMeeting() {
        guard !isBusy else { return }
        let path = project.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !path.isEmpty else {
            failure = "请输入项目页路径，或从知识库项目页打开会议。"
            showPanel()
            return
        }
        guard [screen, systemAudio, microphone].contains(where: { $0.state == .on }) else {
            failure = "请至少启用一路采集。"
            showPanel()
            return
        }
        var args = ["start", "--project", path, "--title", titleField.stringValue,
                    "--display", String(max(1, display.indexOfSelectedItem + 1))]
        let model = modelField.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        if !model.isEmpty { args += ["--model", model] }
        if let workspace { args += ["--workspace", workspace] }
        if let brain { args += ["--brain", brain] }
        if screen.state == .off { args.append("--no-screen") }
        if systemAudio.state == .off { args.append("--no-system-audio") }
        if microphone.state == .off { args.append("--no-microphone") }
        center.requestAuthorization(options: [.alert, .sound]) { _, _ in }
        panel.orderOut(nil)
        act(args, reopenOnError: true)
    }

    @objc private func stopMeeting() {
        guard ["starting", "recording", "paused"].contains(phase), !actionPending,
              let ident = current["meeting_id"] as? String else { return }
        act(["stop", ident])
    }

    @objc private func retryArchive() {
        guard phase == "failed", !actionPending, let ident = current["meeting_id"] as? String else { return }
        act(["retry", ident])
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
        let history = panel.isVisible && historyButton.state == .on
        command([history ? "history" : "status"]) { [weak self] result in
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
            if let history = result["history"] as? [[String: Any]] {
                fullHistory = history
            } else if current["meeting_id"] as? String != result["meeting_id"] as? String {
                fullHistory = nil
            }
            current = result
            if !poll { failure = nil }
            if hadStatus && phase != old {
                if phase == "recording" && old == "starting" { notify("会议采集已开始") }
                if phase == "archiving" { notify("采集已停止，正在整理纪要") }
                if phase == "stopped" { notify("会议已停止") }
                if phase == "archived" { notify("会议已归档", archive: result["archive"] as? String) }
                if phase == "failed" { notify("会议处理失败，请查看会议面板") }
            }
        }
        displayState()
    }

    @objc private func changeHistory() {
        if historyButton.state == .on { refresh() }
        displayState()
    }

    private func formatTime(_ value: String) -> String {
        dateParser.date(from: value).map(displayTime.string(from:)) ?? value
    }

    private func displayState() {
        let headline = labels[phase] ?? phase
        var lines = [headline]
        if let title = current["title"] as? String, isBusy { lines[0] += " · " + title }
        if let time = current["through"] as? String { lines.append("已总结至 " + formatTime(time)) }
        if let error = failure ?? current["error"] as? String ?? current["live_error"] as? String {
            lines.append(error)
        }
        if let shortcutFailure { lines.append(shortcutFailure) }
        status.stringValue = lines.joined(separator: "\n")
        settings.isHidden = isBusy
        startButton.isHidden = isBusy
        stopButton.isHidden = !["starting", "recording", "paused", "stopping"].contains(phase)
        stopButton.isEnabled = !actionPending && phase != "stopping"
        archiveButton.isHidden = current["archive"] == nil
        retryButton.isHidden = phase != "failed"
        item.button?.title = phase == "recording" ? "● 会议" : (isBusy ? "◐ 会议" : "会议")
        item.button?.toolTip = headline
        historyButton.isHidden = current["meeting_id"] == nil
        let recent = current["summaries"] as? [[String: Any]] ?? []
        let summaries = historyButton.state == .on ? (fullHistory ?? recent) : recent
        let text = summaries.reversed().flatMap { summary -> [String] in
            let time = formatTime(summary["through"] as? String ?? "")
            return (summary["items"] as? [[String: Any]] ?? []).map { entry in
                let kind = categories[entry["kind"] as? String ?? ""] ?? "记录"
                let observed = (entry["at"] as? String).map(formatTime) ?? time
                return "\(observed) · \(kind)  \(entry["text"] as? String ?? "")"
            }
        }.joined(separator: "\n\n")
        if notes.string != text { notes.string = text }
    }

    private func command(_ args: [String], complete: @escaping ([String: Any]) -> Void) {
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
                try process.run()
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
