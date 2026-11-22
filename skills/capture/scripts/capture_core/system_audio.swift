// macOS 26+: system audio -> on-device speech -> timestamped JSON lines.
// Optional local recording archives the eligible captured signal before ASR suppression.
import Foundation
import AVFoundation
import CoreGraphics
import CoreMedia
import ScreenCaptureKit
import Speech
import SoundAnalysis
import Darwin

final class Events: @unchecked Sendable {
    private let lock = NSLock()
    func send(_ value: [String: Any]) {
        lock.lock(); defer { lock.unlock() }
        guard let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys]) else { return }
        FileHandle.standardOutput.write(data + Data([10]))
    }
    static func date(_ seconds: Double) -> String {
        let format = ISO8601DateFormatter()
        format.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return format.string(from: Date(timeIntervalSince1970: seconds))
    }
}

struct AudioFailure: LocalizedError {
    let message: String
    var errorDescription: String? { message }
}

final class AudioArchive: @unchecked Sendable {
    private let queue = DispatchQueue(label: "kibitz.audio.archive")
    private let lock = NSLock()
    private var pending = 0
    private var closed = false
    private var failed = false
    private var file: AVAudioFile?
    private var path: String?
    private var sequence = 0
    private var frames: Int64 = 0
    private var startAt = 0.0
    private var endAt = 0.0
    private let directory: String
    private let events: Events
    init(directory: String, events: Events) { self.directory = directory; self.events = events }
    func append(_ pcm: AVAudioPCMBuffer, at: Double) {
        lock.lock()
        guard !closed && !failed else { lock.unlock(); return }
        if pending >= 128 {
            failed = true; lock.unlock()
            events.send(["event": "recording_error", "message": "Raw audio archive queue overflow"])
            return
        }
        pending += 1; lock.unlock()
        guard let copy = AVAudioPCMBuffer(pcmFormat: pcm.format, frameCapacity: pcm.frameLength) else {
            lock.lock(); pending -= 1; failed = true; lock.unlock()
            events.send(["event": "recording_error", "message": "Raw audio buffer copy failed"]); return
        }
        copy.frameLength = pcm.frameLength
        let src = UnsafeMutableAudioBufferListPointer(pcm.mutableAudioBufferList)
        let dst = UnsafeMutableAudioBufferListPointer(copy.mutableAudioBufferList)
        for i in 0..<src.count {
            if let a = src[i].mData, let b = dst[i].mData { memcpy(b, a, Int(src[i].mDataByteSize)) }
        }
        queue.async { [self] in
            defer { lock.lock(); pending -= 1; lock.unlock() }
            do {
                if file != nil && abs(at-endAt) > 0.05 {
                    events.send(["event": "recording_gap", "reason": "capture_timestamp_discontinuity",
                        "start_at": Events.date(endAt), "end_at": Events.date(at)])
                }
                if file == nil || file!.processingFormat != copy.format || at-startAt >= 60 {
                    finishChunk()
                    sequence += 1; frames = 0; startAt = at
                    let url = URL(fileURLWithPath: directory).appendingPathComponent(String(format: "%06d.caf", sequence))
                    file = try AVAudioFile(forWriting: url, settings: copy.format.settings,
                        commonFormat: copy.format.commonFormat, interleaved: copy.format.isInterleaved)
                    chmod(url.path, 0o600)
                    path = url.path
                    events.send(["event": "recording_chunk", "phase": "opened", "path": url.path,
                        "start_at": Events.date(at), "sample_rate": copy.format.sampleRate,
                        "channels": copy.format.channelCount, "stage": "capture_before_asr_suppression"])
                }
                try file!.write(from: copy)
                frames += Int64(copy.frameLength)
                endAt = at + Double(copy.frameLength)/copy.format.sampleRate
            } catch {
                lock.lock(); let report = !failed; failed = true; lock.unlock()
                if report { events.send(["event": "recording_error", "message": "Raw audio archive write failed"]) }
            }
        }
    }
    private func finishChunk() {
        file = nil
        if let path {
            events.send(["event": "recording_chunk", "phase": "closed", "path": path,
                "start_at": Events.date(startAt), "end_at": Events.date(endAt), "frames": frames])
        }
        path = nil
    }
    func stopAccepting() {
        lock.lock(); closed = true; lock.unlock()
    }
    func close() {
        stopAccepting()
        queue.sync { finishChunk() }
    }
}

// Standalone human-speech detection; SpeechDetector itself requires a transcriber.
final class VoiceDetector: NSObject, SNResultsObserving, @unchecked Sendable {
    let analyzer: SNAudioStreamAnalyzer
    private let lock = NSLock()
    private var stopped = false
    let changed: @Sendable (Bool?) -> Void
    init(format: AVAudioFormat, changed: @escaping @Sendable (Bool?) -> Void) throws {
        analyzer = SNAudioStreamAnalyzer(format: format)
        self.changed = changed
        super.init()
        let request = try SNClassifySoundRequest(classifierIdentifier: .version1)
        guard request.knownClassifications.contains("speech") else {
            throw AudioFailure(message: "Local speech classification unavailable")
        }
        request.windowDuration = CMTime(seconds: 0.5, preferredTimescale: 16000)
        request.overlapFactor = 0.5
        try analyzer.add(request, withObserver: self)
    }
    func consume(_ pcm: AVAudioPCMBuffer, position: Int64) {
        lock.lock(); defer { lock.unlock() }
        if !stopped { analyzer.analyze(pcm, atAudioFramePosition: position) }
    }
    func stop() {
        lock.lock(); defer { lock.unlock() }
        stopped = true; analyzer.removeAllRequests()
    }
    func request(_ request: SNRequest, didProduce result: SNResult) {
        guard let result = result as? SNClassificationResult else { return }
        changed((result.classifications.first { $0.identifier == "speech" }?.confidence ?? 0) >= 0.35)
    }
    func request(_ request: SNRequest, didFailWithError error: Error) { changed(nil) }
    func requestDidComplete(_ request: SNRequest) {}
}

// This object is accessed on one audio queue; only the timeline anchor is shared.
final class AudioSink: NSObject, SCStreamOutput, @unchecked Sendable {
    let detector: VoiceDetector
    let format: AVAudioFormat
    let events: Events
    let source: String
    private var converter: AVAudioConverter?
    private let lock = NSLock()
    private var firstPTS: CMTime?
    private var epoch: Double?
    private var latestEnd: CMTime?
    private var signalBins = [Int: Float]()
    private var suppressed = false
    private var suppressionStart = 0.0
    private var suppressionWallStart = 0.0
    private var suppressedRanges = [(Double, Double)]()
    private var lastMeter = 0.0
    private var peak: Float = 0
    private var buffers = 0
    private var nextOutputFrame: Int64?
    private var asrInput: AsyncStream<AnalyzerInput>.Continuation?
    private var ring: [(AnalyzerInput, Double, Bool)] = []
    private var signalFramesCaptured: Int64 = 0
    private var signalFramesForwarded: Int64 = 0
    var coverage: [String: Any] {
        lock.lock(); defer { lock.unlock() }
        return ["signal_frames_captured": signalFramesCaptured,
                "signal_frames_forwarded": signalFramesForwarded]
    }
    private var lastFedEnd = -1.0
    private var preparingASR = false
    private var prerollOverflowReported = false
    private var safetyStopped = false
    var archive: AudioArchive?

    func stopInput() {
        lock.lock(); safetyStopped = true; lock.unlock()
        detector.stop(); archive?.stopAccepting()
    }
    func prepareASR() { lock.lock(); preparingASR = true; prerollOverflowReported = false; lock.unlock() }
    func attachASR(_ continuation: AsyncStream<AnalyzerInput>.Continuation) {
        lock.lock(); defer { lock.unlock() }
        guard !safetyStopped else { continuation.finish(); return }
        for (item, end, signal) in ring where item.bufferStartTime!.seconds >= lastFedEnd - 0.00001 {
            if case .dropped = continuation.yield(item) {
                events.send(["event": "gap", "reason": "asr_preroll_overflow"])
            } else if signal {
                signalFramesForwarded += Int64(item.buffer.frameLength)
            }
            lastFedEnd = end
        }
        asrInput = continuation; preparingASR = false
    }
    func detachASR() {
        lock.lock(); let old = asrInput; asrInput = nil; lock.unlock()
        old?.finish()
    }
    var fedEnd: Double { lock.lock(); defer { lock.unlock() }; return lastFedEnd }


    init(detector: VoiceDetector, format: AVAudioFormat, events: Events, source: String) {
        self.detector = detector; self.format = format; self.events = events; self.source = source
    }
    var origin: Double? {
        lock.lock(); defer { lock.unlock() }
        return epoch
    }
    var endTime: CMTime? {
        lock.lock(); defer { lock.unlock() }
        return latestEnd
    }
    func hasSignal(start: Double, end: Double) -> Bool {
        lock.lock(); defer { lock.unlock() }
        if suppressed && end >= suppressionStart { return false }
        if suppressedRanges.contains(where: { start <= $0.1 && end >= $0.0 }) { return false }
        let oldest = (latestEnd?.seconds ?? 0) - 120
        if start < oldest {
            events.send(["event": "gap", "reason": "transcription_signal_history_expired"])
            return false
        }
        let first = Int(floor((start - 0.25) * 4)), last = Int(ceil((end + 0.25) * 4))
        return (first...max(first, last)).contains { (signalBins[$0] ?? 0) >= 0.0001 }
    }
    func setSuppressed(_ value: Bool) {
        lock.lock()
        let relative = firstPTS.map { CMTimeSubtract(CMClockGetTime(CMClockGetHostTimeClock()), $0).seconds } ?? 0
        if value && !suppressed {
            suppressionStart = relative
            suppressionWallStart = Date().timeIntervalSince1970
        } else if !value && suppressed {
            suppressedRanges.append((suppressionStart, relative))
            events.send(["event": "gap", "reason": "kibitz_speech_suppression", "source": source,
                         "start_at": Events.date(suppressionWallStart), "end_at": Events.date(Date().timeIntervalSince1970)])
        }
        suppressed = value
        lock.unlock()
    }
    private func signalPeak(_ pcm: AVAudioPCMBuffer) -> Float {
        var maximum: Float = 0
        for buffer in UnsafeMutableAudioBufferListPointer(pcm.mutableAudioBufferList) {
            guard let data = buffer.mData else { continue }
            switch pcm.format.commonFormat {
            case .pcmFormatFloat32:
                let values = data.assumingMemoryBound(to: Float.self)
                for index in 0..<Int(buffer.mDataByteSize) / 4 { maximum = max(maximum, abs(values[index])) }
            case .pcmFormatInt16:
                let values = data.assumingMemoryBound(to: Int16.self)
                for index in 0..<Int(buffer.mDataByteSize) / 2 { maximum = max(maximum, abs(Float(values[index])) / 32768) }
            case .pcmFormatInt32:
                let values = data.assumingMemoryBound(to: Int32.self)
                for index in 0..<Int(buffer.mDataByteSize) / 4 { maximum = max(maximum, abs(Float(values[index])) / 2147483648) }
            case .pcmFormatFloat64:
                let values = data.assumingMemoryBound(to: Double.self)
                for index in 0..<Int(buffer.mDataByteSize) / 8 { maximum = max(maximum, Float(abs(values[index]))) }
            default: break
            }
        }
        return maximum
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sample: CMSampleBuffer, of type: SCStreamOutputType) {
        lock.lock(); let blocked = safetyStopped; lock.unlock()
        guard !blocked, type == (source == "microphone" ? .microphone : .audio), sample.isValid,
              let description = sample.formatDescription,
              let asbd = CMAudioFormatDescriptionGetStreamBasicDescription(description),
              let sourceFormat = AVAudioFormat(streamDescription: asbd) else { return }
        let count = sample.numSamples
        guard count > 0, let pcm = AVAudioPCMBuffer(pcmFormat: sourceFormat, frameCapacity: AVAudioFrameCount(count)) else { return }
        pcm.frameLength = AVAudioFrameCount(count)
        guard CMSampleBufferCopyPCMDataIntoAudioBufferList(sample, at: 0, frameCount: Int32(count), into: pcm.mutableAudioBufferList) == noErr else {
            events.send(["event": "error", "message": "Unable to copy system audio PCM"]); return
        }
        consume(pcm, pts: sample.presentationTimeStamp)
    }

    func consume(_ pcm: AVAudioPCMBuffer, pts: CMTime) {
        let sourceFormat = pcm.format
        lock.lock(); let blocked = safetyStopped; lock.unlock()
        guard !blocked else { return }
        let count = Int(pcm.frameLength)
        guard pts.isNumeric else { return }
        lock.lock()
        if firstPTS == nil {
            firstPTS = pts
            let host = CMClockGetTime(CMClockGetHostTimeClock()).seconds
            epoch = Date().timeIntervalSince1970 - (host - pts.seconds)
        }
        let start = CMTimeSubtract(pts, firstPTS!)
        let mute = suppressed
        if !safetyStopped { archive?.append(pcm, at: epoch! + start.seconds) }
        lock.unlock()
        if mute {
            for buffer in UnsafeMutableAudioBufferListPointer(pcm.mutableAudioBufferList) {
                if let data = buffer.mData { memset(data, 0, Int(buffer.mDataByteSize)) }
            }
        }
        let currentPeak = signalPeak(pcm)
        lock.lock()
        let bin = Int(floor(start.seconds * 4))
        signalBins[bin] = max(signalBins[bin] ?? 0, currentPeak)
        lock.unlock()

        if converter == nil || converter!.inputFormat != sourceFormat {
            converter = AVAudioConverter(from: sourceFormat, to: format)
        }
        guard let converter else { return }
        let capacity = AVAudioFrameCount(ceil(Double(count) * format.sampleRate / sourceFormat.sampleRate) + 32)
        guard let output = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: capacity) else { return }
        var supplied = false
        var error: NSError?
        let status = converter.convert(to: output, error: &error) { _, state in
            if supplied { state.pointee = .noDataNow; return nil }
            supplied = true; state.pointee = .haveData; return pcm
        }
        if status == .error {
            events.send(["event": "error", "message": "System audio format conversion failed"]); return
        }
        guard output.frameLength > 0 else { return }
        // Resampling 512 frames at 48k to 16k produces 170/171-frame buffers.
        // Quantize to output samples and clamp to the previous end; sub-sample
        // source PTS rounding must never create overlapping analyzer inputs.
        let rate = Int32(format.sampleRate)
        let clockFrame = Int64((start.seconds * format.sampleRate).rounded())
        let outputFrame = max(nextOutputFrame ?? clockFrame, clockFrame)
        let outputStart = CMTime(value: outputFrame, timescale: rate)
        nextOutputFrame = outputFrame + Int64(output.frameLength)
        peak = max(peak, currentPeak)
        buffers += 1
        let current = Date().timeIntervalSince1970
        if current - lastMeter >= 5 {
            events.send(["event": "level", "captured_at": Events.date(current), "peak": peak, "buffers": buffers])
            lastMeter = current; peak = 0
            lock.lock()
            signalBins = signalBins.filter { $0.key >= bin - 480 }
            suppressedRanges.removeAll { $0.1 < start.seconds - 120 }
            lock.unlock()
        }
        let item = AnalyzerInput(buffer: output, bufferStartTime: outputStart)
        let endSeconds = Double(nextOutputFrame!) / format.sampleRate
        lock.lock()
        if safetyStopped { lock.unlock(); return }
        let signal = currentPeak >= 0.0001
        if signal { signalFramesCaptured += Int64(output.frameLength) }
        ring.append((item, endSeconds, signal))
        let retention = preparingASR ? 12.0 : 3.0
        if preparingASR, (ring.first?.1 ?? endSeconds) < endSeconds-retention, !prerollOverflowReported {
            events.send(["event": "gap", "reason": "asr_preroll_overflow", "at": Events.date(current)])
            prerollOverflowReported = true
        }
        ring.removeAll { $0.1 < endSeconds - retention }
        if let asrInput {
            if case .dropped = asrInput.yield(item) {
                events.send(["event": "gap", "reason": "audio_input_overflow", "at": Events.date(current)])
            } else if signal {
                signalFramesForwarded += Int64(output.frameLength)
            }
            lastFedEnd = endSeconds
        }
        lock.unlock()
        detector.consume(output, position: outputFrame)
        lock.lock()
        latestEnd = CMTime(value: nextOutputFrame!, timescale: rate)
        lock.unlock()
    }
}

@MainActor
final class AudioSession: NSObject, SCStreamDelegate, AVAudioPlayerDelegate {
    let events: Events
    let source: String
    private var stream: SCStream?
    private var sink: AudioSink?
    private var input: AsyncStream<AnalyzerInput>.Continuation?
    private var analyzer: SpeechAnalyzer?
    private var results: Task<Void, Never>?
    private var finalizer: Task<Void, Never>?
    private var player: AVAudioPlayer?
    private var playbackID: String?
    private var fileOrigin = Date().timeIntervalSince1970
    private var count = 0
    private var locale: Locale?
    private var format: AVAudioFormat?
    private var guardState: SystemGuard?
    private var speechDetected = false
    private var lastSpeechAt = Date()
    private var lastSpeechEvent = Date.distantPast
    private var silenceHold = 35.0
    private var finalizeInterval = 1.5
    private var asrStarting = false
    private var asrFinishing = false
    private var pendingWake = false
    private var asrGeneration = 0
    private var fixtureTask: Task<Void, Never>?
    private var stopping = false
    private(set) var stopped = false

    init(events: Events, source: String = "system_audio") { self.events = events; self.source = source }

    func start(localeName: String, displayIndex: Int, apps: [String], file: String?, fixture: String? = nil,
               recordDirectory: String? = nil) async throws {
        guard SpeechTranscriber.isAvailable else { throw AudioFailure(message: "Apple SpeechTranscriber is unavailable; macOS 26+ and Apple Silicon required") }
        guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: localeName)) else {
            throw AudioFailure(message: "Unsupported speech language: " + localeName)
        }
        let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [],
            reportingOptions: [.fastResults], attributeOptions: [.audioTimeRange, .transcriptionConfidence])
        if let request = try await AssetInventory.assetInstallationRequest(supporting: [transcriber]) {
            events.send(["event": "preparing", "language": locale.identifier])
            try await request.downloadAndInstall()
        }
        self.locale = locale
        if let file {
            let analyzer = SpeechAnalyzer(modules: [transcriber])
            self.analyzer = analyzer
            results = watch(transcriber, fileMode: true)
            events.send(["event": "ready", "source": "audio_file", "language": locale.identifier])
            let audio = try AVAudioFile(forReading: URL(fileURLWithPath: file))
            _ = try await analyzer.analyzeSequence(from: audio)
            try await analyzer.finalizeAndFinishThroughEndOfInput()
            await results?.value
            stopped = true
            return
        }
        let guardState = SystemGuard()
        self.guardState = guardState
        guardState.changed = { [weak self] state in
            guard (state["pause_reasons"] as? [String])?.isEmpty != true else { return }
            self?.sink?.stopInput()
            self?.events.send(["event": "safety_pause", "reasons": state["pause_reasons"] ?? []])
            Task { await self?.stop(flush: false) }
        }
        guard guardState.allowed else { throw AudioFailure(message: "Audio paused by system lock/lid/session state") }
        var filter: SCContentFilter?
        if fixture == nil {
        if source == "microphone" {
            let status = AVCaptureDevice.authorizationStatus(for: .audio)
            if status == .notDetermined {
                events.send(["event": "permission_required", "permission": "microphone"])
                guard await AVCaptureDevice.requestAccess(for: .audio) else {
                    throw AudioFailure(message: "Microphone permission denied; allow Kibitz Audio or the launching app in System Settings > Privacy & Security > Microphone")
                }
            } else if status != .authorized {
                throw AudioFailure(message: "Microphone permission unavailable; allow Kibitz Audio or the launching app in System Settings > Privacy & Security > Microphone")
            }
        }
        // ScreenCaptureKit requires screen/system audio permission for both streams.
        if !CGPreflightScreenCaptureAccess() {
            events.send(["event": "permission_required", "permission": "screen_system_audio"])
            guard CGRequestScreenCaptureAccess() else {
                throw AudioFailure(message: "Allow Kibitz Audio (or the launching app) in System Settings > Privacy & Security > Screen & System Audio Recording, then restart capture")
            }
        }
        let content = try await SCShareableContent.excludingDesktopWindows(false, onScreenWindowsOnly: false)
        guard displayIndex > 0, displayIndex <= content.displays.count else { throw AudioFailure(message: "Audio capture display not found") }
        let display = content.displays[displayIndex - 1]
        if apps.isEmpty || source == "microphone" {
            filter = SCContentFilter(display: display, excludingApplications: [], exceptingWindows: [])
        } else {
            let included = content.applications.filter { apps.contains($0.bundleIdentifier) }
            guard Set(included.map(\.bundleIdentifier)).isSuperset(of: Set(apps)) else {
                throw AudioFailure(message: "Requested audio app is not running: " + apps.joined(separator: ","))
            }
            filter = SCContentFilter(display: display, including: included, exceptingWindows: [])
        }
        }
        let configuration = SCStreamConfiguration()
        configuration.width = 2; configuration.height = 2
        configuration.minimumFrameInterval = CMTime(seconds: 1, preferredTimescale: 600)
        configuration.capturesAudio = source == "system_audio"
        configuration.captureMicrophone = source == "microphone"
        configuration.excludesCurrentProcessAudio = true
        configuration.sampleRate = 48000; configuration.channelCount = 2
        guard let format = await SpeechAnalyzer.bestAvailableAudioFormat(compatibleWith: [transcriber]) else {
            throw AudioFailure(message: "No compatible local speech audio format")
        }
        self.format = format
        let detector = try VoiceDetector(format: format) { [weak self] detected in
            Task { @MainActor in
                guard let self, !self.stopping else { return }
                guard let detected else {
                    self.events.send(["event": "error", "message": "Local speech detection failed"])
                    await self.stop(flush: false); return
                }
                let changed = self.speechDetected != detected
                self.speechDetected = detected
                if detected { self.lastSpeechAt = Date() }
                if changed || Date().timeIntervalSince(self.lastSpeechEvent) > 10 {
                    self.events.send(["event": "speech", "detected": detected,
                        "captured_at": Events.date(Date().timeIntervalSince1970)])
                    self.lastSpeechEvent = Date()
                }
                if detected { await self.startASR() }
            }
        }
        let sink = AudioSink(detector: detector, format: format, events: events, source: source)
        if let recordDirectory { sink.archive = AudioArchive(directory: recordDirectory, events: events) }
        self.sink = sink
        guard guardState.allowed, !stopping else { throw AudioFailure(message: "Audio paused during startup") }
        if let filter {
            let stream = SCStream(filter: filter, configuration: configuration, delegate: self)
            self.stream = stream
            try stream.addStreamOutput(sink, type: source == "microphone" ? .microphone : .audio,
                                      sampleHandlerQueue: DispatchQueue(label: "kibitz." + source + ".capture"))
            try await stream.startCapture()
            guard guardState.allowed, !stopping else {
                sink.stopInput(); try? await stream.stopCapture()
                throw AudioFailure(message: "Audio paused during startup")
            }
        } else if let fixture {
            // Deterministic verification of the same PCM/detector/ASR path. No devices.
            let file = try AVAudioFile(forReading: URL(fileURLWithPath: fixture))
            let origin = CMClockGetTime(CMClockGetHostTimeClock())
            fixtureTask = Task { [weak self] in
                let count = AVAudioFrameCount(file.processingFormat.sampleRate * 0.02)
                var frame: Int64 = 0
                while !Task.isCancelled, self?.stopping == false {
                    guard let buffer = AVAudioPCMBuffer(pcmFormat: file.processingFormat, frameCapacity: count) else { return }
                    if file.framePosition < file.length { try? file.read(into: buffer, frameCount: count) }
                    else {
                        buffer.frameLength = count
                        for item in UnsafeMutableAudioBufferListPointer(buffer.mutableAudioBufferList) {
                            if let data = item.mData { memset(data, 0, Int(item.mDataByteSize)) }
                        }
                    }
                    sink.consume(buffer, pts: CMTimeAdd(origin,
                        CMTime(value: frame, timescale: Int32(file.processingFormat.sampleRate))))
                    frame += Int64(buffer.frameLength)
                    try? await Task.sleep(for: .milliseconds(20))
                }
            }
        }
        finalizer = Task { [weak self] in
            var finalizedThrough = -1.0, lastFinalize = Date.distantPast
            var generation = -1
            while !Task.isCancelled {
                do { try await Task.sleep(for: .milliseconds(200)) } catch { return }
                guard let self, !self.stopping else { return }
                if !self.speechDetected && Date().timeIntervalSince(self.lastSpeechAt) >= self.silenceHold {
                    await self.finishASR()
                }
                guard let analyzer = self.analyzer, !self.asrFinishing else { continue }
                if generation != self.asrGeneration {
                    generation = self.asrGeneration; finalizedThrough = -1; lastFinalize = .distantPast
                }
                let interval = self.speechDetected ? min(1.4, self.finalizeInterval) : self.finalizeInterval
                guard Date().timeIntervalSince(lastFinalize) >= interval,
                    let end = self.sink?.fedEnd, end > 1 else { continue }
                let through = end - 0.8
                guard through > finalizedThrough else { continue }
                do {
                    try await analyzer.finalize(through: CMTime(seconds: through, preferredTimescale: 48000))
                    finalizedThrough = through; lastFinalize = Date()
                } catch {
                    if !self.stopping && !self.asrFinishing {
                        self.events.send(["event": "error", "message": "Streaming speech finalization failed"])
                        await self.stop(flush: false)
                    }
                }
            }
        }
        events.send(["event": "transcription", "mode": "detecting", "asr_starts": 0])
        events.send(["event": "ready", "source": source, "language": locale.identifier,
            "apps": source == "microphone" ? [] : apps, "microphone": source == "microphone",
            "excludes_helper_playback": source == "system_audio", "fixture_stream": fixture != nil])
    }

    private func watch(_ transcriber: SpeechTranscriber, fileMode: Bool = false) -> Task<Void, Never> {
        Task { [weak self] in
            do {
                for try await result in transcriber.results {
                    guard let self, result.isFinal else { continue }
                    let text = String(result.text.characters).trimmingCharacters(in: .whitespacesAndNewlines)
                    guard !text.isEmpty else { continue }
                    let origin = self.sink?.origin ?? self.fileOrigin
                    let start = max(0, result.range.start.seconds)
                    let rawEnd = CMTimeRangeGetEnd(result.range).seconds
                    let end = min(rawEnd, self.sink?.endTime?.seconds ?? rawEnd)
                    guard end > start else { continue }
                    if !fileMode, let sink = self.sink, !sink.hasSignal(start: start, end: end) { continue }
                    self.count += 1
                    self.events.send(["event": "segment", "id": self.count,
                        "source": fileMode ? "audio_file" : self.source,
                        "start_at": Events.date(origin + start), "end_at": Events.date(origin + end),
                        "text": text, "final": true, "language": self.locale?.identifier ?? "",
                        "received_at": Events.date(Date().timeIntervalSince1970)])
                }
            } catch {
                if let self, !self.stopping && !self.asrFinishing {
                    self.events.send(["event": "error", "message": "Speech transcription failed"])
                    await self.stop(flush: false)
                }
            }
        }
    }

    private func startASR() async {
        guard !stopping, analyzer == nil, !asrStarting, let locale, let format else { return }
        if asrFinishing { pendingWake = true; return }
        asrStarting = true; sink?.prepareASR()
        let transcriber = SpeechTranscriber(locale: locale, transcriptionOptions: [],
            reportingOptions: [.fastResults], attributeOptions: [.audioTimeRange, .transcriptionConfidence])
        let next = SpeechAnalyzer(modules: [transcriber],
            options: .init(priority: .userInitiated, modelRetention: .whileInUse))
        let (sequence, continuation) = AsyncStream<AnalyzerInput>.makeStream(bufferingPolicy: .bufferingOldest(1000))
        do {
            try await next.prepareToAnalyze(in: format)
            guard !stopping, guardState?.allowed == true else {
                await next.cancelAndFinishNow(); asrStarting = false; return
            }
            results = watch(transcriber)
            try await next.start(inputSequence: sequence)
            guard !stopping else { await next.cancelAndFinishNow(); asrStarting = false; return }
            analyzer = next; asrGeneration += 1
            sink?.attachASR(continuation)
            events.send(["event": "transcription", "mode": "transcribing", "asr_starts": asrGeneration,
                         "pcm_coverage": sink?.coverage ?? [:]])
        } catch {
            events.send(["event": "error", "message": "Unable to start local transcription"])
            await next.cancelAndFinishNow()
            await stop(flush: false)
        }
        asrStarting = false
    }

    private func finishASR() async {
        guard let old = analyzer, !asrFinishing else { return }
        asrFinishing = true; analyzer = nil
        sink?.detachASR()
        try? await old.finalizeAndFinishThroughEndOfInput()
        await results?.value
        results = nil; asrFinishing = false
        if !stopping {
            events.send(["event": "transcription", "mode": "detecting", "asr_starts": asrGeneration,
                         "pcm_coverage": sink?.coverage ?? [:]])
            if pendingWake || speechDetected { pendingWake = false; await startASR() }
        }
    }

    nonisolated func stream(_ stream: SCStream, didStopWithError error: Error) {
        Task { @MainActor in
            events.send(["event": "error", "message": "System audio stopped: \(error.localizedDescription)"])
            await stop(flush: false)
        }
    }

    func command(_ object: [String: Any]) async {
        if object["command"] as? String == "stop" { await stop(flush: object["flush"] as? Bool ?? true); return }
        if object["command"] as? String == "attention", let score = object["score"] as? Double,
            score.isFinite, score >= 0, score <= 100 {
            silenceHold = 3 + 57 * pow(score / 100, 2)
            finalizeInterval = 3 - 2 * score / 100
            events.send(["event": "attention_done", "score": score,
                "silence_hold_s": silenceHold, "finalize_interval_s": finalizeInterval])
            return
        }
        if object["command"] as? String == "suppress_input", source == "microphone",
           let value = object["suppressed"] as? Bool, let id = object["id"] as? String {
            sink?.setSuppressed(value)
            events.send(["event": "suppression_done", "id": id, "suppressed": value])
            return
        }
        if object["command"] as? String == "stop_playback" {
            player?.stop(); player = nil
            if let id = playbackID {
                events.send(["event": "playback_done", "id": id, "error": "Playback cancelled"])
            }
            playbackID = nil
            return
        }
        guard object["command"] as? String == "play", let path = object["path"] as? String,
              let id = object["id"] as? String else { return }
        guard player == nil else { events.send(["event": "playback_done", "id": id, "error": "Playback already active"]); return }
        do {
            let next = try AVAudioPlayer(contentsOf: URL(fileURLWithPath: path))
            player = next; playbackID = id; next.delegate = self
            guard next.play() else { throw AudioFailure(message: "Local audio playback could not start") }
        } catch {
            player = nil; playbackID = nil
            events.send(["event": "playback_done", "id": id, "error": error.localizedDescription])
        }
    }

    nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor in
            events.send(["event": "playback_done", "id": playbackID ?? "", "success": flag])
            self.player = nil; self.playbackID = nil
        }
    }

    func stop(flush: Bool = true) async {
        guard !stopping && !stopped else { return }
        stopping = true
        finalizer?.cancel()
        fixtureTask?.cancel()
        guardState?.changed = nil
        sink?.stopInput()
        player?.stop(); player = nil
        sink?.setSuppressed(false)
        try? await stream?.stopCapture()
        input?.finish()
        sink?.detachASR()
        sink?.archive?.close()
        if flush {
            do {
                try await analyzer?.finalizeAndFinishThroughEndOfInput()
            } catch {
                events.send(["event": "gap", "reason": "asr_finalize_failed",
                    "at": Events.date(Date().timeIntervalSince1970)])
                await analyzer?.cancelAndFinishNow()
            }
            await results?.value
        } else {
            await analyzer?.cancelAndFinishNow()
        }
        stopped = true
        events.send(["event": "stopped"])
    }
}

@main struct SystemAudio {
    @MainActor static func main() async {
        let events = Events()
        let args = Array(CommandLine.arguments.dropFirst())
        func value(_ flag: String, fallback: String) -> String {
            guard let index = args.firstIndex(of: flag), index + 1 < args.count else { return fallback }
            return args[index + 1]
        }
        let language = value("--language", fallback: "zh_CN")
        do {
            if args.contains("--check") || args.contains("--download-assets") {
                if args.contains("--download-assets") {
                    guard let locale = await SpeechTranscriber.supportedLocale(equivalentTo: Locale(identifier: language)) else { throw AudioFailure(message: "Unsupported speech language") }
                    let module = SpeechTranscriber(locale: locale, transcriptionOptions: [],
                        reportingOptions: [.fastResults], attributeOptions: [.audioTimeRange, .transcriptionConfidence])
                    if let request = try await AssetInventory.assetInstallationRequest(supporting: [module]) {
                        try await request.downloadAndInstall()
                    }
                }
                let microphonePermission: String
                switch AVCaptureDevice.authorizationStatus(for: .audio) {
                case .authorized: microphonePermission = "authorized"
                case .notDetermined: microphonePermission = "not_determined"
                case .denied: microphonePermission = "denied"
                case .restricted: microphonePermission = "restricted"
                @unknown default: microphonePermission = "unknown"
                }
                events.send(["event": "capabilities", "available": SpeechTranscriber.isAvailable,
                    "screen_capture_allowed": CGPreflightScreenCaptureAccess(),
                    "microphone_authorization": microphonePermission,
                    "installed_languages": await SpeechTranscriber.installedLocales.map(\.identifier).sorted(),
                    "supported_languages": await SpeechTranscriber.supportedLocales.map(\.identifier).sorted()])
                return
            }
            let source = value("--source", fallback: "system_audio")
            guard ["system_audio", "microphone"].contains(source) else { throw AudioFailure(message: "Invalid capture source") }
            let session = AudioSession(events: events, source: source)
            var sources = [DispatchSourceSignal]()
            for number in [SIGINT, SIGTERM] {
                signal(number, SIG_IGN)
                let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
                source.setEventHandler { Task { await session.stop() } }
                source.resume(); sources.append(source)
            }
            let file = args.contains("--file") ? value("--file", fallback: "") : nil
            if file == nil {
            Task.detached {
                while let line = readLine() {
                    if let data = line.data(using: .utf8), let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
                        await session.command(object)
                        if object["command"] as? String == "stop" {
                            try? await Task.sleep(for: .milliseconds(300)); exit(0)
                        }
                    }
                }
                await session.stop(flush: false)
                exit(0)
            }
            }
            let apps = args.indices.compactMap { args[$0] == "--app" && $0 + 1 < args.count ? args[$0 + 1] : nil }
            try await session.start(localeName: language, displayIndex: Int(value("--display", fallback: "1")) ?? 1, apps: apps, file: file,
                fixture: args.contains("--fixture-stream") ? value("--fixture-stream", fallback: "") : nil,
                recordDirectory: args.contains("--record-dir") ? value("--record-dir", fallback: "") : nil)
            if file != nil { return }
            let seconds = Double(value("--seconds", fallback: "0")) ?? 0
            if seconds > 0 { Task { try? await Task.sleep(for: .seconds(seconds)); await session.stop() } }
            while !session.stopped { try await Task.sleep(for: .milliseconds(100)) }
            // Let finalized results and playback cancellation drain before exit.
            try? await Task.sleep(for: .milliseconds(300))
            withExtendedLifetime(sources) {}
        } catch {
            events.send(["event": "error", "message": error.localizedDescription])
            exit(1)
        }
    }
}
