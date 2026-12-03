// Meeting Recorder for macOS — menu bar app. Records Teams calls (call audio + own microphone)
// and sends them to the Mac Studio's meeting service (/api/ingest), like the Windows app:
//  • a call is running while a call app (Teams) uses the microphone (Core Audio process objects)
//  • call audio: a Core Audio process tap on the system output (macOS 14.4+, "System Audio
//    Recording" permission); microphone: AVAudioEngine (default input)
//  • 10-s stereo 16 kHz WAV chunks (left = mic, right = call) queued on disk and uploaded in
//    order; kept while the server is unreachable; "<ms>.end" tells the server the call ended
// Built by build.sh (swiftc, universal, ad-hoc signed). Settings:
//   ~/Library/Application Support/MeetingRecorder/config.json
import AppKit
import AudioToolbox
import AVFoundation
import CoreAudio
import Darwin

// MARK: - settings, log

let supportDir = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
    .appendingPathComponent("MeetingRecorder")
let queueDir = supportDir.appendingPathComponent("queue")

struct Config: Codable {
    var server = "http://mac.home.arpa:8765"
    /// tried in order when `server` can't be reached (e.g. the Mac Studio's Bonjour name *.local)
    var fallbacks: [String] = []
    var source = Config.defaultSource()
    var auto = true
    var callApps = ["com.microsoft.teams2", "com.microsoft.teams", "Microsoft Teams"]
    var endAfterSec = 8.0

    init() {}
    init(from d: Decoder) throws {   // missing keys keep their defaults
        let c = try d.container(keyedBy: CodingKeys.self)
        server = try c.decodeIfPresent(String.self, forKey: .server) ?? server
        fallbacks = try c.decodeIfPresent([String].self, forKey: .fallbacks) ?? fallbacks
        source = try c.decodeIfPresent(String.self, forKey: .source) ?? source
        auto = try c.decodeIfPresent(Bool.self, forKey: .auto) ?? auto
        callApps = try c.decodeIfPresent([String].self, forKey: .callApps) ?? callApps
        endAfterSec = try c.decodeIfPresent(Double.self, forKey: .endAfterSec) ?? endAfterSec
    }

    static var file: URL { supportDir.appendingPathComponent("config.json") }

    static func load() -> Config {
        if let d = try? Data(contentsOf: file), let c = try? JSONDecoder().decode(Config.self, from: d) { return c }
        let c = Config()
        c.save()
        return c
    }

    func save() {
        try? FileManager.default.createDirectory(at: supportDir, withIntermediateDirectories: true)
        let e = JSONEncoder()
        e.outputFormatting = [.prettyPrinted, .sortedKeys]
        try? e.encode(self).write(to: Config.file)
    }

    static func defaultSource() -> String {
        let name = Host.current().localizedName ?? ProcessInfo.processInfo.hostName
        let ok = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "_.-"))
        var t = String(String.UnicodeScalarView(name.lowercased().unicodeScalars.map { ok.contains($0) ? $0 : "-" }))
        t = t.trimmingCharacters(in: CharacterSet(charactersIn: "-"))
        return t.isEmpty ? "mac" : String(t.prefix(40))
    }
}

func note(_ s: String) {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    let line = "\(f.string(from: Date())) \(s)\n"
    let url = supportDir.appendingPathComponent("log.txt")
    try? FileManager.default.createDirectory(at: supportDir, withIntermediateDirectories: true)
    if let h = try? FileHandle(forWritingTo: url) {
        h.seekToEndOfFile()
        h.write(line.data(using: .utf8)!)
        try? h.close()
    } else {
        try? line.write(to: url, atomically: true, encoding: .utf8)
    }
}

// MARK: - Core Audio helpers

func address(_ sel: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: kAudioObjectPropertyScopeGlobal, mElement: kAudioObjectPropertyElementMain)
}

func audioProcessObjects() -> [AudioObjectID] {
    var addr = address(kAudioHardwarePropertyProcessObjectList)
    var size: UInt32 = 0
    let sys = AudioObjectID(kAudioObjectSystemObject)
    guard AudioObjectGetPropertyDataSize(sys, &addr, 0, nil, &size) == noErr, size > 0 else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(sys, &addr, 0, nil, &size, &ids) == noErr else { return [] }
    return ids
}

func processUInt32(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> UInt32 {
    var addr = address(sel)
    var v: UInt32 = 0
    var size = UInt32(MemoryLayout<UInt32>.size)
    return AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &v) == noErr ? v : 0
}

func processPID(_ obj: AudioObjectID) -> pid_t {
    var addr = address(kAudioProcessPropertyPID)
    var v: pid_t = 0
    var size = UInt32(MemoryLayout<pid_t>.size)
    return AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, &v) == noErr ? v : 0
}

func processBundleID(_ obj: AudioObjectID) -> String {
    var addr = address(kAudioProcessPropertyBundleID)
    var v: Unmanaged<CFString>?
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    let err = withUnsafeMutablePointer(to: &v) { AudioObjectGetPropertyData(obj, &addr, 0, nil, &size, $0) }
    guard err == noErr, let s = v else { return "" }
    return s.takeRetainedValue() as String
}

func processPath(_ pid: pid_t) -> String {
    var buf = [CChar](repeating: 0, count: 4096)
    return proc_pidpath(pid, &buf, UInt32(buf.count)) > 0 ? String(cString: buf) : ""
}

/// True while a call app (Teams, incl. its helper processes) is recording from a microphone.
func callAppUsesMic(_ apps: [String]) -> String? {
    for obj in audioProcessObjects() where processUInt32(obj, kAudioProcessPropertyIsRunningInput) != 0 {
        let bid = processBundleID(obj)
        let path = processPath(processPID(obj))
        for a in apps where (!bid.isEmpty && bid.hasPrefix(a)) || path.contains(a) {
            return bid.isEmpty ? (path as NSString).lastPathComponent : bid
        }
    }
    return nil
}

// MARK: - audio plumbing

/// Thread-safe float sample buffer filled from audio callbacks.
final class RawBuffer {
    private var s: [Float] = []
    private let lock = NSLock()
    var rate: Double = 48000
    private(set) var lastAppend = Date()   // the microphone's watchdog

    func touch() { lock.lock(); lastAppend = Date(); lock.unlock() }

    func append(_ p: UnsafePointer<Float>, frames: Int, channels: Int, interleaved: Bool, stride: Int = 1) {
        lock.lock()
        defer { lock.unlock() }
        lastAppend = Date()
        if channels <= 1 {
            s.append(contentsOf: UnsafeBufferPointer(start: p, count: frames))
        } else if interleaved {
            for i in 0..<frames {
                var v: Float = 0
                for c in 0..<channels { v += p[i * channels + c] }
                s.append(v / Float(channels))
            }
        }
    }

    func appendMono(_ x: [Float]) { lock.lock(); lastAppend = Date(); s.append(contentsOf: x); lock.unlock() }

    func take() -> [Float] {
        lock.lock()
        defer { s.removeAll(keepingCapacity: true); lock.unlock() }
        return s
    }
}

/// Native rate → 16 kHz (box pre-filter + linear interpolation; plenty for speech).
final class Resampler {
    private let ratio: Double
    private var ring: [Float]
    private var ri = 0
    private var acc: Double = 0
    private var pos = 0.0
    private var pending: [Float] = []   // filtered samples not yet interpolated

    init(from rate: Double) {
        ratio = rate / 16000
        ring = [Float](repeating: 0, count: max(1, Int(ratio.rounded(.down))))
    }

    func process(_ x: [Float]) -> [Float] {
        if ratio == 1 { return x }
        let box = ring.count
        pending.reserveCapacity(pending.count + x.count)
        for v in x {   // running moving average against aliasing (state survives calls)
            acc += Double(v) - Double(ring[ri])
            ring[ri] = v
            ri = (ri + 1) % box
            pending.append(Float(acc / Double(box)))
        }
        var out: [Float] = []
        out.reserveCapacity(Int(Double(pending.count) / ratio) + 1)
        var p = pos
        while p + 1 < Double(pending.count) {
            let j = Int(p)
            let t = Float(p - Double(j))
            out.append(pending[j] + (pending[j + 1] - pending[j]) * t)
            p += ratio
        }
        let used = min(Int(p), pending.count)
        pending.removeFirst(used)
        pos = p - Double(used)
        return out
    }
}

final class CallRecorder {
    let started = Date()
    private(set) var chunks = 0
    private var engine = AVAudioEngine()
    private let mic = RawBuffer(), call = RawBuffer()
    private var micRS: Resampler!, callRS: Resampler!
    private var m16: [Float] = [], c16: [Float] = []
    private var written: Int64 = 0
    private let startMs = Int64(Date().timeIntervalSince1970 * 1000)
    private var timer: DispatchSourceTimer?
    private let q = DispatchQueue(label: "recorder")
    private var tapID = AudioObjectID(kAudioObjectUnknown)
    private var aggID = AudioObjectID(kAudioObjectUnknown)
    private var procID: AudioDeviceIOProcID?
    private var stopped = false
    private var micObserver: NSObjectProtocol?
    private var outputListener: AudioObjectPropertyListenerBlock?
    private var lastMicRestart = Date.distantPast
    private(set) var micName = "default microphone"

    init() throws {
        try startMic()
        // call audio: tap on everything the Mac plays (Teams' output included)
        try startTap()
        // device changes: AVAudioEngine stops itself when the input device changes (AirPods,
        // headset) — start it again on the new device; the output change rebuilds the tap
        micObserver = NotificationCenter.default.addObserver(forName: .AVAudioEngineConfigurationChange,
                                                             object: nil, queue: nil) { [weak self] n in
            guard let self = self, (n.object as AnyObject?) === self.engine else { return }
            self.q.async { self.restartMic("audio device changed") }
        }
        var addr = address(kAudioHardwarePropertyDefaultOutputDevice)
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in self?.rebuildTap("output device changed") }
        if AudioObjectAddPropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &addr, q, block) == noErr {
            outputListener = block
        }
        let t = DispatchSource.makeTimerSource(queue: q)
        t.schedule(deadline: .now() + 0.2, repeating: 0.2)
        t.setEventHandler { [weak self] in self?.pump(final: false) }
        t.resume()
        timer = t
        note("recording: mic '\(micName)' \(Int(mic.rate)) Hz, call audio \(Int(call.rate)) Hz")
    }

    private func startMic() throws {
        let input = engine.inputNode
        let fmt = input.inputFormat(forBus: 0)
        guard fmt.sampleRate > 0 else { throw NSError(domain: "MeetingRecorder", code: 1, userInfo: [NSLocalizedDescriptionKey: "no microphone"]) }
        mic.rate = fmt.sampleRate
        micRS = Resampler(from: fmt.sampleRate)
        input.installTap(onBus: 0, bufferSize: 4096, format: fmt) { [mic] buf, _ in
            guard let ch = buf.floatChannelData else { return }
            let n = Int(buf.frameLength), chans = Int(buf.format.channelCount)
            if chans <= 1 || buf.format.isInterleaved == false {
                if chans <= 1 { mic.append(ch[0], frames: n, channels: 1, interleaved: false); return }
                var m = [Float](repeating: 0, count: n)   // non-interleaved: average the planes
                for c in 0..<chans { for i in 0..<n { m[i] += ch[c][i] } }
                mic.appendMono(m.map { $0 / Float(chans) })
            } else {
                mic.append(ch[0], frames: n, channels: chans, interleaved: true)
            }
        }
        try engine.start()
        mic.touch()
        micName = defaultDeviceName(kAudioHardwarePropertyDefaultInputDevice) ?? "default microphone"
    }

    /// On q. Flush what the old device delivered, start again on the current default input.
    private func restartMic(_ why: String) {
        guard !stopped else { return }
        lastMicRestart = Date()
        m16 += micRS.process(mic.take())
        engine.inputNode.removeTap(onBus: 0)
        engine.stop()
        engine = AVAudioEngine()   // a fresh engine picks up the new default input reliably
        do {
            try startMic()
            note("microphone restarted (\(why)): '\(micName)' \(Int(mic.rate)) Hz")
        } catch {
            note("microphone restart failed (\(why)): \(error.localizedDescription) — retrying")
        }
    }

    /// On q. Tear the tap down and build it again (after an output device change).
    private func rebuildTap(_ why: String) {
        guard !stopped else { return }
        c16 += callRS.process(call.take())
        stopTap()
        do {
            try startTap()
            note("call audio tap rebuilt (\(why)), \(Int(call.rate)) Hz")
        } catch {
            note("call audio tap rebuild failed (\(why)): \(error.localizedDescription)")
        }
    }

    private func startTap() throws {
        let desc = CATapDescription(stereoGlobalTapButExcludeProcesses: [])
        desc.uuid = UUID()
        desc.isPrivate = true
        desc.muteBehavior = .unmuted
        desc.name = "MeetingRecorder"
        var err = AudioHardwareCreateProcessTap(desc, &tapID)
        guard err == noErr else { throw NSError(domain: "MeetingRecorder", code: Int(err), userInfo: [NSLocalizedDescriptionKey: "system audio tap failed (\(err)) — allow 'System Audio Recording'"]) }
        var addr = address(kAudioTapPropertyFormat)
        var asbd = AudioStreamBasicDescription()
        var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        AudioObjectGetPropertyData(tapID, &addr, 0, nil, &size, &asbd)
        call.rate = asbd.mSampleRate > 0 ? asbd.mSampleRate : 48000
        callRS = Resampler(from: call.rate)
        let channels = Int(max(1, asbd.mChannelsPerFrame))
        let interleaved = (asbd.mFormatFlags & kAudioFormatFlagIsNonInterleaved) == 0
        let agg: [String: Any] = [
            kAudioAggregateDeviceNameKey: "MeetingRecorder",
            kAudioAggregateDeviceUIDKey: UUID().uuidString,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [[kAudioSubTapUIDKey: desc.uuid.uuidString, kAudioSubTapDriftCompensationKey: true]],
        ]
        err = AudioHardwareCreateAggregateDevice(agg as CFDictionary, &aggID)
        guard err == noErr else { throw NSError(domain: "MeetingRecorder", code: Int(err), userInfo: [NSLocalizedDescriptionKey: "aggregate device failed (\(err))"]) }
        let call = self.call
        err = AudioDeviceCreateIOProcIDWithBlock(&procID, aggID, nil) { _, inData, _, _, _ in
            let abl = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inData))
            if interleaved {
                guard let b = abl.first, let d = b.mData else { return }
                let n = Int(b.mDataByteSize) / (MemoryLayout<Float>.size * channels)
                call.append(d.assumingMemoryBound(to: Float.self), frames: n, channels: channels, interleaved: true)
            } else {
                guard let b0 = abl.first, b0.mData != nil else { return }
                let n = Int(b0.mDataByteSize) / MemoryLayout<Float>.size
                var m = [Float](repeating: 0, count: n)
                for b in abl { if let d = b.mData?.assumingMemoryBound(to: Float.self) { for i in 0..<n { m[i] += d[i] } } }
                let k = Float(abl.count)
                call.appendMono(m.map { $0 / k })
            }
        }
        guard err == noErr, let p = procID else { throw NSError(domain: "MeetingRecorder", code: Int(err), userInfo: [NSLocalizedDescriptionKey: "IO proc failed (\(err))"]) }
        err = AudioDeviceStart(aggID, p)
        guard err == noErr else { throw NSError(domain: "MeetingRecorder", code: Int(err), userInfo: [NSLocalizedDescriptionKey: "tap start failed (\(err))"]) }
    }

    private func stopTap() {
        if let p = procID { AudioDeviceStop(aggID, p); AudioDeviceDestroyIOProcID(aggID, p) }
        procID = nil
        if aggID != kAudioObjectUnknown { AudioHardwareDestroyAggregateDevice(aggID) }
        aggID = AudioObjectID(kAudioObjectUnknown)
        if tapID != kAudioObjectUnknown { AudioHardwareDestroyProcessTap(tapID) }
        tapID = AudioObjectID(kAudioObjectUnknown)
    }

    private func pump(final: Bool) {
        m16 += micRS.process(mic.take())
        c16 += callRS.process(call.take())
        if !final && !stopped {
            // the microphone is the clock; if it delivers nothing (device gone, engine stopped),
            // the wall clock takes over with silence so the call audio keeps flowing …
            let silent = Date().timeIntervalSince(mic.lastAppend)
            if silent > 1.5 {
                let due = Int64((Date().timeIntervalSince(started) - 0.3) * 16000) - written - Int64(m16.count)
                if due > 0 { m16 += [Float](repeating: 0, count: Int(due)) }
            }
            // … and the microphone is started again
            if silent > 3, Date().timeIntervalSince(lastMicRestart) > 5 { restartMic("no microphone data") }
        }
        while m16.count >= 160_000 { cut(160_000) }
        if final && m16.count > 8000 { cut(m16.count) }
    }

    private func cut(_ n: Int) {
        var pcm = Data(count: n * 4)
        pcm.withUnsafeMutableBytes { raw in
            let p = raw.bindMemory(to: Int16.self)
            for i in 0..<n {
                p[2 * i] = Int16(clamping: Int((m16[i] * 32767).rounded()))
                p[2 * i + 1] = i < c16.count ? Int16(clamping: Int((c16[i] * 32767).rounded())) : 0
            }
        }
        m16.removeFirst(n)
        c16.removeFirst(min(n, c16.count))
        if c16.count > m16.count + 8000 { c16.removeFirst(c16.count - m16.count) }   // resync to the mic clock
        let ms = startMs + written * 1000 / 16000
        written += Int64(n)
        Uploader.shared.enqueue(ms: ms, wav: wav(pcm))
        chunks += 1
    }

    private func wav(_ pcm: Data) -> Data {
        var d = Data()
        func u32(_ v: UInt32) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 4)) }
        func u16(_ v: UInt16) { var x = v.littleEndian; d.append(Data(bytes: &x, count: 2)) }
        d.append("RIFF".data(using: .ascii)!); u32(UInt32(36 + pcm.count)); d.append("WAVE".data(using: .ascii)!)
        d.append("fmt ".data(using: .ascii)!); u32(16); u16(1); u16(2); u32(16000); u32(16000 * 4); u16(4); u16(16)
        d.append("data".data(using: .ascii)!); u32(UInt32(pcm.count)); d.append(pcm)
        return d
    }

    func stop() {
        q.sync { stopped = true }
        timer?.cancel()
        if let o = micObserver { NotificationCenter.default.removeObserver(o) }
        if let b = outputListener {
            var addr = address(kAudioHardwarePropertyDefaultOutputDevice)
            AudioObjectRemovePropertyListenerBlock(AudioObjectID(kAudioObjectSystemObject), &addr, q, b)
        }
        q.sync {
            engine.inputNode.removeTap(onBus: 0)
            engine.stop()
            stopTap()
            pump(final: true)
        }
        note("recording stopped after \(chunks) chunks")
    }
}

/// Name of the current default input/output device (for the log).
func defaultDeviceName(_ sel: AudioObjectPropertySelector) -> String? {
    var addr = address(sel)
    var dev = AudioObjectID(0)
    var size = UInt32(MemoryLayout<AudioObjectID>.size)
    guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &size, &dev) == noErr else { return nil }
    var naddr = address(kAudioObjectPropertyName)
    var name: Unmanaged<CFString>?
    var nsize = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    let err = withUnsafeMutablePointer(to: &name) { AudioObjectGetPropertyData(dev, &naddr, 0, nil, &nsize, $0) }
    guard err == noErr, let n = name else { return nil }
    return n.takeRetainedValue() as String
}

// MARK: - upload queue

final class Uploader {
    static let shared = Uploader()
    var config = Config()
    private(set) var lastError = ""
    private let wake = DispatchSemaphore(value: 0)

    var pending: Int { (try? FileManager.default.contentsOfDirectory(atPath: queueDir.path).count) ?? 0 }

    func start(_ c: Config) {
        config = c
        try? FileManager.default.createDirectory(at: queueDir, withIntermediateDirectories: true)
        Thread { [weak self] in self?.loop() }.start()
    }

    func enqueue(ms: Int64, wav: Data) {
        let url = queueDir.appendingPathComponent(String(format: "%013lld.wav", ms))
        try? wav.write(to: url, options: .atomic)
        wake.signal()
    }

    func enqueueEnd() {
        let ms = Int64(Date().timeIntervalSince1970 * 1000) + 1
        FileManager.default.createFile(atPath: queueDir.appendingPathComponent(String(format: "%013lld.end", ms)).path, contents: Data())
        wake.signal()
    }

    private func loop() {
        while true {
            let files = ((try? FileManager.default.contentsOfDirectory(atPath: queueDir.path)) ?? [])
                .filter { $0.hasSuffix(".wav") || $0.hasSuffix(".end") }.sorted()
            for f in files {
                if !send(queueDir.appendingPathComponent(f)) { break }
                try? FileManager.default.removeItem(at: queueDir.appendingPathComponent(f))
            }
            _ = wake.wait(timeout: .now() + (lastError.isEmpty ? 3 : 15))
        }
    }

    /// server + fallbacks, without trailing slashes and duplicates
    var servers: [String] {
        var out: [String] = []
        for s in [config.server] + config.fallbacks {
            let t = s.trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
            if !t.isEmpty && !out.contains(t) { out.append(t) }
        }
        return out
    }
    private var activeIdx = 0
    /// the address that answered last (shown in the menu, used for "Open meetings page")
    var activeServer: String { let s = servers; return s.isEmpty ? config.server : s[min(activeIdx, s.count - 1)] }

    private func send(_ file: URL) -> Bool {
        let list = servers
        guard !list.isEmpty else { return false }
        let first = min(activeIdx, list.count - 1)
        var lastMsg = ""
        for k in 0..<list.count {   // the last working address first, then the others
            let i = (first + k) % list.count
            switch post(file, to: list[i]) {
            case .ok, .refused:
                if i != activeIdx { note("server: using \(list[i])") }
                activeIdx = i
                lastError = ""
                return true
            case .httpError(let msg):   // the server answered — another address won't help
                if lastError != msg { note("upload: \(msg)") }
                lastError = msg
                return false
            case .unreachable(let msg):
                lastMsg = "\(list[i]): \(msg)"
            }
        }
        if lastError != lastMsg { note("upload: \(lastMsg)") }
        lastError = lastMsg
        return false
    }

    private enum Outcome { case ok, refused, httpError(String), unreachable(String) }

    private func post(_ file: URL, to server: String) -> Outcome {
        let src = config.source.addingPercentEncoding(withAllowedCharacters: .urlQueryAllowed) ?? config.source
        let name = file.deletingPathExtension().lastPathComponent
        let isEnd = file.pathExtension == "end"
        let urlStr = isEnd ? "\(server)/api/ingest/end?source=\(src)"
                           : "\(server)/api/ingest?source=\(src)&start=\(Int64(name) ?? 0)"
        guard let url = URL(string: urlStr) else { return .unreachable("bad address") }
        var req = URLRequest(url: url, timeoutInterval: 60)
        req.httpMethod = "POST"
        req.setValue("meetings", forHTTPHeaderField: "X-Requested-With")
        if !isEnd {
            req.setValue("audio/wav", forHTTPHeaderField: "Content-Type")
            req.httpBody = try? Data(contentsOf: file)
        }
        var result = Outcome.unreachable("no answer")
        let done = DispatchSemaphore(value: 0)
        URLSession.shared.dataTask(with: req) { data, resp, err in
            if let r = resp as? HTTPURLResponse {
                if r.statusCode == 200 { result = .ok }
                else if r.statusCode == 400 {
                    note("server refused \(file.lastPathComponent): \(String(data: data ?? Data(), encoding: .utf8) ?? "")")
                    result = .refused   // a broken chunk: drop it, don't block the queue
                } else { result = .httpError("HTTP \(r.statusCode)") }
            } else {
                result = .unreachable(err?.localizedDescription ?? "no answer")
            }
            done.signal()
        }.resume()
        done.wait()
        return result
    }
}

// MARK: - menu bar app

final class App: NSObject, NSApplicationDelegate {
    var cfg = Config.load()
    let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    let menu = NSMenu()
    let statusLine = NSMenuItem(title: "", action: nil, keyEquivalent: "")
    var autoItem: NSMenuItem!, manualItem: NSMenuItem!, loginItem: NSMenuItem!
    var recorder: CallRecorder?
    var manual = false
    var lastCall = Date.distantPast
    var failedAt = Date.distantPast
    var problem = ""
    var timer: Timer?

    func applicationDidFinishLaunching(_ n: Notification) {
        autoItem = NSMenuItem(title: "Record Teams calls automatically", action: #selector(toggleAuto), keyEquivalent: "")
        manualItem = NSMenuItem(title: "Start recording now", action: #selector(toggleManual), keyEquivalent: "")
        loginItem = NSMenuItem(title: "Open at login", action: #selector(toggleLogin), keyEquivalent: "")
        for i in [autoItem!, manualItem!, loginItem!] { i.target = self }
        menu.addItem(statusLine)
        menu.addItem(.separator())
        menu.addItem(autoItem)
        menu.addItem(manualItem)
        let page = NSMenuItem(title: "Open meetings page", action: #selector(openPage), keyEquivalent: "")
        page.target = self
        menu.addItem(page)
        menu.addItem(.separator())
        menu.addItem(loginItem)
        let settings = NSMenuItem(title: "Settings file…", action: #selector(openSettings), keyEquivalent: "")
        settings.target = self
        menu.addItem(settings)
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit", action: #selector(quit), keyEquivalent: "q"))
        menu.items.last?.target = self
        item.menu = menu
        Uploader.shared.start(cfg)
        AVCaptureDevice.requestAccess(for: .audio) { ok in note("microphone permission: \(ok)") }
        timer = Timer.scheduledTimer(withTimeInterval: 2, repeats: true) { [weak self] _ in self?.tick() }
        note("started — server \(Uploader.shared.servers.joined(separator: " / ")), source '\(cfg.source)', auto \(cfg.auto)")
        refresh()
    }

    func tick() {
        if !manual {
            if cfg.auto, let app = callAppUsesMic(cfg.callApps) {
                lastCall = Date()
                if recorder == nil && Date().timeIntervalSince(failedAt) > 60 { start("\(app) call") }
            } else if recorder != nil, Date().timeIntervalSince(lastCall) >= cfg.endAfterSec {
                stop("call ended")
            }
        }
        refresh()
    }

    func start(_ why: String) {
        do {
            recorder = try CallRecorder()
            problem = ""
            note("start: \(why)")
        } catch {
            recorder = nil
            failedAt = Date()
            problem = error.localizedDescription
            note("cannot record: \(problem)")
        }
    }

    func stop(_ why: String) {
        recorder?.stop()
        recorder = nil
        Uploader.shared.enqueueEnd()
        note("stop: \(why)")
    }

    func refresh() {
        let pending = Uploader.shared.pending
        let offline = !Uploader.shared.lastError.isEmpty
        var text: String
        if let r = recorder {
            let s = Int(Date().timeIntervalSince(r.started))
            text = String(format: "● Recording %02d:%02d", s / 60, s % 60)
        } else {
            text = cfg.auto ? "Waiting for a Teams call" : "Idle (automatic recording off)"
        }
        if recorder == nil && !problem.isEmpty { text = "Cannot record: \(problem)" }
        if pending > 0 { text += " · \(pending) to send" + (offline ? " (server unreachable)" : "") }
        statusLine.title = text
        let sym = recorder != nil ? "record.circle.fill" : (offline && pending > 0 ? "exclamationmark.circle" : "mic")
        let img = NSImage(systemSymbolName: sym, accessibilityDescription: "Meeting Recorder")
        img?.isTemplate = recorder == nil
        item.button?.image = img
        item.button?.contentTintColor = recorder != nil ? .systemRed : nil
        item.button?.toolTip = text
        autoItem.state = cfg.auto ? .on : .off
        manualItem.title = (recorder != nil && manual) ? "Stop recording" : "Start recording now"
        manualItem.isEnabled = recorder == nil || manual
        loginItem.state = FileManager.default.fileExists(atPath: loginPlist.path) ? .on : .off
    }

    @objc func toggleAuto() { cfg.auto.toggle(); cfg.save(); refresh() }

    @objc func toggleManual() {
        if recorder != nil && manual { manual = false; stop("stopped by hand") }
        else if recorder == nil { manual = true; start("started by hand"); if recorder == nil { manual = false } }
        refresh()
    }

    var loginPlist: URL {
        FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/LaunchAgents/com.local.meetings.macrecorder.plist")
    }

    @objc func toggleLogin() {
        if FileManager.default.fileExists(atPath: loginPlist.path) {
            try? FileManager.default.removeItem(at: loginPlist)
        } else {
            let exe = Bundle.main.executablePath ?? ""
            let plist: [String: Any] = ["Label": "com.local.meetings.macrecorder", "ProgramArguments": [exe],
                                        "RunAtLoad": true, "LimitLoadToSessionType": "Aqua"]
            try? FileManager.default.createDirectory(at: loginPlist.deletingLastPathComponent(), withIntermediateDirectories: true)
            (plist as NSDictionary).write(to: loginPlist, atomically: true)
        }
        refresh()
    }

    @objc func openPage() { if let u = URL(string: Uploader.shared.activeServer) { NSWorkspace.shared.open(u) } }
    @objc func openSettings() { NSWorkspace.shared.activateFileViewerSelecting([Config.file]) }

    @objc func quit() {
        if recorder != nil { stop("app closed") }
        NSApp.terminate(nil)
    }
}

let app = NSApplication.shared
let delegate = App()
app.delegate = delegate
app.setActivationPolicy(.accessory)
app.run()
