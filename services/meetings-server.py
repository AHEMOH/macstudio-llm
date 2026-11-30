#!/usr/bin/env python3
"""meetings-server — com.local.meetings (opt-in, INSTALL_MEETINGS=1).

Turns the 30-second WAV chunks that the capture agent drops into
$MEETINGS_DATA_DIR/spool into meeting transcripts. The capture agent
(com.local.meetings.capture = MeetingRecorder.app + start-meetings-capture.sh)
runs in the auto-login GUI session because only there macOS grants microphone
access; everything else lives here, in a normal LaunchDaemon.

  spool/<YYYYmmdd-HHMMSS>.wav --Parakeet STT (stt, :VOICESTT_PUBLIC_PORT)--> live text
  speech chunks of one meeting --ffmpeg concat + one final STT pass--> sessions/<id>/

A meeting ("session") starts with the first chunk that contains speech and ends
after MEETINGS_GAP_MIN minutes without speech, when the mic is unplugged, or via
the web page. Silent chunks are dropped, so idle hours cost no disk.

Web page + JSON API on MEETINGS_PORT (LAN, no auth — like the gateway):
  GET  /                       the page
  GET  /api/status             capture state, current meeting, settings
  GET  /api/sessions           meetings, newest first
  GET  /api/session/<id>       one meeting incl. its segments (wall-clock times)
  GET  /api/live?since=<i>     live segments of all meetings after index i
  GET  /files/<id>/<name>      transcript.txt | transcript.srt | audio.flac
  POST /api/pause {"paused": true|false}
  POST /api/language {"language": "en"|"de"|"ru"|"auto"}
  POST /api/end                end the current meeting now
  POST /api/session/<id>/delete

stdlib only — runs under macOS' /usr/bin/python3 (3.9).
"""
import array
import json
import math
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import uuid
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


def env_int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default


def env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


PORT = env_int("MEETINGS_PORT", 8765)
DATA = os.environ.get("MEETINGS_DATA_DIR") or "/Users/Shared/meetings"
DEFAULT_LANG = (os.environ.get("MEETINGS_LANGUAGE") or "en").strip().lower()
GAP_SEC = max(1, env_int("MEETINGS_GAP_MIN", 10)) * 60
RETENTION_DAYS = env_int("MEETINGS_AUDIO_RETENTION_DAYS", 30)
FINAL_PASS = os.environ.get("MEETINGS_FINAL_PASS", "1") == "1"
# Live text comes in two layers: a quick draft per chunk, then every REFINE_SEC of
# speech the pending chunks are transcribed again as ONE block (full context, no
# words cut at chunk borders) and replace their drafts. 0 = drafts only.
REFINE_SEC = env_int("MEETINGS_REFINE_SEC", 60)
# Speaker labels: FluidAudio's offline diarization (VBx, Neural Engine) over the
# meeting audio so far, re-run after every refine and once more at the end
# (measured: 9 min of audio in 6 s). Labels are "Speaker N" by first appearance.
DIARIZE_BIN = os.environ.get("MEETINGS_DIARIZE_BIN", "")
SPEAKERS = (os.environ.get("MEETINGS_SPEAKERS", "1") == "1"
            and bool(DIARIZE_BIN) and os.access(DIARIZE_BIN, os.X_OK))
DIARIZE_THRESHOLD = env_float("MEETINGS_DIARIZE_THRESHOLD", 0.6)
DIAR_LOCK = threading.Lock()
# Voice embeddings (from the diarizer) keep labels stable between live re-runs and
# let named voices be recognised in later meetings (VOICES = the local library).
KEEP_LABEL_SIM = env_float("MEETINGS_KEEP_LABEL_SIM", 0.5)
RECOGNIZE_SIM = env_float("MEETINGS_RECOGNIZE_SIM", 0.6)
VOICES = os.path.join(DATA, "voices.json")
MIN_DBFS = env_float("MEETINGS_MIN_DBFS", -60.0)
STT_URL = os.environ.get("MEETINGS_STT_URL") or (
    "http://127.0.0.1:%s/v1/audio/transcriptions" % (os.environ.get("VOICESTT_PUBLIC_PORT") or "5006"))
FFMPEG = "/opt/homebrew/bin/ffmpeg"

SPOOL = os.path.join(DATA, "spool")
FAILED = os.path.join(SPOOL, "failed")
SESSIONS = os.path.join(DATA, "sessions")
RUN = os.path.join(DATA, "run")
LIVE = os.path.join(DATA, "live.jsonl")
STATE_FILE = os.path.join(DATA, "state.json")

LANG_RE = re.compile(r"^(auto|[a-z]{2})$")
LANGS = ["en", "de", "ru", "auto"]
if LANG_RE.match(DEFAULT_LANG) and DEFAULT_LANG not in LANGS:
    LANGS.insert(0, DEFAULT_LANG)
if not LANG_RE.match(DEFAULT_LANG):
    DEFAULT_LANG = "en"
CHUNK_RE = re.compile(r"^(\d{8}-\d{6})\.wav$")
SID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")
FILES = {
    "transcript.txt": "text/plain; charset=utf-8",
    "transcript.srt": "application/x-subrip; charset=utf-8",
    "audio.flac": "audio/flac",
}
# Bracketed non-speech tags ("[Music]", "(laughs)") and punctuation-only output.
NOISE_RE = re.compile(r"^[\s.,\-–…!?]*$|^[\[(<*♪].*[\])>*♪]$")

LOCK = threading.RLock()
FINAL_SEM = threading.Semaphore(1)


class S:
    session = None      # meta dict of the open meeting
    end_cutoff = None   # epoch: chunks that started before this still belong to it
    end_reason = ""
    last_error = ""
    stt_retry_at = 0.0
    live_i = 0
    capture_prev = ""


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


# --- small file helpers -------------------------------------------------------

def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def append_jsonl(path, entries):
    with open(path, "a", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def read_jsonl(path):
    out = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def sdir(sid):
    return os.path.join(SESSIONS, sid)


def save_meta(meta):
    write_json(os.path.join(sdir(meta["id"]), "meta.json"), meta)


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


# --- settings shared with the capture agent ------------------------------------

def get_language():
    lang = (read_json(STATE_FILE, {}) or {}).get("language", DEFAULT_LANG)
    return lang if LANG_RE.match(str(lang)) else DEFAULT_LANG


def set_language(lang):
    st = read_json(STATE_FILE, {}) or {}
    st["language"] = lang
    write_json(STATE_FILE, st)
    with LOCK:
        if S.session:
            S.session["language"] = lang
            save_meta(S.session)


def is_paused():
    return os.path.exists(os.path.join(RUN, "paused"))


def set_paused(paused):
    p = os.path.join(RUN, "paused")
    if paused:
        open(p, "w").close()
    elif os.path.exists(p):
        os.remove(p)


def capture_status():
    """State line the capture loop rewrites every few seconds: '<epoch> <state> <detail>'."""
    try:
        parts = read_text(os.path.join(RUN, "capture")).split(" ", 2)
        ts, state = int(parts[0]), parts[1]
        detail = parts[2] if len(parts) > 2 else ""
    except (ValueError, IndexError):
        return {"state": "absent", "detail": "", "age": None}
    age = int(time.time() - ts)
    if age > 30 and state != "stopped":
        state = "stale"
    return {"state": state, "detail": detail, "age": age}


# --- audio / STT ------------------------------------------------------------

def wav_info(path):
    """(seconds, dBFS) of a 16-bit chunk. Falls back to the raw bytes if the
    header is off (an ffmpeg that was killed hard leaves the size fields at 0)."""
    rate, width, ch, data = 16000, 2, 1, b""
    try:
        with wave.open(path, "rb") as w:
            rate, width, ch = w.getframerate(), w.getsampwidth(), w.getnchannels()
            data = w.readframes(w.getnframes())
    except (wave.Error, EOFError, OSError):
        pass
    if not data:
        try:
            with open(path, "rb") as f:
                data = f.read()[44:]
            rate, width, ch = 16000, 2, 1
        except OSError:
            return 0.0, -120.0
    if width != 2 or len(data) < 4:
        return len(data) / float(max(1, rate * width * ch)), -120.0
    a = array.array("h")
    a.frombytes(data[: len(data) - len(data) % 2])
    secs = len(a) / float(rate * ch)
    step = max(1, len(a) // 48000)   # ~48k samples are plenty for a level estimate
    acc, cnt = 0, 0
    for i in range(0, len(a), step):
        v = a[i]
        acc += v * v
        cnt += 1
    rms = math.sqrt(acc / cnt) if cnt else 0.0
    return secs, (20 * math.log10(rms / 32768.0) if rms > 0 else -120.0)


def clean(text):
    t = " ".join((text or "").split())
    return "" if NOISE_RE.match(t) else t


class Transient(Exception):
    """STT unreachable/timeout — keep the audio and retry later."""


def stt(path, lang, timeout):
    """POST the file to the speech server (OpenAI shape) → [{start,end,text}]."""
    boundary = uuid.uuid4().hex
    fields = [("model", "whisper-1"), ("response_format", "verbose_json")]
    if lang and lang != "auto":
        fields.append(("language", lang))
    body = bytearray()
    for k, v in fields:
        body += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)).encode()
    body += ('--%s\r\nContent-Disposition: form-data; name="file"; filename="%s"\r\n'
             'Content-Type: application/octet-stream\r\n\r\n' % (boundary, os.path.basename(path))).encode()
    with open(path, "rb") as f:
        body += f.read()
    body += ("\r\n--%s--\r\n" % boundary).encode()
    req = Request(STT_URL, data=bytes(body),
                  headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except HTTPError as e:
        if 400 <= e.code < 500:
            raise ValueError("STT refused %s: HTTP %s %s" % (os.path.basename(path), e.code,
                                                             e.read()[:300].decode("utf-8", "replace")))
        raise Transient("STT HTTP %s" % e.code)
    except (URLError, socket.timeout, ConnectionError) as e:
        raise Transient("STT not reachable (%s)" % getattr(e, "reason", e))
    segs = []
    for s in d.get("segments") or []:
        t = clean(s.get("text", ""))
        if t:
            segs.append({"start": float(s.get("start") or 0), "end": float(s.get("end") or 0), "text": t})
    if not segs:
        t = clean(d.get("text", ""))
        if t:
            segs.append({"start": 0.0, "end": float(d.get("duration") or 0), "text": t})
    return segs


# --- meetings -----------------------------------------------------------------

def chunk_epoch(stamp):
    return time.mktime(time.strptime(stamp, "%Y%m%d-%H%M%S"))


def spool_chunks():
    out = []
    try:
        names = sorted(os.listdir(SPOOL))
    except OSError:
        return out
    for n in names:
        m = CHUNK_RE.match(n)
        if m:
            out.append((chunk_epoch(m.group(1)), n, os.path.join(SPOOL, n)))
    return out


def ready_chunks():
    """Chunks ffmpeg has finished writing. While the capture agent records, the
    newest file is the one being written — never touch it then. Otherwise a
    file counts as finished once it has not changed for 10 s."""
    now, out = time.time(), []
    chunks = spool_chunks()
    recording = capture_status()["state"] == "recording"
    for k, (ep, n, p) in enumerate(chunks):
        if recording and k == len(chunks) - 1:
            break
        try:
            if k < len(chunks) - 1 or now - os.path.getmtime(p) >= 10:
                out.append((ep, n, p))
        except OSError:
            pass
    return out


def first_words(text, n=12):
    w = text.split()
    return " ".join(w[:n]) + (" …" if len(w) > n else "")


def new_session(epoch, lang):
    sid = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(epoch))
    while os.path.exists(sdir(sid)):
        epoch += 1
        sid = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(epoch))
    os.makedirs(os.path.join(sdir(sid), "chunks"))
    meta = {"id": sid, "started": epoch, "ended": None, "last_speech": epoch, "audio_sec": 0.0,
            "language": lang, "status": "live", "final": False, "first_words": "", "chunks": []}
    S.session = meta
    save_meta(meta)
    log("meeting %s started" % sid)
    return meta


def end_session(reason):
    """Close the open meeting (caller holds LOCK) and finalize it in the background."""
    sess = S.session
    if not sess:
        return
    S.session = None
    sess["status"] = "finalizing"
    sess["ended"] = sess["last_speech"]
    sess["end_reason"] = reason
    save_meta(sess)
    log("meeting %s ended (%s), %.0f s speech" % (sess["id"], reason, sess["audio_sec"]))
    threading.Thread(target=finalize, args=(sess["id"],), daemon=True).start()


def request_end(reason):
    with LOCK:
        if not S.session:
            return False
        if S.end_cutoff is None:
            S.end_cutoff, S.end_reason = time.time(), reason
        if capture_status()["state"] == "recording":
            open(os.path.join(RUN, "rotate"), "w").close()   # close the chunk being recorded
        return True


def add_speech(epoch, name, path, secs, segs, lang):
    with LOCK:
        sess = S.session
        if sess and epoch - sess["last_speech"] > GAP_SEC:
            end_session("silence")
            sess = None
        if sess is None:
            sess = new_session(epoch, lang)
        d = sdir(sess["id"])
        os.replace(path, os.path.join(d, "chunks", name))
        off = sess["audio_sec"]
        cidx = len(sess["chunks"])
        sess["chunks"].append({"file": name, "wall": epoch, "off": round(off, 3), "dur": round(secs, 3)})
        sess["audio_sec"] = off + secs
        sess["last_speech"] = epoch + secs
        entries = []
        for s in segs:
            S.live_i += 1
            entries.append({"i": S.live_i, "session": sess["id"], "kind": "draft", "c": cidx,
                            "wall": round(epoch + s["start"], 2),
                            "start": round(off + s["start"], 2), "end": round(off + s["end"], 2),
                            "text": s["text"]})
        if not sess["first_words"]:
            sess["first_words"] = first_words(" ".join(e["text"] for e in entries))
        append_jsonl(os.path.join(d, "live.jsonl"), entries)
        append_jsonl(LIVE, entries)
        save_meta(sess)


def concat_wav(files, out):
    """Join same-format WAV chunks (16 kHz mono s16 from the capture agent)."""
    w_out = None
    try:
        for p in files:
            try:
                with wave.open(p, "rb") as w:
                    if w_out is None:
                        w_out = wave.open(out, "wb")
                        w_out.setparams(w.getparams())
                    w_out.writeframes(w.readframes(w.getnframes()))
            except (wave.Error, EOFError, OSError) as e:
                log("skipping unreadable chunk %s: %s" % (os.path.basename(p), e))
    finally:
        if w_out is not None:
            w_out.close()
    return w_out is not None


def maybe_refine(force=False):
    """Re-transcribe the not-yet-refined chunks of the open meeting as one block."""
    if REFINE_SEC <= 0:
        return
    with LOCK:
        sess = S.session
        if not sess:
            return
        first = sess.get("refined_upto", 0)
        pend = sess["chunks"][first:]
        if not pend or (not force and sum(c["dur"] for c in pend) < REFINE_SEC):
            return
        sid, last, off0, lang = sess["id"], len(sess["chunks"]), pend[0]["off"], sess.get("language")
        files = [os.path.join(sdir(sid), "chunks", c["file"]) for c in pend]
    tmp = os.path.join(sdir(sid), "block.wav")
    try:
        if not concat_wav(files, tmp):
            return
        segs = stt(tmp, lang or DEFAULT_LANG, timeout=300)
    except Transient as e:
        S.last_error = str(e)
        return
    except ValueError as e:
        log("refine failed, keeping the drafts: %s" % e)
        segs = []
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    with LOCK:
        meta = S.session
        if not meta or meta["id"] != sid:
            return   # meeting ended meanwhile — the final pass covers it
        entries = []
        for s in segs:
            S.live_i += 1
            st = off0 + s["start"]
            entries.append({"i": S.live_i, "session": sid, "kind": "refined", "block": [first, last],
                            "wall": round(audio_to_wall(meta, st), 2), "start": round(st, 2),
                            "end": round(off0 + s["end"], 2), "text": s["text"]})
        if entries:
            append_jsonl(os.path.join(sdir(sid), "live.jsonl"), entries)
            append_jsonl(LIVE, entries)
        meta["refined_upto"] = last
        save_meta(meta)
    if SPEAKERS:
        threading.Thread(target=diarize_live, args=(sid,), daemon=True).start()


def unit(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cosine(a, b):
    return sum(x * y for x, y in zip(a, b))   # both unit vectors


def load_turns(d):
    """speakers.json → (turns, centroids). Accepts the first format (a bare list)."""
    sp = read_json(os.path.join(d, "speakers.json"), None)
    if isinstance(sp, list):
        return sp, {}
    if isinstance(sp, dict):
        return sp.get("turns") or [], sp.get("centroids") or {}
    return [], {}


def diarize(audio, workdir):
    """→ {"turns": [[start, end, label], …], "centroids": {label: unit vector}} in the
    audio's own timeline. Labels are "Speaker N"; a voice that matches a label of the
    previous run of this meeting keeps it, new voices get the next free number."""
    raw = os.path.join(workdir, "diar.raw.json")
    r = subprocess.run([DIARIZE_BIN, "process", audio, "--mode", "offline",
                        "--threshold", str(DIARIZE_THRESHOLD), "--output", raw],
                       cwd=workdir, capture_output=True, text=True, timeout=3600)
    d = read_json(raw)
    if os.path.exists(raw):
        os.remove(raw)
    if r.returncode != 0 or not d:
        raise RuntimeError("diarization rc=%s: %s" % (r.returncode, (r.stderr or r.stdout).strip()[-300:]))
    segs = sorted((float(s["startTimeSeconds"]), float(s["endTimeSeconds"]), str(s["speakerId"]),
                   s.get("embedding") or []) for s in d.get("segments") or [])
    # duration-weighted centroid per raw speaker id, ids in order of first appearance
    order, acc = [], {}
    for a, b, spk, emb in segs:
        if spk not in acc:
            order.append(spk)
            acc[spk] = None
        if emb:
            w = max(0.1, b - a)
            acc[spk] = [w * x for x in emb] if acc[spk] is None else [p + w * x for p, x in zip(acc[spk], emb)]
    cents = {spk: unit(v) for spk, v in acc.items() if v}
    _old_turns, old = load_turns(workdir)
    label, used = {}, set()
    pairs = sorted(((cosine(cents[s], c), s, lbl) for s in cents for lbl, c in old.items()
                    if len(c) == len(cents[s])), reverse=True)
    for sim, s, lbl in pairs:
        if sim >= KEEP_LABEL_SIM and s not in label and lbl not in used:
            label[s] = lbl
            used.add(lbl)
    nums = [int(re.sub(r"\D", "", l) or 0) for l in list(old) + list(label.values())]
    nxt = max(nums + [0]) + 1
    for s in order:
        if s not in label:
            label[s] = "Speaker %d" % nxt
            nxt += 1
    turns = [[round(a, 2), round(b, 2), label[s]] for a, b, s, _e in segs]
    centroids = dict(old)   # keep voices that dropped out of this run
    centroids.update({label[s]: [round(x, 5) for x in c] for s, c in cents.items()})
    return {"turns": turns, "centroids": centroids}


# --- speaker names + voice library -------------------------------------------

def read_names(d):
    return read_json(os.path.join(d, "names.json"), {}) or {}


def recognize(d):
    """Suggest names for unnamed labels from the voice library (marked auto)."""
    lib = read_json(VOICES, {}) or {}
    if not lib:
        return
    _turns, cents = load_turns(d)
    names = read_names(d)
    taken = {v["name"] for v in names.values() if not v.get("auto")}
    pairs = sorted(((cosine(c, unit(v["centroid"])), lbl, nm) for lbl, c in cents.items()
                    for nm, v in lib.items() if len(v.get("centroid", [])) == len(c)), reverse=True)
    auto, done = {}, set()
    for sim, lbl, nm in pairs:
        if sim < RECOGNIZE_SIM:
            break
        if lbl in done or nm in taken or (lbl in names and not names[lbl].get("auto")):
            continue
        auto[lbl] = {"name": nm, "auto": True, "sim": round(sim, 3)}
        done.add(lbl)
        taken.add(nm)
    new = {k: v for k, v in names.items() if not v.get("auto")}
    new.update(auto)
    if new != names:
        write_json(os.path.join(d, "names.json"), new)


def set_speaker_name(sid, label, name):
    d = sdir(sid)
    with LOCK:
        names = read_names(d)
        if name:
            names[label] = {"name": name, "auto": False}
            _turns, cents = load_turns(d)
            c = cents.get(label)
            if c:   # teach the library this voice (running mean of unit vectors)
                lib = read_json(VOICES, {}) or {}
                v = lib.get(name)
                if v and len(v.get("centroid", [])) == len(c):
                    n = v.get("n", 1)
                    lib[name] = {"centroid": [round(x, 5) for x in unit([(p * n + q) for p, q in zip(v["centroid"], c)])],
                                 "n": n + 1}
                else:
                    lib[name] = {"centroid": c, "n": 1}
                write_json(VOICES, lib)
        else:
            names.pop(label, None)
        write_json(os.path.join(d, "names.json"), names)
        meta = read_json(os.path.join(d, "meta.json"))
    if meta and meta.get("status") == "done":
        write_transcripts(d, meta, final_segments(meta))


def display_name(names, label, mark_auto=True):
    if not label:
        return None
    v = names.get(label)
    if not v:
        return label
    return v["name"] + ("?" if v.get("auto") and mark_auto else "")


def diarize_live(sid):
    """Background: speaker turns over everything recorded so far in the open meeting."""
    if not DIAR_LOCK.acquire(False):
        return   # one already running; the next refine triggers again
    tmp = os.path.join(sdir(sid), "diar.wav")
    try:
        with LOCK:
            meta = S.session
            if not meta or meta["id"] != sid:
                return
            files = [os.path.join(sdir(sid), "chunks", c["file"]) for c in meta["chunks"]]
        if concat_wav(files, tmp):
            write_json(os.path.join(sdir(sid), "speakers.json"), diarize(tmp, sdir(sid)))
            recognize(sdir(sid))
    except Exception as e:
        log("live diarization of %s failed: %s" % (sid, e))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
        DIAR_LOCK.release()


def speaker_for(turns, a, b):
    """Speaker with the largest overlap with [a, b]; turns sorted by start."""
    best, best_ov = None, 0.0
    for s0, s1, name in turns:
        if s0 >= b:
            break
        ov = min(b, s1) - max(a, s0)
        if ov > best_ov:
            best, best_ov = name, ov
    return best


def merged_entries(meta):
    """Live text of a meeting: refined blocks, plus the drafts of chunks no block covers yet."""
    entries = read_jsonl(os.path.join(sdir(meta["id"]), "live.jsonl"))
    chunks = meta.get("chunks") or []

    def chunk_of(e):
        if "c" in e:
            return e["c"]
        for k, c in enumerate(chunks):   # entries written before drafts carried "c"
            if c["off"] - 0.01 <= e.get("start", 0) < c["off"] + c["dur"]:
                return k
        return -1

    covered = set()
    for e in entries:
        if e.get("kind") == "refined":
            covered.update(range(e["block"][0], e["block"][1]))
    out = []
    for e in entries:
        if e.get("kind") == "refined":
            out.append(dict(e, draft=False))
        elif chunk_of(e) not in covered:
            out.append(dict(e, draft=True))
    out.sort(key=lambda e: (e.get("start", 0), e.get("i", 0)))
    return out


def process_chunk(epoch, name, path):
    """Returns False when the STT is unreachable (stop and retry later)."""
    secs, dbfs = wav_info(path)
    if secs < 0.5 or dbfs < MIN_DBFS:
        os.remove(path)
        return True
    lang = get_language()
    try:
        segs = stt(path, lang, timeout=120)
    except Transient as e:
        S.last_error, S.stt_retry_at = str(e), time.time() + 30
        log("%s — retrying in 30 s" % e)
        return False
    except ValueError as e:
        os.makedirs(FAILED, exist_ok=True)
        os.replace(path, os.path.join(FAILED, name))
        S.last_error = str(e)
        log(e)
        return True
    S.last_error = ""
    if not segs:
        os.remove(path)
        return True
    add_speech(epoch, name, path, secs, segs, lang)
    return True


def audio_to_wall(meta, t):
    chunks = meta.get("chunks") or []
    for c in chunks:
        if c["off"] <= t < c["off"] + c["dur"]:
            return c["wall"] + (t - c["off"])
    if chunks:
        c = chunks[-1]
        return c["wall"] + (t - c["off"])
    return meta.get("started", 0) + t


def srt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def final_segments(meta):
    """Segments (audio time) a finished meeting's transcript files are built from."""
    if meta.get("final"):
        segs = read_json(os.path.join(sdir(meta["id"]), "transcript.json"), None)
        if segs:
            return segs
    return [{"start": e["start"], "end": e["end"], "text": e["text"]} for e in merged_entries(meta)]


def write_transcripts(d, meta, segs):
    turns, _c = load_turns(d)
    names = read_names(d)
    with open(os.path.join(d, "transcript.txt"), "w", encoding="utf-8") as f:
        f.write("Meeting %s\n\n" % time.strftime("%Y-%m-%d %H:%M", time.localtime(meta["started"])))
        for s in segs:
            spk = display_name(names, speaker_for(turns, s["start"], s["end"]), mark_auto=False)
            f.write("[%s] %s%s\n" % (time.strftime("%H:%M:%S", time.localtime(audio_to_wall(meta, s["start"]))),
                                     spk + ": " if spk else "", s["text"]))
    with open(os.path.join(d, "transcript.srt"), "w", encoding="utf-8") as f:
        for i, s in enumerate(segs, 1):
            spk = display_name(names, speaker_for(turns, s["start"], s["end"]), mark_auto=False)
            f.write("%d\n%s --> %s\n%s%s\n\n" % (i, srt_time(s["start"]), srt_time(max(s["end"], s["start"] + 0.5)),
                                                 spk + ": " if spk else "", s["text"]))


def finalize(sid):
    with FINAL_SEM:
        try:
            _finalize(sid)
        except Exception:
            log("finalize %s failed:\n%s" % (sid, traceback.format_exc()))


def _finalize(sid):
    d = sdir(sid)
    meta = read_json(os.path.join(d, "meta.json"))
    if not meta:
        return
    cdir = os.path.join(d, "chunks")
    files = [os.path.join(cdir, c["file"]) for c in meta.get("chunks", [])
             if os.path.exists(os.path.join(cdir, c["file"]))]
    flac = os.path.join(d, "audio.flac")
    if files and not os.path.exists(flac):
        lst = os.path.join(d, "concat.txt")
        with open(lst, "w") as f:
            for p in files:
                f.write("file '%s'\n" % p.replace("'", "'\\''"))
        tmp = os.path.join(d, "audio.tmp.flac")
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                            "-i", lst, "-c:a", "flac", tmp], capture_output=True, text=True)
        if r.returncode == 0:
            os.replace(tmp, flac)
        else:
            log("ffmpeg concat failed for %s: %s" % (sid, r.stderr.strip()[-300:]))
        os.remove(lst)
    segs = None
    if FINAL_PASS and os.path.exists(flac):
        try:
            segs = stt(flac, meta.get("language") or DEFAULT_LANG,
                       timeout=max(600, int(meta.get("audio_sec", 0))))
            if segs:
                write_json(os.path.join(d, "transcript.json"), segs)
        except Exception as e:
            log("final pass for %s failed, keeping the live text: %s" % (sid, e))
            segs = None
    meta["final"] = bool(segs)
    if SPEAKERS and os.path.exists(flac):
        try:
            with DIAR_LOCK:
                write_json(os.path.join(d, "speakers.json"), diarize(flac, d))
            recognize(d)
        except Exception as e:
            log("final diarization of %s failed, keeping the live speakers: %s" % (sid, e))
    if not segs:
        segs = [{"start": e["start"], "end": e["end"], "text": e["text"]} for e in merged_entries(meta)]
    write_transcripts(d, meta, segs)
    if os.path.exists(flac):
        shutil.rmtree(cdir, ignore_errors=True)
    meta["status"] = "done"
    if segs and not meta.get("first_words"):
        meta["first_words"] = first_words(" ".join(s["text"] for s in segs))
    save_meta(meta)
    log("meeting %s finalized (%s)" % (sid, "final pass" if meta["final"] else "live text"))


def session_segments(meta):
    d = sdir(meta["id"])
    turns, _c = load_turns(d)
    names = read_names(d)

    def seg(wall, text, draft, a, b):
        lbl = speaker_for(turns, a, b)
        return {"wall": wall, "text": text, "draft": draft, "label": lbl, "speaker": display_name(names, lbl),
                "auto": bool(lbl and names.get(lbl, {}).get("auto"))}

    if meta.get("status") == "done" and meta.get("final"):
        segs = read_json(os.path.join(d, "transcript.json"), None)
        if segs:
            return [seg(round(audio_to_wall(meta, s["start"]), 2), s["text"], False, s["start"], s["end"])
                    for s in segs]
    return [seg(e["wall"], e["text"], e["draft"], e["start"], e["end"]) for e in merged_entries(meta)]


def list_sessions():
    out = []
    try:
        names = os.listdir(SESSIONS)
    except OSError:
        return out
    with LOCK:
        live = dict(S.session) if S.session else None
    for n in names:
        if not SID_RE.match(n):
            continue
        meta = live if live and live["id"] == n else read_json(os.path.join(sdir(n), "meta.json"))
        if not meta:
            continue
        out.append({k: meta.get(k) for k in ("id", "started", "ended", "audio_sec", "status", "final",
                                             "first_words", "language")})
    out.sort(key=lambda m: m["started"] or 0, reverse=True)
    return out


# --- background loops -------------------------------------------------------

def worker_tick():
    cap = capture_status()["state"]
    with LOCK:
        if S.capture_prev == "recording" and cap == "no-mic":
            request_end("mic unplugged")
        S.capture_prev = cap
    if time.time() >= S.stt_retry_at:
        chunks = ready_chunks()
        if chunks:
            ep, n, p = chunks[0]
            ok = process_chunk(ep, n, p)
            if ok:
                maybe_refine()
            return ok
    with LOCK:
        sess = S.session
        if S.end_cutoff is not None:
            if not any(ep < S.end_cutoff for ep, _n, _p in spool_chunks()):
                if sess and sess["started"] < S.end_cutoff:
                    end_session(S.end_reason)
                S.end_cutoff = None
        elif sess and time.time() - sess["last_speech"] > GAP_SEC:
            end_session("silence")
    return False


def worker_loop():
    while True:
        try:
            busy = worker_tick()
        except Exception:
            log("worker error:\n%s" % traceback.format_exc())
            busy = False
        time.sleep(0.3 if busy else 2)


def housekeeping_loop():
    while True:
        try:
            if RETENTION_DAYS > 0:
                cutoff = time.time() - RETENTION_DAYS * 86400
                for m in list_sessions():
                    flac = os.path.join(sdir(m["id"]), "audio.flac")
                    if m["status"] == "done" and (m["ended"] or m["started"] or 0) < cutoff and os.path.exists(flac):
                        os.remove(flac)
                        log("audio of %s removed (older than %d days)" % (m["id"], RETENTION_DAYS))
            for p in [os.path.join(FAILED, n) for n in (os.listdir(FAILED) if os.path.isdir(FAILED) else [])]:
                if time.time() - os.path.getmtime(p) > 7 * 86400:
                    os.remove(p)
            if os.path.exists(LIVE) and os.path.getsize(LIVE) > 5 * 1024 * 1024:
                with open(LIVE, encoding="utf-8") as f:
                    keep = f.readlines()[-5000:]
                with open(LIVE + ".tmp", "w", encoding="utf-8") as f:
                    f.writelines(keep)
                os.replace(LIVE + ".tmp", LIVE)
        except Exception:
            log("housekeeping error:\n%s" % traceback.format_exc())
        time.sleep(3600)


def recover():
    """After a restart: resume a meeting that is still within the gap, finalize the rest."""
    for m in read_jsonl(LIVE)[-1:]:
        S.live_i = int(m.get("i", 0))
    resume = None
    for m in sorted(list_sessions(), key=lambda m: m["started"] or 0):
        meta = read_json(os.path.join(sdir(m["id"]), "meta.json"))
        if not meta or meta.get("status") == "done":
            continue
        if meta.get("status") == "live" and time.time() - meta.get("last_speech", 0) <= GAP_SEC:
            if resume:
                S.session = resume
                end_session("superseded")
            resume = meta
        else:
            S.session = meta
            end_session("restart")
    S.session = resume
    if resume:
        log("resuming meeting %s" % resume["id"])


# --- web ----------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Meetings</title>
<style>
:root{--bg:#f6f6f4;--panel:#fff;--text:#1c1c1a;--muted:#6d6d68;--line:#e2e2dd;--accent:#2b63d9;--rec:#d03b3b;--warn:#b7791f}
@media (prefers-color-scheme:dark){:root{--bg:#151514;--panel:#1e1e1c;--text:#ebebe8;--muted:#9b9b95;--line:#32322e;--accent:#7ea6ff;--rec:#ff6b6b;--warn:#e0b04a}}
*{box-sizing:border-box}
html,body{height:100%}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;display:flex;flex-direction:column}
header{display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px;padding:10px 16px;background:var(--panel);border-bottom:1px solid var(--line)}
.st{display:flex;align-items:center;gap:8px;font-weight:600}
.dot{width:10px;height:10px;border-radius:50%;background:var(--muted);flex:none}
.dot.rec{background:var(--rec);animation:blink 1.6s ease-in-out infinite}
.dot.warn{background:var(--warn)}
@keyframes blink{50%{opacity:.3}}
.sub{color:var(--muted);font-size:13px}
.grow{flex:1}
button,select{font:inherit;font-size:14px;padding:5px 12px;border:1px solid var(--line);border-radius:7px;background:var(--panel);color:var(--text);cursor:pointer}
button:hover,select:hover{border-color:var(--accent)}
#msg{width:100%;font-size:13px;color:var(--warn)}
#msg:empty{display:none}
main{flex:1;display:grid;grid-template-columns:260px 1fr;min-height:0}
nav{border-right:1px solid var(--line);overflow-y:auto}
nav a{display:block;padding:9px 16px;border-bottom:1px solid var(--line);color:inherit;text-decoration:none}
nav a.on{background:var(--panel);box-shadow:inset 3px 0 0 var(--accent)}
nav .d{font-weight:600;font-size:14px}
nav .m{color:var(--muted);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
section{overflow-y:auto;padding:14px 24px 40px}
.meta{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;color:var(--muted);font-size:13px;margin-bottom:10px}
.meta a{color:var(--accent);text-decoration:none}
.meta button{font-size:12.5px;padding:2px 9px}
.ln{display:grid;grid-template-columns:70px 1fr;gap:10px;padding:3px 0}
.ln .t{color:var(--muted);font-size:12.5px;font-variant-numeric:tabular-nums;padding-top:2px}
.ln.draft .x{color:var(--muted);font-style:italic}
.sp{display:block;font-weight:600;font-size:13px;margin-top:8px;cursor:pointer;width:max-content}
.sp:hover{text-decoration:underline}
.sp1{color:#2b63d9}.sp2{color:#c0392b}.sp3{color:#2e8b57}.sp4{color:#8e44ad}.sp5{color:#d35400}.sp6{color:#16a085}
@media (prefers-color-scheme:dark){.sp1{color:#7ea6ff}.sp2{color:#ff7b6b}.sp3{color:#5cc98b}.sp4{color:#c39bff}.sp5{color:#ffad60}.sp6{color:#4fd1c5}}
.empty{color:var(--muted);text-align:center;padding:48px 16px}
@media (max-width:720px){main{grid-template-columns:1fr;grid-template-rows:auto 1fr}nav{max-height:30vh;border-right:0;border-bottom:1px solid var(--line)}section{padding:12px 16px 32px}}
</style></head><body>
<header>
 <div class="st"><span id="dot" class="dot"></span><span id="stxt">…</span></div>
 <span id="sess" class="sub"></span>
 <span class="grow"></span>
 <select id="lang" title="Transcription language"></select>
 <button id="pause"></button>
 <button id="end" hidden>End meeting</button>
 <div id="msg"></div>
</header>
<main><nav id="list"></nav><section id="view"></section></main>
<script>
const $=s=>document.querySelector(s);
let st=null,cur=location.hash.slice(1)||null,viewKey='';
const pad=n=>String(n).padStart(2,'0');
const clock=ts=>{const d=new Date(ts*1000);return pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds())};
const hm=ts=>clock(ts).slice(0,5);
const day=ts=>new Date(ts*1000).toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'short'});
const dur=s=>{s=Math.round(s||0);const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return h?h+' h '+m+' min':m?m+' min':s+' s'};
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
async function api(p,body){const o=body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};const r=await fetch(p,o);if(!r.ok)throw new Error(await r.text());return r.json()}
const CAP={recording:['Recording','rec'],'no-mic':['Microphone not connected',''],paused:['Paused',''],'no-permission':['No microphone permission','warn'],error:['Recording error','warn'],stale:['Capture agent not running','warn'],absent:['Capture agent not running','warn'],stopped:['Capture agent stopped','warn']};
const FILE_LABEL={'transcript.txt':'Text','transcript.srt':'SRT','audio.flac':'Audio'};
async function status(){
  try{st=await api('/api/status')}catch(e){$('#stxt').textContent='Server not reachable';$('#dot').className='dot warn';return false}
  const c=CAP[st.capture.state]||[st.capture.state,''];
  $('#stxt').textContent=c[0];$('#dot').className='dot '+c[1];
  const s=st.session;
  $('#sess').textContent=s?'Meeting since '+hm(s.started)+' · '+dur(s.audio_sec)+' speech':'';
  $('#pause').textContent=st.paused?'Resume':'Pause';
  $('#end').hidden=!s;
  const L=$('#lang');
  if(!L.options.length)for(const l of st.languages){const o=el('option',null,l==='auto'?'Auto':l.toUpperCase());o.value=l;L.append(o)}
  if(document.activeElement!==L)L.value=st.language;
  const m=[];
  if(st.capture.state==='no-permission')m.push('Allow the microphone for MeetingRecorder on the Mac screen (VNC), or in System Settings › Privacy & Security › Microphone.');
  if(st.error)m.push(st.error);
  if(st.backlog>3)m.push(st.backlog+' audio chunks waiting for transcription.');
  $('#msg').textContent=m.join('  ');
  return true;
}
async function list(){
  const ss=await api('/api/sessions');
  if(!cur&&ss.length)cur=ss[0].id;
  const nav=$('#list');nav.textContent='';
  if(!ss.length)nav.append(el('div','empty','No meetings yet'));
  for(const s of ss){
    const a=el('a');a.href='#'+s.id;if(s.id===cur)a.className='on';
    a.append(el('div','d',day(s.started)+', '+hm(s.started)+(s.status==='live'?'  ● live':s.status==='finalizing'?'  …':'')));
    a.append(el('div','m',dur(s.audio_sec)+(s.first_words?' · '+s.first_words:'')));
    nav.append(a);
  }
}
async function view(){
  const v=$('#view');
  if(!cur){v.textContent='';v.append(el('div','empty','Meetings appear here as soon as someone speaks.'));viewKey='';return}
  let d;try{d=await api('/api/session/'+cur)}catch(e){v.textContent='';v.append(el('div','empty','Meeting not found'));viewKey='';return}
  const key=cur+'|'+d.meta.status+'|'+JSON.stringify(d.segments).length+'|'+d.segments.filter(s=>s.draft).length;
  if(key===viewKey)return;viewKey=key;
  const bottom=v.scrollHeight-v.scrollTop-v.clientHeight<80;
  v.textContent='';
  const m=el('div','meta');
  m.append(el('span',null,day(d.meta.started)+', '+hm(d.meta.started)+(d.meta.ended?'–'+hm(d.meta.ended):'')));
  m.append(el('span',null,dur(d.meta.audio_sec)+' speech'));
  m.append(el('span',null,d.meta.status==='live'?'live':d.meta.status==='finalizing'?'finishing…':''));
  for(const f of d.files){const a=el('a',null,FILE_LABEL[f]||f);a.href='/files/'+cur+'/'+f;m.append(a)}
  if(d.meta.status==='done'){const b=el('button',null,'Delete');b.onclick=async()=>{if(!confirm('Delete this meeting (text and audio)?'))return;await api('/api/session/'+cur+'/delete',{});cur=null;viewKey='';history.replaceState(null,'',location.pathname);tick()};m.append(b)}
  v.append(m);
  if(!d.segments.length)v.append(el('div','empty','No text yet'));
  let prev=null;
  for(const s of d.segments){
    const r=el('div',s.draft?'ln draft':'ln'),x=el('span','x');
    if(s.label&&s.label!==prev){
      const n=parseInt(s.label.replace(/\D/g,''))||1,b=el('span','sp sp'+(((n-1)%6)+1),s.speaker);
      b.title=s.auto?'Recognised voice — click to confirm or correct':'Click to name this speaker';
      b.onclick=()=>nameSpeaker(s.label,s.auto?s.speaker.replace(/\?$/,''):(s.speaker===s.label?'':s.speaker));
      x.append(b);
    }
    if(s.label)prev=s.label;
    x.append(document.createTextNode(s.text));
    r.append(el('span','t',clock(s.wall)),x);v.append(r)
  }
  if(d.meta.status==='live'&&bottom)v.scrollTop=v.scrollHeight;
}
async function nameSpeaker(label,current){
  const n=prompt('Name for '+label+' (whole meeting; empty = back to "'+label+'"):',current);
  if(n===null)return;
  await api('/api/session/'+cur+'/speaker',{label:label,name:n});viewKey='';tick();
}
async function tick(){if(await status()){await list();await view()}}
$('#pause').onclick=async()=>{await api('/api/pause',{paused:!st.paused});tick()};
$('#end').onclick=async()=>{if(confirm('End the current meeting now?')){await api('/api/end',{});tick()}};
$('#lang').onchange=async e=>{await api('/api/language',{language:e.target.value});tick()};
window.onhashchange=()=>{cur=location.hash.slice(1)||null;viewKey='';tick()};
tick();setInterval(tick,4000);
</script></body></html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "meetings"

    def log_message(self, fmt, *args):   # quiet; errors are logged where they happen
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path.rstrip("/") or "/"
        try:
            if p == "/":
                return self.send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if p == "/api/status":
                return self.send(200, self.status())
            if p == "/api/sessions":
                return self.send(200, list_sessions())
            if p == "/api/live":
                try:
                    since = int((parse_qs(u.query).get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                return self.send(200, [e for e in read_jsonl(LIVE) if e.get("i", 0) > since][-500:])
            m = re.match(r"^/api/session/([0-9_-]+)$", p)
            if m and SID_RE.match(m.group(1)):
                return self.session_detail(m.group(1))
            m = re.match(r"^/files/([0-9_-]+)/([a-z.]+)$", p)
            if m and SID_RE.match(m.group(1)) and m.group(2) in FILES:
                return self.file(m.group(1), m.group(2))
            self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        p = urlparse(self.path).path.rstrip("/")
        # JSON-only: a cross-site page cannot send this without a CORS preflight we never answer.
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self.send(415, {"error": "application/json required"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if n else {}
        except ValueError:
            return self.send(400, {"error": "bad json"})
        if p == "/api/pause":
            set_paused(bool(body.get("paused")))
            return self.send(200, {"paused": is_paused()})
        if p == "/api/language":
            lang = str(body.get("language", "")).lower()
            if not LANG_RE.match(lang):
                return self.send(400, {"error": "language must be a two-letter code or auto"})
            set_language(lang)
            return self.send(200, {"language": lang})
        if p == "/api/end":
            return self.send(200, {"ending": request_end("ended on the web page")})
        m = re.match(r"^/api/session/([0-9_-]+)/speaker$", p)
        if m and SID_RE.match(m.group(1)):
            label = str(body.get("label", ""))
            name = " ".join(str(body.get("name", "")).split())[:60]
            if not re.match(r"^Speaker \d{1,3}$", label):
                return self.send(400, {"error": "label must be 'Speaker N'"})
            if not os.path.isdir(sdir(m.group(1))):
                return self.send(404, {"error": "not found"})
            set_speaker_name(m.group(1), label, name)
            return self.send(200, {"label": label, "name": name})
        m = re.match(r"^/api/session/([0-9_-]+)/delete$", p)
        if m and SID_RE.match(m.group(1)):
            sid = m.group(1)
            meta = read_json(os.path.join(sdir(sid), "meta.json"))
            if not meta:
                return self.send(404, {"error": "not found"})
            if meta.get("status") != "done":
                return self.send(409, {"error": "meeting is still running"})
            shutil.rmtree(sdir(sid), ignore_errors=True)
            log("meeting %s deleted" % sid)
            return self.send(200, {"deleted": sid})
        self.send(404, {"error": "not found"})

    def status(self):
        with LOCK:
            sess = S.session
            cur = ({"id": sess["id"], "started": sess["started"], "audio_sec": sess["audio_sec"],
                    "last_speech": sess["last_speech"]} if sess else None)
            err = S.last_error
        return {"capture": capture_status(), "mic_access": read_text(os.path.join(RUN, "mic_access")) or "unknown",
                "paused": is_paused(), "language": get_language(), "languages": LANGS, "session": cur,
                "backlog": len(spool_chunks()), "error": err, "gap_min": GAP_SEC // 60}

    def session_detail(self, sid):
        with LOCK:
            meta = dict(S.session) if S.session and S.session["id"] == sid else None
        meta = meta or read_json(os.path.join(sdir(sid), "meta.json"))
        if not meta:
            return self.send(404, {"error": "not found"})
        files = [f for f in FILES if os.path.exists(os.path.join(sdir(sid), f))]
        public = {k: meta.get(k) for k in ("id", "started", "ended", "audio_sec", "status", "final", "language")}
        self.send(200, {"meta": public, "segments": session_segments(meta), "files": files})

    def file(self, sid, name):
        path = os.path.join(sdir(sid), name)
        if not os.path.isfile(path):
            return self.send(404, {"error": "not found"})
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header("Content-Type", FILES[name])
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", 'attachment; filename="meeting_%s_%s"' % (sid, name))
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1 << 16)


def main():
    os.umask(0o002)   # spool/run are shared with the capture agent's user (group staff)
    for d in (SPOOL, SESSIONS, RUN):
        os.makedirs(d, exist_ok=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    recover()
    threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=housekeeping_loop, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    log("meetings-server on :%d, data %s, STT %s, language %s" % (PORT, DATA, STT_URL, get_language()))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
