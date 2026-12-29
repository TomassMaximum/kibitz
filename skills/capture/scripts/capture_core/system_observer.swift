import Foundation
import AppKit
import ImageIO
import CoreGraphics
import Darwin
import ScreenCaptureKit
import UniformTypeIdentifiers

@main struct SystemObserver {
    static let outputLock = NSLock()
    static func send(_ value: [String: Any]) {
        outputLock.lock(); defer { outputLock.unlock() }
        if let data = try? JSONSerialization.data(withJSONObject: value) {
            FileHandle.standardOutput.write(data + Data([10]))
        }
    }
    @MainActor static func main() async {
        let guardState = SystemGuard()
        guardState.changed = { send($0) }
        guardState.publish()
        Task.detached {
            while let line = readLine() {
                guard let data = line.data(using: .utf8),
                    let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { continue }
                if object["command"] as? String == "stop" { exit(0) }
                if object["command"] as? String == "capture_screen", let id = object["id"] as? String,
                   let path = object["path"] as? String, let display = object["display"] as? Int,
                   let bundle = object["excluding"] as? String {
                    if #available(macOS 14.0, *) {
                        do {
                            guard await guardState.allowed else {
                                send(["event": "screen", "id": id, "skipped": true]); continue
                            }
                            try await captureScreen(path, display: display, excluding: bundle)
                            send(["event": "screen", "id": id])
                        } catch {
                            send(["event": "screen", "id": id, "error": error.localizedDescription])
                        }
                    } else {
                        send(["event": "screen", "id": id, "error": "Filtered screenshots require macOS 14+"])
                    }
                }
                if object["command"] as? String == "fingerprint", let id = object["id"] as? String,
                   let path = object["path"] as? String {
                    guard await guardState.allowed else { send(["event": "fingerprint", "id": id, "pixels": []]); continue }
                    let source = CGImageSourceCreateWithURL(URL(fileURLWithPath: path) as CFURL, nil)
                    let image = source.flatMap { CGImageSourceCreateThumbnailAtIndex($0, 0,
                        [kCGImageSourceCreateThumbnailFromImageAlways: true,
                         kCGImageSourceThumbnailMaxPixelSize: 32] as CFDictionary) }
                    var pixels = [UInt8](repeating: 0, count: 32 * 18)
                    let ok = pixels.withUnsafeMutableBytes { raw -> Bool in
                        guard let image, let context = CGContext(data: raw.baseAddress, width: 32,
                            height: 18, bitsPerComponent: 8, bytesPerRow: 32,
                            space: CGColorSpaceCreateDeviceGray(), bitmapInfo: 0) else { return false }
                        context.draw(image, in: CGRect(x: 0, y: 0, width: 32, height: 18)); return true
                    }
                    send(["event": "fingerprint", "id": id, "pixels": ok ? pixels : []])
                }
            }
            exit(0) // Parent EOF: no orphan state watcher.
        }
        while true { try? await Task.sleep(for: .seconds(1)) }
    }

    @available(macOS 14.0, *)
    static func captureScreen(_ path: String, display ordinal: Int, excluding bundle: String) async throws {
        var count: UInt32 = 0
        guard CGGetActiveDisplayList(0, nil, &count) == .success, count > 0 else {
            throw CocoaError(.fileReadUnknown)
        }
        var displays = [CGDirectDisplayID](repeating: 0, count: Int(count))
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        guard CGGetActiveDisplayList(count, &displays, &count) == .success,
              (1...Int(count)).contains(ordinal),
              let display = content.displays.first(where: { $0.displayID == displays[ordinal - 1] }) else {
            throw CocoaError(.fileReadUnknown)
        }
        let filter = SCContentFilter(display: display,
            excludingApplications: content.applications.filter { $0.bundleIdentifier == bundle }, exceptingWindows: [])
        let config = SCStreamConfiguration()
        config.width = CGDisplayPixelsWide(display.displayID)
        config.height = CGDisplayPixelsHigh(display.displayID)
        config.showsCursor = false
        let image = try await SCScreenshotManager.captureImage(contentFilter: filter, configuration: config)
        guard let output = CGImageDestinationCreateWithURL(URL(fileURLWithPath: path) as CFURL,
            UTType.jpeg.identifier as CFString, 1, nil) else { throw CocoaError(.fileWriteUnknown) }
        CGImageDestinationAddImage(output, image, [kCGImageDestinationLossyCompressionQuality: 0.85] as CFDictionary)
        guard CGImageDestinationFinalize(output) else { throw CocoaError(.fileWriteUnknown) }
    }
}
