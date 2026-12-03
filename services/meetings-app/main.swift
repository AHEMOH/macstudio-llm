// MeetingRecorder — launcher of com.local.meetings.capture (LaunchAgent in the
// auto-login session, see setup.sh ensure_meetings_capture).
//
// macOS only grants microphone access (TCC) to a process that can show the
// permission prompt, i.e. one in a GUI session, and attributes it to the
// "responsible" app. This tiny signed app bundle is that app: it asks for the
// permission once, records the answer in $MEETINGS_DATA_DIR/run/mic_access and
// runs start-meetings-capture.sh as its child, so ffmpeg inherits the grant.
// All recording logic lives in that script (editable without a rebuild).
//
// A rebuild changes the ad-hoc signature and macOS asks for the permission
// again — setup.sh only rebuilds when this source or Info.plist changes.
import AVFoundation
import Foundation

let env = ProcessInfo.processInfo.environment
let dataDir = env["MEETINGS_DATA_DIR"] ?? "/Users/Shared/meetings"
let script = env["MEETINGS_CAPTURE_SCRIPT"] ?? "/usr/local/libexec/start-meetings-capture.sh"
let statusFile = dataDir + "/run/mic_access"

setvbuf(stdout, nil, _IOLBF, 0)

func log(_ s: String) {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    print("\(f.string(from: Date())) launcher: \(s)")
}

func micStatus() -> String {
    switch AVCaptureDevice.authorizationStatus(for: .audio) {
    case .authorized: return "granted"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "undetermined"
    @unknown default: return "unknown"
    }
}

var lastWritten = ""
func writeStatus() {
    let s = micStatus()
    if s == lastWritten { return }
    try? FileManager.default.createDirectory(atPath: dataDir + "/run", withIntermediateDirectories: true)
    try? s.write(toFile: statusFile, atomically: true, encoding: .utf8)
    lastWritten = s
    log("microphone permission: \(s)")
}

let child = Process()
child.executableURL = URL(fileURLWithPath: "/bin/bash")
child.arguments = [script]
child.terminationHandler = { p in
    log("capture script exited with status \(p.terminationStatus)")
    exit(1)  // KeepAlive: launchd restarts the whole agent
}

signal(SIGTERM, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
term.setEventHandler {
    log("SIGTERM, stopping capture")
    child.terminationHandler = nil
    if child.isRunning {
        child.terminate()
        child.waitUntilExit()
    }
    exit(0)
}
term.resume()

writeStatus()
if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
    log("asking for microphone access — confirm the prompt on the Mac screen")
    AVCaptureDevice.requestAccess(for: .audio) { ok in
        log("access request answered: \(ok)")
        DispatchQueue.main.async { writeStatus() }
    }
}

do {
    try child.run()
    log("capture script started, pid \(child.processIdentifier)")
} catch {
    log("cannot start \(script): \(error)")
    exit(1)
}

// The capture script waits for "granted"; re-check so a later toggle in System
// Settings is picked up without a restart.
let timer = DispatchSource.makeTimerSource(queue: .main)
timer.schedule(deadline: .now() + 5, repeating: 5)
timer.setEventHandler { writeStatus() }
timer.resume()

dispatchMain()
