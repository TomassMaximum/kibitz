import Foundation
import Vision

var paths = Array(CommandLine.arguments.dropFirst())
let machineReadable = paths.first == "--json"
if machineReadable { paths.removeFirst() }
guard !paths.isEmpty else {
    FileHandle.standardError.write(Data("Usage: swift read_screen_text.swift IMAGE ...\n".utf8))
    exit(2)
}

var failed = false
var frames: [String: String] = [:]
for path in paths {
    let request = VNRecognizeTextRequest()
    request.recognitionLevel = .accurate
    request.recognitionLanguages = ["en-US", "zh-Hans"]
    let image = VNImageRequestHandler(url: URL(fileURLWithPath: path))
    do {
        try image.perform([request])
        let lines = (request.results ?? []).compactMap { $0.topCandidates(1).first?.string }
        if machineReadable { frames[path] = lines.joined(separator: "\n") }
        else { print(([URL(fileURLWithPath: path).lastPathComponent] + lines).joined(separator: "\n")) }
    } catch {
        failed = true
        FileHandle.standardError.write(Data("\(error.localizedDescription)\n".utf8))
    }
}
if machineReadable, let data = try? JSONEncoder().encode(frames) {
    FileHandle.standardOutput.write(data)
}
if failed { exit(1) }
