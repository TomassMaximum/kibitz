import Foundation
import AppKit
import CoreGraphics
import IOKit
import IOKit.pwr_mgt

// No screen/audio capture or key contents. Lock notifications are corroborated
// by session properties; absence of the lock key denotes an unlocked session.
@MainActor final class SystemGuard {
    private var sleeping = false
    private var lockHint: Bool?
    private var lockHintUntil = Date.distantPast
    private var tokens: [NSObjectProtocol] = []
    private var timer: Timer?
    var changed: (([String: Any]) -> Void)?

    init() {
        let distributed = DistributedNotificationCenter.default()
        for (name, locked) in [("com.apple.screenIsLocked", true), ("com.apple.screenIsUnlocked", false)] {
            tokens.append(distributed.addObserver(forName: NSNotification.Name(name), object: nil,
                queue: .main) { [weak self] _ in
                MainActor.assumeIsolated {
                    self?.lockHint = locked
                    self?.lockHintUntil = Date().addingTimeInterval(2)
                    self?.publish()
                }
            })
        }
        for (name, asleep) in [(NSWorkspace.willSleepNotification, true), (NSWorkspace.didWakeNotification, false)] {
            tokens.append(NSWorkspace.shared.notificationCenter.addObserver(forName: name,
                object: nil, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.sleeping = asleep; self?.publish() }
            })
        }
        for name in [NSWorkspace.sessionDidBecomeActiveNotification, NSWorkspace.sessionDidResignActiveNotification] {
            tokens.append(NSWorkspace.shared.notificationCenter.addObserver(forName: name,
                object: nil, queue: .main) { [weak self] _ in
                MainActor.assumeIsolated { self?.publish() }
            })
        }
        timer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.publish() }
        }
    }

    func snapshot() -> [String: Any] {
        let session = CGSessionCopyCurrentDictionary() as? [String: Any]
        let root = IOServiceGetMatchingService(kIOMainPortDefault, IOServiceMatching("IOPMrootDomain"))
        let lid = root == 0 ? nil : IORegistryEntryCreateCFProperty(root,
            kAppleClamshellStateKey as CFString, kCFAllocatorDefault, 0)?.takeRetainedValue() as? Bool
        if root != 0 { IOObjectRelease(root) }
        let console = session?[kCGSessionOnConsoleKey as String] as? Bool ?? false
        let locked = (session?["CGSSessionScreenIsLocked"] as? Bool ?? false)
            || lockHint == true
        var reasons = [String]()
        if session == nil || root == 0 { reasons.append("system_state_unknown") }
        if !console { reasons.append("session_inactive") }
        if locked { reasons.append("locked") }
        if lid == true { reasons.append("lid_closed") }
        if sleeping { reasons.append("sleeping") }
        var idleValue: Any = NSNull()
        if reasons.isEmpty {
            let types: [CGEventType] = [.keyDown, .mouseMoved, .leftMouseDown, .rightMouseDown, .scrollWheel]
            let idle = types.map { CGEventSource.secondsSinceLastEventType(.combinedSessionState, eventType: $0) }.min() ?? 0
            idleValue = idle.isFinite ? idle : 0
        }
        return ["event": "system_state", "known": session != nil && root != 0,
            "locked": locked, "lid_closed": lid ?? false, "sleeping": sleeping,
            "on_console": console, "pause_reasons": reasons,
            "idle_seconds": idleValue, "at": Date().timeIntervalSince1970]
    }
    func publish() { changed?(snapshot()) }
    var allowed: Bool { (snapshot()["pause_reasons"] as? [String])?.isEmpty == true }
}
