// VoiceTodo — EventKit bridge of the voice to-do service (LaunchAgent
// com.local.voicetodo.bridge in the auto-login session, see setup.sh
// ensure_voicetodo_bridge).
//
// Apple Reminders are only reachable through EventKit, and macOS grants
// Reminders access (TCC) only to an app in a GUI session whose user is signed
// in to iCloud — here the auto-login account. This tiny ad-hoc signed app asks
// for "full access to reminders" once and then serves a minimal JSON API on
// 127.0.0.1:VOICETODO_BRIDGE_PORT. All logic (LLM, ranking, voice answers)
// lives in services/voicetodo.py (LaunchDaemon com.local.voicetodo), which can
// be changed without a rebuild — a rebuild changes the ad-hoc signature and
// macOS asks for the permission again (setup.sh only rebuilds on a source change).
//
// API (loopback only, JSON in and out):
//   GET  /health                       access, change counter, reminder lists
//   GET  /reminders?list=<name>        open reminders of one list
//   GET  /reminder?id=<id>             one reminder (also when completed)
//   POST /reminders/create             {list, title, notes?, priority?, due?}
//   POST /reminders/update             {id, title?, notes?, priority?, due?, completed?}
//   POST /reminders/delete             {id}
//   POST /lists/create                 {name, source: "icloud"|"local"}
//   POST /refresh                      ask EventKit to sync its sources now
//   GET  /events?from=&to=[&calendars=a,b]  calendar events of the days from…to (inclusive,
//                                      YYYY-MM-DD), read only; needs the Calendars permission
// due = {"date": "YYYY-MM-DD", "time": "HH:MM"?} or null (= remove).
//
// With VOICETODO_LISTEN=1 the app also holds the microphone permission and runs the
// living-room listener (wrappers/start-voicetodo-listener.sh → voicetodo-listener.py) as
// its child, restarting it when it exits — the child's ffmpeg inherits the grant, same
// mechanism as MeetingRecorder.app. The answer goes to run/mic_access.
import AVFoundation
import EventKit
import Foundation
import Network

let env = ProcessInfo.processInfo.environment
let dataDir = env["VOICETODO_DATA_DIR"] ?? "/Users/Shared/voicetodo"
let port = UInt16(env["VOICETODO_BRIDGE_PORT"] ?? "") ?? 18766
let accessFile = dataDir + "/run/reminders_access"
let micFile = dataDir + "/run/mic_access"
let calFile = dataDir + "/run/calendar_access"
let listen = env["VOICETODO_LISTEN"] == "1"
let listenerScript = env["VOICETODO_LISTENER_SCRIPT"] ?? "/usr/local/libexec/start-voicetodo-listener.sh"

setvbuf(stdout, nil, _IOLBF, 0)

func log(_ s: String) {
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    print("\(f.string(from: Date())) bridge: \(s)")
}

let store = EKEventStore()
let work = DispatchQueue(label: "voicetodo.bridge")   // every EventKit call runs here, serially
let seqLock = NSLock()
var changeSeq = 0                                       // bumped on every EKEventStoreChanged

func accessStatus() -> String {
    switch EKEventStore.authorizationStatus(for: .reminder) {
    case .fullAccess: return "granted"
    case .writeOnly: return "write-only"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "undetermined"
    @unknown default: return "unknown"
    }
}

func calStatus() -> String {
    switch EKEventStore.authorizationStatus(for: .event) {
    case .fullAccess: return "granted"
    case .writeOnly: return "write-only"
    case .denied: return "denied"
    case .restricted: return "restricted"
    case .notDetermined: return "undetermined"
    @unknown default: return "unknown"
    }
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
var lastMic = ""
var lastCal = ""
func writeStatus() {
    try? FileManager.default.createDirectory(atPath: dataDir + "/run", withIntermediateDirectories: true)
    let s = accessStatus()
    if s != lastWritten {
        try? s.write(toFile: accessFile, atomically: true, encoding: .utf8)
        lastWritten = s
        log("reminders permission: \(s)")
    }
    let cs = calStatus()
    if cs != lastCal {
        try? cs.write(toFile: calFile, atomically: true, encoding: .utf8)
        lastCal = cs
        log("calendar permission: \(cs)")
    }
    if listen {
        let m = micStatus()
        if m != lastMic {
            try? m.write(toFile: micFile, atomically: true, encoding: .utf8)
            lastMic = m
            log("microphone permission: \(m)")
        }
    }
}

// --- living-room listener (child process) -------------------------------------------

var child: Process?
var childFails = 0
func startListener() {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/bin/bash")
    p.arguments = [listenerScript]
    p.terminationHandler = { proc in
        log("listener exited with status \(proc.terminationStatus)")
        DispatchQueue.main.async {
            child = nil
            childFails += 1
            let delay = Double(min(60, 5 * childFails))
            DispatchQueue.main.asyncAfter(deadline: .now() + delay) { startListener() }
        }
    }
    do {
        try p.run()
        child = p
        log("listener started, pid \(p.processIdentifier)")
        DispatchQueue.main.asyncAfter(deadline: .now() + 120) { if child === p { childFails = 0 } }
    } catch {
        log("cannot start \(listenerScript): \(error)")
    }
}

// --- EventKit helpers ---------------------------------------------------------

let iso: ISO8601DateFormatter = {
    let f = ISO8601DateFormatter()
    f.formatOptions = [.withInternetDateTime]
    return f
}()

func isoDate(_ d: Date?) -> Any { d.map { iso.string(from: $0) } ?? NSNull() }

func norm(_ s: String) -> String { s.precomposedStringWithCanonicalMapping }

func listJSON(_ c: EKCalendar) -> [String: Any] {
    ["title": c.title, "id": c.calendarIdentifier, "source": c.source?.title ?? "",
     "editable": c.allowsContentModifications]
}

func findList(_ name: String) -> EKCalendar? {
    let want = norm(name)
    return store.calendars(for: .reminder).first { norm($0.title) == want }
}

func fetch(_ pred: NSPredicate) -> [EKReminder] {
    let sem = DispatchSemaphore(value: 0)
    var out: [EKReminder] = []
    store.fetchReminders(matching: pred) { r in
        out = r ?? []
        sem.signal()
    }
    _ = sem.wait(timeout: .now() + 30)
    return out
}

func dueJSON(_ c: DateComponents?) -> Any {
    guard let c = c, let y = c.year, let m = c.month, let d = c.day else { return NSNull() }
    var o: [String: Any] = ["date": String(format: "%04d-%02d-%02d", y, m, d)]
    if let h = c.hour, let mi = c.minute { o["time"] = String(format: "%02d:%02d", h, mi) }
    return o
}

func itemJSON(_ r: EKReminder) -> [String: Any] {
    ["id": r.calendarItemIdentifier,
     "ext": r.calendarItemExternalIdentifier ?? "",
     "list": r.calendar?.title ?? "",
     "title": r.title ?? "",
     "notes": r.notes ?? "",
     "priority": r.priority,
     "due": dueJSON(r.dueDateComponents),
     "alarms": r.alarms?.count ?? 0,
     "created": isoDate(r.creationDate),
     "modified": isoDate(r.lastModifiedDate),
     "completed": r.isCompleted]
}

/// Sets the due date from {"date", "time"?}; NSNull removes it. Timed reminders also get
/// an alarm at that time (what "remind me at 9" means); all-day ones stay floating.
func applyDue(_ r: EKReminder, _ v: Any?) {
    guard let v = v else { return }
    if v is NSNull {
        r.dueDateComponents = nil
        return
    }
    guard let o = v as? [String: Any], let ds = o["date"] as? String else { return }
    let p = ds.split(separator: "-").compactMap { Int($0) }
    guard p.count == 3 else { return }
    var c = DateComponents()
    c.calendar = Calendar.current
    c.year = p[0]; c.month = p[1]; c.day = p[2]
    if let ts = o["time"] as? String {
        let t = ts.split(separator: ":").compactMap { Int($0) }
        if t.count == 2 {
            c.hour = t[0]; c.minute = t[1]
            c.timeZone = TimeZone.current
        }
    }
    r.dueDateComponents = c
    // A new time moves the alert with it: absolute alarms are replaced, relative ones
    // ("1 hour before") set by hand stay.
    if c.hour != nil, let when = Calendar.current.date(from: c) {
        for a in r.alarms ?? [] where a.absoluteDate != nil { r.removeAlarm(a) }
        r.addAlarm(EKAlarm(absoluteDate: when))
    }
}

func reminder(_ id: String) -> EKReminder? { store.calendarItem(withIdentifier: id) as? EKReminder }

let localTime: DateFormatter = {
    let f = DateFormatter()
    f.locale = Locale(identifier: "en_US_POSIX")
    f.dateFormat = "yyyy-MM-dd HH:mm"
    return f
}()

func day(_ s: String?) -> Date? {
    guard let p = s?.split(separator: "-").compactMap({ Int($0) }), p.count == 3 else { return nil }
    return Calendar.current.date(from: DateComponents(year: p[0], month: p[1], day: p[2]))
}

func calendarTypeName(_ c: EKCalendar) -> String {
    switch c.type {
    case .birthday: return "birthday"
    case .subscription: return "subscription"
    case .calDAV: return "caldav"
    case .exchange: return "exchange"
    case .local: return "local"
    @unknown default: return "other"
    }
}

func eventJSON(_ e: EKEvent) -> [String: Any] {
    ["title": e.title ?? "",
     "start": localTime.string(from: e.startDate),
     "end": localTime.string(from: e.endDate),
     "all_day": e.isAllDay,
     "calendar": e.calendar?.title ?? "",
     "location": e.location ?? ""]
}

// --- routes -------------------------------------------------------------------

struct Req {
    let method: String
    let path: String
    let query: [String: String]
    let body: [String: Any]
}

func route(_ q: Req) -> (Int, Any) {
    if q.method == "GET" && q.path == "/health" {
        seqLock.lock(); let s = changeSeq; seqLock.unlock()
        var o: [String: Any] = ["ok": true, "access": accessStatus(), "seq": s]
        if accessStatus() == "granted" { o["lists"] = store.calendars(for: .reminder).map(listJSON) }
        o["calendar_access"] = calStatus()
        if calStatus() == "granted" {
            o["calendars"] = store.calendars(for: .event).map {
                ["title": $0.title, "source": $0.source?.title ?? "", "type": calendarTypeName($0)]
            }
        }
        return (200, o)
    }
    if q.method == "GET" && q.path == "/events" {
        guard calStatus() == "granted" else {
            return (503, ["error": "no calendar permission (\(calStatus())) — click Allow on the Mac screen"])
        }
        guard let from = day(q.query["from"]), let toDay = day(q.query["to"] ?? q.query["from"]),
              let to = Calendar.current.date(byAdding: .day, value: 1, to: toDay), to > from else {
            return (400, ["error": "from/to must be YYYY-MM-DD"])
        }
        var cals = store.calendars(for: .event)
        if let want = q.query["calendars"], !want.isEmpty {
            let names = Set(want.split(separator: ",").map { norm(String($0).trimmingCharacters(in: .whitespaces)) })
            cals = cals.filter { names.contains(norm($0.title)) }
        }
        if cals.isEmpty { return (200, ["events": []]) }
        let evs = store.events(matching: store.predicateForEvents(withStart: from, end: to, calendars: cals))
            .sorted { $0.startDate < $1.startDate }
        return (200, ["events": evs.map(eventJSON)])
    }
    guard accessStatus() == "granted" else {
        return (503, ["error": "no reminders permission (\(accessStatus())) — click Allow on the Mac screen"])
    }
    switch (q.method, q.path) {
    case ("GET", "/reminders"):
        let name = q.query["list"] ?? ""
        guard let cal = findList(name) else {
            return (404, ["error": "list not found", "list": name,
                          "lists": store.calendars(for: .reminder).map { $0.title }])
        }
        let pred = store.predicateForIncompleteReminders(withDueDateStarting: nil, ending: nil, calendars: [cal])
        return (200, ["list": listJSON(cal), "items": fetch(pred).map(itemJSON)])

    case ("GET", "/reminder"):
        guard let r = reminder(q.query["id"] ?? "") else { return (404, ["error": "no such reminder"]) }
        return (200, itemJSON(r))

    case ("POST", "/reminders/create"):
        guard let cal = findList(q.body["list"] as? String ?? "") else { return (404, ["error": "list not found"]) }
        let title = (q.body["title"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !title.isEmpty else { return (400, ["error": "empty title"]) }
        let r = EKReminder(eventStore: store)
        r.calendar = cal
        r.title = title
        if let n = q.body["notes"] as? String, !n.isEmpty { r.notes = n }
        if let p = q.body["priority"] as? Int { r.priority = p }
        applyDue(r, q.body["due"])
        do { try store.save(r, commit: true) } catch { return (500, ["error": "save failed: \(error)"]) }
        return (200, itemJSON(r))

    case ("POST", "/reminders/update"):
        guard let r = reminder(q.body["id"] as? String ?? "") else { return (404, ["error": "no such reminder"]) }
        if let t = q.body["title"] as? String, !t.isEmpty { r.title = t }
        if let n = q.body["notes"] as? String { r.notes = n.isEmpty ? nil : n }
        if let p = q.body["priority"] as? Int { r.priority = p }
        if q.body.keys.contains("due") { applyDue(r, q.body["due"]) }
        if let c = q.body["completed"] as? Bool { r.isCompleted = c }
        do { try store.save(r, commit: true) } catch { return (500, ["error": "save failed: \(error)"]) }
        return (200, itemJSON(r))

    case ("POST", "/reminders/delete"):
        guard let r = reminder(q.body["id"] as? String ?? "") else { return (404, ["error": "no such reminder"]) }
        do { try store.remove(r, commit: true) } catch { return (500, ["error": "remove failed: \(error)"]) }
        return (200, ["ok": true])

    case ("POST", "/lists/create"):
        let name = (q.body["name"] as? String ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty else { return (400, ["error": "empty name"]) }
        if let c = findList(name) { return (200, listJSON(c)) }
        let wantLocal = (q.body["source"] as? String) == "local"
        let src = store.sources.first { s in
            wantLocal ? s.sourceType == .local : (s.sourceType == .calDAV && s.title.lowercased().contains("icloud"))
        }
        guard let source = src else { return (409, ["error": wantLocal ? "no local source" : "no iCloud source — Reminders not enabled in iCloud?"]) }
        let cal = EKCalendar(for: .reminder, eventStore: store)
        cal.title = name
        cal.source = source
        do { try store.saveCalendar(cal, commit: true) } catch { return (500, ["error": "create failed: \(error)"]) }
        return (200, listJSON(cal))

    case ("POST", "/refresh"):
        store.refreshSourcesIfNecessary()
        return (200, ["ok": true])

    default:
        return (404, ["error": "unknown route \(q.method) \(q.path)"])
    }
}

// --- minimal HTTP/1.1 server (one request per connection) ----------------------

func parse(_ buf: Data) -> Req? {
    guard let end = buf.range(of: Data("\r\n\r\n".utf8)) else { return nil }
    let head = String(decoding: buf[buf.startIndex..<end.lowerBound], as: UTF8.self)
    var lines = head.components(separatedBy: "\r\n")
    let first = lines.removeFirst().split(separator: " ")
    guard first.count >= 2 else { return nil }
    var length = 0
    for l in lines {
        let kv = l.split(separator: ":", maxSplits: 1)
        if kv.count == 2, kv[0].trimmingCharacters(in: .whitespaces).lowercased() == "content-length" {
            length = Int(kv[1].trimmingCharacters(in: .whitespaces)) ?? 0
        }
    }
    let bodyStart = end.upperBound
    guard buf.count - (bodyStart - buf.startIndex) >= length else { return nil }
    let bodyData = buf[bodyStart..<(bodyStart + length)]
    let body = (try? JSONSerialization.jsonObject(with: bodyData)) as? [String: Any] ?? [:]
    let comps = URLComponents(string: String(first[1]))
    var query: [String: String] = [:]
    for item in comps?.queryItems ?? [] { query[item.name] = item.value ?? "" }
    return Req(method: String(first[0]), path: comps?.path ?? String(first[1]), query: query, body: body)
}

func respond(_ c: NWConnection, _ status: Int, _ obj: Any) {
    let data = (try? JSONSerialization.data(withJSONObject: obj, options: [])) ?? Data("{}".utf8)
    let reason = [200: "OK", 400: "Bad Request", 404: "Not Found", 409: "Conflict",
                  500: "Internal Server Error", 503: "Service Unavailable"][status] ?? "Error"
    var out = Data("HTTP/1.1 \(status) \(reason)\r\nContent-Type: application/json; charset=utf-8\r\nContent-Length: \(data.count)\r\nConnection: close\r\n\r\n".utf8)
    out.append(data)
    c.send(content: out, completion: .contentProcessed { _ in c.cancel() })
}

func serve(_ c: NWConnection) {
    c.start(queue: .global())
    var buf = Data()
    func readMore() {
        c.receive(minimumIncompleteLength: 1, maximumLength: 65536) { data, _, done, err in
            if let d = data { buf.append(d) }
            if let req = parse(buf) {
                work.async {
                    let (st, obj) = route(req)
                    respond(c, st, obj)
                }
                return
            }
            if done || err != nil || buf.count > 1_000_000 {
                c.cancel()
                return
            }
            readMore()
        }
    }
    readMore()
}

// --- start ----------------------------------------------------------------------

signal(SIGTERM, SIG_IGN)
let term = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
term.setEventHandler {
    log("SIGTERM, exiting")
    if let c = child, c.isRunning {
        c.terminationHandler = nil
        c.terminate()
        c.waitUntilExit()
    }
    exit(0)
}
term.resume()

NotificationCenter.default.addObserver(forName: .EKEventStoreChanged, object: store, queue: nil) { _ in
    seqLock.lock(); changeSeq += 1; seqLock.unlock()
}

writeStatus()
if EKEventStore.authorizationStatus(for: .reminder) == .notDetermined {
    log("asking for reminders access — confirm the prompt on the Mac screen")
    store.requestFullAccessToReminders { ok, err in
        log("access request answered: \(ok)\(err.map { " (\($0))" } ?? "")")
        DispatchQueue.main.async { writeStatus() }
    }
}
if EKEventStore.authorizationStatus(for: .event) == .notDetermined {
    log("asking for calendar access — confirm the prompt on the Mac screen")
    store.requestFullAccessToEvents { ok, err in
        log("calendar access request answered: \(ok)\(err.map { " (\($0))" } ?? "")")
        DispatchQueue.main.async { writeStatus() }
    }
}
if listen {
    if AVCaptureDevice.authorizationStatus(for: .audio) == .notDetermined {
        log("asking for microphone access — confirm the prompt on the Mac screen")
        AVCaptureDevice.requestAccess(for: .audio) { ok in
            log("microphone access request answered: \(ok)")
            DispatchQueue.main.async { writeStatus() }
        }
    }
    startListener()   // waits on its own until run/mic_access says "granted"
}

let params = NWParameters.tcp
params.allowLocalEndpointReuse = true
params.requiredLocalEndpoint = NWEndpoint.hostPort(host: .ipv4(.loopback), port: NWEndpoint.Port(rawValue: port)!)
let listener: NWListener
do {
    listener = try NWListener(using: params)
} catch {
    log("cannot listen on 127.0.0.1:\(port): \(error)")
    exit(1)
}
listener.newConnectionHandler = { serve($0) }
listener.stateUpdateHandler = { st in
    switch st {
    case .ready: log("listening on 127.0.0.1:\(port)")
    case .failed(let e):
        log("listener failed: \(e)")
        exit(1)   // KeepAlive: launchd restarts the agent
    default: break
    }
}
listener.start(queue: .global())

// Re-check the permission (a later toggle in System Settings is picked up without a
// restart) and nudge EventKit to sync with iCloud now and then.
var ticks = 0
let timer = DispatchSource.makeTimerSource(queue: .main)
timer.schedule(deadline: .now() + 5, repeating: 5)
timer.setEventHandler {
    writeStatus()
    ticks += 1
    if ticks % 60 == 0 && accessStatus() == "granted" { work.async { store.refreshSourcesIfNecessary() } }
}
timer.resume()

dispatchMain()
