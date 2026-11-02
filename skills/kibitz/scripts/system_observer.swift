import Foundation
import AppKit
import ImageIO
import CoreGraphics
import Darwin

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
}
