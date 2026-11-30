#!/usr/bin/env python3
"""meetings-server — com.local.meetings (opt-in, INSTALL_MEETINGS=1).

Turns the WAV chunks the capture agent drops into $MEETINGS_DATA_DIR/spool into
meeting transcripts. The capture agent (com.local.meetings.capture =
MeetingRecorder.app + start-meetings-capture.sh) runs in the auto-login GUI session
because only there macOS grants microphone access; everything else lives here, in a
normal LaunchDaemon.

Text pipeline of a meeting:
  chunk (MEETINGS_CHUNK_SEC) --stt--> draft line (grey on the page)
  >= MEETINGS_REFINE_SEC of speech, closed at a pause --stt as ONE block--> refined lines.
      They replace the drafts and ARE the meeting's text (no words cut at chunk borders).
  refined lines --LLM (MEETINGS_AI_MODEL via the local gateway)--> corrected text
      (changed words marked, original kept) + translation (MEETINGS_TRANSLATE)
  whole meeting --diarizer--> speaker labels (nameable, recognised in later meetings)
  every MEETINGS_SUMMARY_MIN + at the end --LLM--> summary in English + translation
      language, and a check of the user's own goals/questions ("agenda"): discussed?
A meeting starts with the first chunk containing speech and ends after
MEETINGS_GAP_MIN minutes without speech, when the mic is unplugged, or via the page.
Silent chunks are dropped. Everything stays on the Mac (stt + diarizer on the ANE,
the LLM through the local gateway).

Web page + JSON API on MEETINGS_PORT (LAN, no auth — like the gateway):
  GET  /                                    the page
  GET  /api/status                          capture state, current meeting, settings
  GET  /api/sessions                        meetings, newest first
  GET  /api/session/<id>                    one meeting: segments, summary, memo, agenda
  GET  /api/session/<id>/clip?start=&end=   WAV of that stretch (audio seconds) — listen back
  GET  /api/live?since=<i>                  raw live lines of all meetings after index i
  GET  /api/next                            goals/notes prepared for the next meeting
  GET  /files/<id>/<name>                   transcript.txt | transcript.<lang>.txt |
                                            transcript.srt | summary.md | audio.flac
  POST /api/pause {"paused": bool} · /api/language {"language": "en"} · /api/end
  POST /api/next {"memo": "...", "agenda": "..."}
  POST /api/session/<id>/notes {"memo": "...", "agenda": "..."}
  POST /api/session/<id>/speaker {"label": "Speaker 2", "name": "..."}
  POST /api/session/<id>/summarize · /retranscribe {"language": "de"} · /delete

stdlib only — runs under macOS' /usr/bin/python3 (3.9).
"""
import array
import difflib
import io
import itertools
import json
import math
import os
import queue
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
MIN_DBFS = env_float("MEETINGS_MIN_DBFS", -60.0)
STT_URL = os.environ.get("MEETINGS_STT_URL") or (
    "http://127.0.0.1:%s/v1/audio/transcriptions" % (os.environ.get("VOICESTT_PUBLIC_PORT") or "5006"))
FFMPEG = "/opt/homebrew/bin/ffmpeg"
# Refined blocks: at least REFINE_SEC of speech, closed at a chunk border that falls
# into a pause (>= PAUSE_SEC of silence at the end of the chunk), at the latest at
# 2 x REFINE_SEC. 0 = drafts only (then the final pass provides the text).
REFINE_SEC = env_int("MEETINGS_REFINE_SEC", 60)
PAUSE_SEC = 0.6
# Re-transcribe the whole meeting in one piece at the end. Off by default: the refined
# blocks already end in pauses, and a new text would discard corrections/translations.
FINAL_PASS = os.environ.get("MEETINGS_FINAL_PASS", "0") == "1"
# Speaker labels: FluidAudio's offline diarization (VBx, Neural Engine), re-run over the
# meeting so far after every refine and once more at the end.
DIARIZE_BIN = os.environ.get("MEETINGS_DIARIZE_BIN", "")
SPEAKERS = (os.environ.get("MEETINGS_SPEAKERS", "1") == "1"
            and bool(DIARIZE_BIN) and os.access(DIARIZE_BIN, os.X_OK))
DIARIZE_THRESHOLD = env_float("MEETINGS_DIARIZE_THRESHOLD", 0.6)
KEEP_LABEL_SIM = env_float("MEETINGS_KEEP_LABEL_SIM", 0.5)
RECOGNIZE_SIM = env_float("MEETINGS_RECOGNIZE_SIM", 0.6)
# AI layer: corrections, translation, summary — the local LLM gateway (LiteLLM).
AI_ON = os.environ.get("MEETINGS_AI", "1") == "1"
AI_URL = os.environ.get("MEETINGS_AI_URL") or (
    "http://127.0.0.1:%s/v1/chat/completions" % (os.environ.get("LITELLM_PORT") or "11434"))
AI_MODEL = os.environ.get("MEETINGS_AI_MODEL") or "main-fast"
AI_CONTEXT = (os.environ.get("MEETINGS_AI_CONTEXT") or "").strip() or "a work meeting"
TRANSLATE = (os.environ.get("MEETINGS_TRANSLATE") or "").strip().lower()
SUMMARY_MIN = max(1, env_int("MEETINGS_SUMMARY_MIN", 5))
AI_BATCH = 10

SPOOL = os.path.join(DATA, "spool")
FAILED = os.path.join(SPOOL, "failed")
SESSIONS = os.path.join(DATA, "sessions")
RUN = os.path.join(DATA, "run")
LIVE = os.path.join(DATA, "live.jsonl")
STATE_FILE = os.path.join(DATA, "state.json")
VOICES = os.path.join(DATA, "voices.json")
NEXT = os.path.join(DATA, "next.json")

LANG_RE = re.compile(r"^(auto|[a-z]{2})$")
if not LANG_RE.match(DEFAULT_LANG):
    DEFAULT_LANG = "en"
if not re.match(r"^[a-z]{2}$", TRANSLATE) or TRANSLATE == "en":
    TRANSLATE = ""
LANGS = ["en", "de", "ru", "auto"]
if DEFAULT_LANG not in LANGS:
    LANGS.insert(0, DEFAULT_LANG)
LANG_NAMES = {"en": "English", "de": "German", "ru": "Russian", "uk": "Ukrainian", "fr": "French",
              "es": "Spanish", "it": "Italian", "pl": "Polish", "nl": "Dutch", "pt": "Portuguese"}
CHUNK_RE = re.compile(r"^(\d{8}-\d{6})\.wav$")
SID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")
FILES = {"transcript.txt": "text/plain; charset=utf-8",
         "transcript.srt": "application/x-subrip; charset=utf-8",
         "summary.md": "text/markdown; charset=utf-8",
         "audio.flac": "audio/flac"}
if TRANSLATE:
    FILES["transcript.%s.txt" % TRANSLATE] = "text/plain; charset=utf-8"
NOISE_RE = re.compile(r"^[\s.,\-–…!?]*$|^[\[(<*♪].*[\])>*♪]$")
SUMMARY_KEYS = ("goals", "decisions", "open_questions", "action_items", "notes")

LOCK = threading.RLock()
FINAL_SEM = threading.Semaphore(1)
DIAR_LOCK = threading.Lock()
AI_Q = queue.PriorityQueue()
AI_SEQ = itertools.count()
AI_PENDING = set()


class S:
    session = None      # meta dict of the open meeting
    end_cutoff = None   # epoch: chunks that started before this still belong to it
    end_reason = ""
    last_error = ""
    ai_error = ""
    stt_retry_at = 0.0
    live_i = 0
    capture_prev = ""
    last_summary_enq = 0.0
    summary_mark = {}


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
    tmp = "%s.tmp%d.%d" % (path, os.getpid(), threading.get_ident())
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


def read_text(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def write_text(path, text):
    tmp = "%s.tmp%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, path)


def sdir(sid):
    return os.path.join(SESSIONS, sid)


def save_meta(meta):
    write_json(os.path.join(sdir(meta["id"]), "meta.json"), meta)


def load_meta(sid):
    """The open meeting from memory (a copy), any other from disk."""
    with LOCK:
        if S.session and S.session["id"] == sid:
            return json.loads(json.dumps(S.session))
    return read_json(os.path.join(sdir(sid), "meta.json"))


def read_notes(d):
    return {"memo": read_text(os.path.join(d, "memo.txt")), "agenda": read_text(os.path.join(d, "agenda.txt"))}


def write_notes(d, memo, agenda):
    write_text(os.path.join(d, "memo.txt"), memo[:20000])
    write_text(os.path.join(d, "agenda.txt"), agenda[:20000])


def agenda_items(text):
    return [l.strip(" -•*\t") for l in text.splitlines() if l.strip(" -•*\t")][:30]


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


def clean(text):
    t = " ".join((text or "").split())
    return "" if NOISE_RE.match(t) else t


class Transient(Exception):
    """A local service (stt / LLM) is unreachable — keep the work and retry later."""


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


# --- meetings: chunks, drafts, refined blocks ------------------------------------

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
    nxt = read_json(NEXT, {}) or {}
    if nxt.get("memo") or nxt.get("agenda"):   # goals/notes prepared for "the next meeting"
        write_notes(sdir(sid), nxt.get("memo", ""), nxt.get("agenda", ""))
        write_json(NEXT, {"memo": "", "agenda": ""})
    meta = {"id": sid, "started": epoch, "ended": None, "last_speech": epoch, "audio_sec": 0.0,
            "language": lang, "status": "live", "final": False, "first_words": "", "chunks": [],
            "refined_upto": 0, "text_rev": 0}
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


def write_entries(sid, entries):
    """Number live lines and append them (caller holds LOCK)."""
    for e in entries:
        S.live_i += 1
        e["i"] = S.live_i
    if entries:
        append_jsonl(os.path.join(sdir(sid), "live.jsonl"), entries)
        append_jsonl(LIVE, entries)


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
        tail = max(0.0, secs - max(s["end"] for s in segs))   # trailing silence → block border
        sess["chunks"].append({"file": name, "wall": epoch, "off": round(off, 3), "dur": round(secs, 3),
                               "tail": round(tail, 2)})
        sess["audio_sec"] = off + secs
        sess["last_speech"] = epoch + secs
        entries = [{"session": sess["id"], "kind": "draft", "c": cidx, "wall": round(epoch + s["start"], 2),
                    "start": round(off + s["start"], 2), "end": round(off + s["end"], 2), "text": s["text"]}
                   for s in segs]
        if not sess["first_words"]:
            sess["first_words"] = first_words(" ".join(e["text"] for e in entries))
        write_entries(sess["id"], entries)
        save_meta(sess)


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


def stt_entries(meta, audio, off0, block, rev, lang, timeout):
    """Transcribe audio that starts at audio-second off0 as refined lines (not yet numbered)."""
    return [{"session": meta["id"], "kind": "refined", "block": block, "rev": rev,
             "wall": round(audio_to_wall(meta, off0 + s["start"]), 2),
             "start": round(off0 + s["start"], 2), "end": round(off0 + s["end"], 2), "text": s["text"]}
            for s in stt(audio, lang, timeout)]


def refine_range(meta, first, last):
    """Chunks [first, last) as one block. Raises Transient; [] if the STT refused it."""
    files = [os.path.join(sdir(meta["id"]), "chunks", c["file"]) for c in meta["chunks"][first:last]]
    tmp = os.path.join(sdir(meta["id"]), "block-%d.wav" % first)
    try:
        if not concat_wav(files, tmp):
            return []
        return stt_entries(meta, tmp, meta["chunks"][first]["off"], [first, last], meta.get("text_rev", 0),
                           meta.get("language") or DEFAULT_LANG, timeout=300)
    except ValueError as e:
        log("refine failed, keeping the drafts: %s" % e)
        return []
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def maybe_refine():
    if REFINE_SEC <= 0:
        return
    with LOCK:
        sess = S.session
        if not sess:
            return
        first = sess.get("refined_upto", 0)
        pend = sess["chunks"][first:]
        if not pend:
            return
        dur = sum(c["dur"] for c in pend)
        if dur < REFINE_SEC or (pend[-1].get("tail", 1.0) < PAUSE_SEC and dur < 2 * REFINE_SEC):
            return   # not enough yet, or the last chunk ends mid-speech: wait for a pause
        meta, last = json.loads(json.dumps(sess)), len(sess["chunks"])
    try:
        entries = refine_range(meta, first, last)
    except Transient as e:
        S.last_error = str(e)
        return
    with LOCK:
        cur = S.session
        if not cur or cur["id"] != meta["id"]:
            return   # meeting ended meanwhile — finalize refines the rest
        write_entries(cur["id"], entries)
        cur["refined_upto"] = last
        save_meta(cur)
    ai_enqueue("lines", meta["id"])
    if SPEAKERS:
        threading.Thread(target=diarize_live, args=(meta["id"],), daemon=True).start()


def merged_entries(meta):
    """The meeting's text: refined lines of the current text revision, plus the drafts
    of chunks no refined block covers yet. Sorted by audio time."""
    entries = read_jsonl(os.path.join(sdir(meta["id"]), "live.jsonl"))
    chunks = meta.get("chunks") or []
    rev = meta.get("text_rev", 0)

    def chunk_of(e):
        if "c" in e:
            return e["c"]
        for k, c in enumerate(chunks):   # lines written before drafts carried "c"
            if c["off"] - 0.01 <= e.get("start", 0) < c["off"] + c["dur"]:
                return k
        return -1

    covered = set()
    for e in entries:
        if e.get("kind") == "refined" and e.get("rev", 0) == rev:
            covered.update(range(e["block"][0], e["block"][1]))
    out = []
    for e in entries:
        if e.get("kind") == "refined":
            if e.get("rev", 0) == rev:
                out.append(dict(e, draft=False))
        elif chunk_of(e) not in covered:
            out.append(dict(e, draft=True))
    out.sort(key=lambda e: (e.get("start", 0), e.get("i", 0)))
    return out


# --- speakers ------------------------------------------------------------------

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
    order, acc = [], {}
    for a, b, spk, emb in segs:   # duration-weighted centroid per raw speaker id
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
                    lib[name] = {"centroid": [round(x, 5) for x in unit([p * n + q for p, q in zip(v["centroid"], c)])],
                                 "n": n + 1}
                else:
                    lib[name] = {"centroid": c, "n": 1}
                write_json(VOICES, lib)
        else:
            names.pop(label, None)
        write_json(os.path.join(d, "names.json"), names)
    meta = load_meta(sid)
    if meta and meta.get("status") == "done":
        write_transcripts(d, meta)


def display_name(names, label, mark_auto=True):
    if not label:
        return None
    v = names.get(label)
    if not v:
        return label
    return v["name"] + ("?" if v.get("auto") and mark_auto else "")


# --- AI: corrections, translation, summary ------------------------------------------

def norm_word(w):
    return re.sub(r"[^\w]", "", w.lower())


def fix_ok(orig, fixed):
    """Reject a 'correction' that rewrote the line instead of fixing words."""
    a, b = [norm_word(w) for w in orig.split()], [norm_word(w) for w in fixed.split()]
    return bool(b) and difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() >= 0.6


def diff_parts(orig, fixed):
    """[[text, original-or-None], …] — word changes only (case/punctuation ignored)."""
    a, b = orig.split(), fixed.split()
    sm = difflib.SequenceMatcher(None, [norm_word(w) for w in a], [norm_word(w) for w in b], autojunk=False)
    parts = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            parts.append([" ".join(b[j1:j2]), None])
        elif op == "delete":
            parts.append(["", " ".join(a[i1:i2])])
        else:
            parts.append([" ".join(b[j1:j2]), " ".join(a[i1:i2])])
    return parts


def ai_map(d):
    return {r["i"]: r for r in read_jsonl(os.path.join(d, "ai.jsonl")) if "i" in r}


def llm(messages, max_tokens, temperature, timeout=900):
    body = {"model": AI_MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": temperature,
            "response_format": {"type": "json_object"}}
    req = Request(AI_URL, data=json.dumps(body).encode("utf-8"),
                  headers={"Content-Type": "application/json", "Authorization": "Bearer sk-local"})
    try:
        with urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except HTTPError as e:
        msg = e.read()[:300].decode("utf-8", "replace")
        if e.code >= 500 or e.code == 429:
            raise Transient("LLM HTTP %s %s" % (e.code, msg))
        raise ValueError("LLM HTTP %s: %s" % (e.code, msg))
    except (URLError, socket.timeout, ConnectionError) as e:
        raise Transient("LLM not reachable (%s)" % getattr(e, "reason", e))
    txt = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
    txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", txt)
    a, b = txt.find("{"), txt.rfind("}")
    if a < 0 or b < a:
        raise ValueError("LLM reply without JSON: %r" % txt[:200])
    return json.loads(txt[a:b + 1])


def notes_block(notes):
    out = ""
    if notes.get("agenda"):
        out += "The participants' goals and questions for this meeting:\n%s\n\n" % notes["agenda"]
    if notes.get("memo"):
        out += "The participants' notes (context, names, vocabulary):\n%s\n\n" % notes["memo"]
    return out


def ai_fix_translate(group, prev_txt, notes):
    tl = LANG_NAMES.get(TRANSLATE, TRANSLATE)
    sys_p = ("You correct automatic speech recognition (ASR) output of %s. For every numbered line return "
             "'fixed': the same line with ONLY clear recognition errors corrected — misheard technical or "
             "medical terms, names, numbers, units, wrong homophones, broken words. Do not paraphrase, do not "
             "shorten, do not reorder, keep filler words and the speaker's own grammar. If nothing is clearly "
             "wrong, return the line unchanged." % AI_CONTEXT)
    if TRANSLATE:
        sys_p += (" Also return 'tr': a faithful %s translation of the fixed line, with correct %s technical "
                  "and medical terminology; keep drug names, abbreviations and numbers." % (tl, tl))
    sys_p += ' Answer with JSON only: {"lines": [{"n": 1, "fixed": "..."%s}]}' % (', "tr": "..."' if TRANSLATE else "")
    user = notes_block(notes)
    if prev_txt:
        user += "Preceding lines (context only, do not return them):\n%s\n\n" % prev_txt
    user += "Lines:\n" + "\n".join("%d. %s" % (n, e["text"]) for n, e in enumerate(group, 1))
    res = llm([{"role": "system", "content": sys_p}, {"role": "user", "content": user}],
              max_tokens=300 + 160 * len(group) * (2 if TRANSLATE else 1), temperature=0.1)
    by_n = {}
    for x in res.get("lines") or []:
        try:
            by_n[int(x.get("n"))] = x
        except (TypeError, ValueError, AttributeError):
            pass
    recs = []
    for n, e in enumerate(group, 1):
        x = by_n.get(n, {})
        fixed = " ".join(str(x.get("fixed") or "").split())
        ok = bool(fixed) and fix_ok(e["text"], fixed)
        recs.append({"i": e["i"], "fixed": fixed if ok else e["text"], "rejected": bool(fixed) and not ok,
                     "tr": " ".join(str(x.get("tr") or "").split()) or None})
    return recs


def ai_lines(sid):
    meta = load_meta(sid)
    if not meta:
        return
    d = sdir(sid)
    done = ai_map(d)
    ents = [e for e in merged_entries(meta) if not e["draft"]]
    pos = {e["i"]: k for k, e in enumerate(ents)}
    todo = [e for e in ents if e["i"] not in done]
    if not todo:
        return
    notes = read_notes(d)
    for k in range(0, len(todo), AI_BATCH):
        group = todo[k:k + AI_BATCH]
        p = pos[group[0]["i"]]
        prev = "\n".join((done.get(e["i"]) or {}).get("fixed") or e["text"] for e in ents[max(0, p - 6):p])
        recs = ai_fix_translate(group, prev, notes)
        if not os.path.isdir(d):
            return   # deleted meanwhile
        append_jsonl(os.path.join(d, "ai.jsonl"), recs)
        done.update({r["i"]: r for r in recs})
    meta = load_meta(sid)
    if meta and meta.get("status") == "done":
        write_transcripts(d, meta)


def _str_list(v):
    return [" ".join(str(x).split()) for x in (v if isinstance(v, list) else []) if str(x).strip()][:20]


def ai_summary(sid, final):
    meta = load_meta(sid)
    if not meta:
        return
    d = sdir(sid)
    segs = session_segments(meta)
    if not segs:
        return
    text = "\n".join("[%s] %s%s" % (time.strftime("%H:%M", time.localtime(s["wall"])),
                                    (s["speaker_plain"] + ": ") if s["speaker_plain"] else "", s["text"])
                     for s in segs)
    if len(text) > 150000:
        text = "…\n" + text[-150000:]
    notes = read_notes(d)
    agenda = agenda_items(notes["agenda"])
    langs = ["en"] + ([TRANSLATE] if TRANSLATE else [])
    one = ('{"summary": "3-6 sentences", "goals": [], "decisions": [], "open_questions": [], '
           '"action_items": [], "notes": []}')
    fmt = "{" + ", ".join('"%s": %s' % (l, one) for l in langs)
    if agenda:
        fmt += (', "agenda": [{"n": 1, "status": "discussed | partly | open", "time": "HH:MM or empty", '
                + ", ".join('"answer_%s": "..."' % l for l in langs) + "}]")
    fmt += "}"
    sys_p = ("You write the minutes of %s. Use only what the transcript and the participants' notes say — "
             "never invent facts, numbers, names or results. The transcript comes from speech recognition and "
             "may contain errors; speaker names may be placeholders like 'Speaker 2'." % AI_CONTEXT)
    user = notes_block(dict(notes, agenda=""))
    if agenda:
        user += ("The participants' own goals and questions — check each against the transcript:\n%s\n\n"
                 % "\n".join("%d. %s" % (n, a) for n, a in enumerate(agenda, 1)))
    user += "Transcript%s:\n%s\n\n" % ("" if final else " so far (the meeting is still running)", text)
    user += ("Write the minutes in %s%s. Lists hold short items and may be empty; 'goals' are the goals the "
             "meeting itself names. "
             % (" and ".join(LANG_NAMES.get(l, l) for l in langs),
                " — the %s part is a faithful translation of the English part" % LANG_NAMES.get(TRANSLATE, TRANSLATE)
                if TRANSLATE else ""))
    if agenda:
        user += ("For each numbered goal/question: status 'discussed' (clearly covered), 'partly' or 'open' "
                 "(not covered%s); time = when it was mainly discussed; answer = what was said or decided about "
                 "it, one or two sentences (empty if open). " % ("" if final else " yet"))
    user += "Answer with JSON only, in this format:\n" + fmt
    res = llm([{"role": "system", "content": sys_p}, {"role": "user", "content": user}],
              max_tokens=1800 * len(langs) + 200 * len(agenda), temperature=0.3, timeout=1500)
    out = {"updated": time.time(), "final": final, "langs": langs, "agenda": []}
    for l in langs:
        p = res.get(l) if isinstance(res.get(l), dict) else {}
        out[l] = {"summary": " ".join(str(p.get("summary") or "").split())}
        for k in SUMMARY_KEYS:
            out[l][k] = _str_list(p.get(k))
    by_n = {}
    for x in res.get("agenda") or []:
        try:
            by_n[int(x.get("n"))] = x
        except (TypeError, ValueError, AttributeError):
            pass
    for n, item in enumerate(agenda, 1):
        x = by_n.get(n, {})
        status = str(x.get("status") or "open").strip().lower()
        a = {"item": item, "status": status if status in ("discussed", "partly", "open") else "open",
             "time": str(x.get("time") or "").strip()[:5]}
        for l in langs:
            a["answer_" + l] = " ".join(str(x.get("answer_" + l) or "").split())
        out["agenda"].append(a)
    if not os.path.isdir(d):
        return
    write_json(os.path.join(d, "summary.json"), out)
    write_summary_md(d, meta, out, notes)


def ai_enqueue(kind, sid, final=False):
    if not AI_ON:
        return
    key = (kind, sid, final)
    with LOCK:
        if key in AI_PENDING:
            return
        AI_PENDING.add(key)
    AI_Q.put((0 if kind == "lines" else 1, next(AI_SEQ), key))


def ai_busy(sid, kind):
    with LOCK:
        return any(k[0] == kind and k[1] == sid for k in AI_PENDING)


def ai_loop():
    while True:
        _p, _s, key = AI_Q.get()
        kind, sid, final = key
        try:
            if kind == "lines":
                ai_lines(sid)
            else:
                ai_summary(sid, final)
            S.ai_error = ""
        except Transient as e:
            S.ai_error = str(e)
            log("AI %s for %s: %s — retrying in 30 s" % (kind, sid, e))
            time.sleep(30)
            with LOCK:
                AI_PENDING.discard(key)
            ai_enqueue(kind, sid, final)
            continue
        except Exception as e:
            S.ai_error = "AI %s: %s" % (kind, e)
            log("AI %s for %s failed:\n%s" % (kind, sid, traceback.format_exc()))
        with LOCK:
            AI_PENDING.discard(key)


# --- output files ------------------------------------------------------------------

def srt_time(t):
    ms = int(round(max(0.0, t) * 1000))
    return "%02d:%02d:%02d,%03d" % (ms // 3600000, ms // 60000 % 60, ms // 1000 % 60, ms % 1000)


def session_segments(meta):
    d = sdir(meta["id"])
    turns, _c = load_turns(d)
    names = read_names(d)
    ai = ai_map(d)
    out = []
    for e in merged_entries(meta):
        lbl = speaker_for(turns, e["start"], e["end"])
        a = None if e["draft"] else ai.get(e["i"])
        text, parts, tr = e["text"], None, None
        if a:
            tr = a.get("tr") or None
            if a.get("fixed") and not a.get("rejected"):
                text = a["fixed"]
                parts = diff_parts(e["text"], text)
                if all(p[1] is None for p in parts):
                    parts = None
        out.append({"i": e["i"], "wall": e["wall"], "start": e["start"], "end": e["end"], "text": text,
                    "parts": parts, "tr": tr, "draft": e["draft"], "label": lbl,
                    "speaker": display_name(names, lbl), "speaker_plain": display_name(names, lbl, False),
                    "auto": bool(lbl and names.get(lbl, {}).get("auto"))})
    return out


def write_transcripts(d, meta):
    segs = session_segments(meta)
    head = "Meeting %s\n\n" % time.strftime("%Y-%m-%d %H:%M", time.localtime(meta["started"]))

    def line(s, text):
        return "[%s] %s%s\n" % (time.strftime("%H:%M:%S", time.localtime(s["wall"])),
                                s["speaker_plain"] + ": " if s["speaker_plain"] else "", text)

    write_text(os.path.join(d, "transcript.txt"), head + "".join(line(s, s["text"]) for s in segs))
    if TRANSLATE:
        write_text(os.path.join(d, "transcript.%s.txt" % TRANSLATE),
                   head + "".join(line(s, s["tr"] or s["text"]) for s in segs))
    write_text(os.path.join(d, "transcript.srt"), "".join(
        "%d\n%s --> %s\n%s%s\n\n" % (k, srt_time(s["start"]), srt_time(max(s["end"], s["start"] + 0.5)),
                                     s["speaker_plain"] + ": " if s["speaker_plain"] else "", s["text"])
        for k, s in enumerate(segs, 1)))


SUMMARY_TITLES = {
    "en": {"summary": "Summary", "goals": "Goals", "decisions": "Decisions", "open_questions": "Open questions",
           "action_items": "Action items", "notes": "Notes", "agenda": "Your goals and questions"},
    "ru": {"summary": "Кратко", "goals": "Цели", "decisions": "Решения", "open_questions": "Открытые вопросы",
           "action_items": "Задачи", "notes": "Заметки", "agenda": "Ваши цели и вопросы"},
}


def write_summary_md(d, meta, summ, notes):
    t0 = time.strftime("%Y-%m-%d %H:%M", time.localtime(meta["started"]))
    t1 = time.strftime("%H:%M", time.localtime(meta["ended"] or meta.get("last_speech") or meta["started"]))
    md = ["# Meeting %s–%s" % (t0, t1), ""]
    if notes.get("memo"):
        md += ["## Notes", "", notes["memo"], ""]
    mark = {"discussed": "x", "partly": "~", "open": " "}
    for l in summ["langs"]:
        tt = SUMMARY_TITLES.get(l, SUMMARY_TITLES["en"])
        md += ["## %s" % LANG_NAMES.get(l, l).upper(), ""]
        if summ.get("agenda"):
            md += ["### " + tt["agenda"], ""]
            for a in summ["agenda"]:
                ans = a.get("answer_" + l)
                md.append("- [%s] **%s**%s%s" % (mark.get(a["status"], " "), a["item"],
                                                 " — " + ans if ans else "", " (%s)" % a["time"] if a["time"] else ""))
            md.append("")
        p = summ.get(l) or {}
        if p.get("summary"):
            md += ["### " + tt["summary"], "", p["summary"], ""]
        for k in SUMMARY_KEYS:
            if p.get(k):
                md += ["### " + tt[k], ""] + ["- " + x for x in p[k]] + [""]
    write_text(os.path.join(d, "summary.md"), "\n".join(md))


def clip_wav(sid, start, end):
    """WAV bytes of audio-seconds [start, end] (+0.5 s on both sides, max 3 min)."""
    meta = load_meta(sid)
    if not meta:
        return None
    d = sdir(sid)
    start, end = max(0.0, start - 0.5), end + 0.5
    end = min(end, start + 180)
    files = [(c, os.path.join(d, "chunks", c["file"])) for c in meta.get("chunks") or []
             if c["off"] < end and c["off"] + c["dur"] > start]
    if files and all(os.path.exists(p) for _c, p in files):
        out, w_out = io.BytesIO(), None
        for c, p in files:
            with wave.open(p, "rb") as w:
                rate = w.getframerate()
                if w_out is None:
                    w_out = wave.open(out, "wb")
                    w_out.setparams(w.getparams())
                a = int(max(0.0, start - c["off"]) * rate)
                b = int(min(c["dur"], end - c["off"]) * rate)
                w.setpos(min(a, w.getnframes()))
                w_out.writeframes(w.readframes(max(0, b - a)))
        if w_out is not None:
            w_out.close()
            return out.getvalue()
    flac = os.path.join(d, "audio.flac")
    if os.path.exists(flac):
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-ss", "%.2f" % start,
                            "-t", "%.2f" % (end - start), "-i", flac, "-f", "wav", "-"],
                           capture_output=True, timeout=60)
        if r.returncode == 0 and r.stdout:
            return r.stdout
    return None


# --- finishing / re-transcribing ----------------------------------------------------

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
    lang = meta.get("language") or DEFAULT_LANG
    cdir = os.path.join(d, "chunks")
    # 1. refine what is still only a draft
    if REFINE_SEC > 0:
        first, last = meta.get("refined_upto", 0), len(meta.get("chunks", []))
        if first < last:
            for attempt in range(3):
                try:
                    ents = refine_range(meta, first, last)
                    with LOCK:
                        write_entries(sid, ents)
                    meta["refined_upto"] = last
                    break
                except Transient as e:
                    log("finalize %s: %s — retry %d" % (sid, e, attempt + 1))
                    time.sleep(30)
    # 2. the meeting's audio as one file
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
    # 3. optional: the whole meeting once more in one piece (always when there are no blocks)
    if (FINAL_PASS or REFINE_SEC <= 0) and os.path.exists(flac):
        try:
            rev = meta.get("text_rev", 0) + 1
            ents = stt_entries(meta, flac, 0.0, [0, len(meta.get("chunks", []))], rev, lang,
                               timeout=max(900, int(meta.get("audio_sec", 0))))
            with LOCK:
                write_entries(sid, ents)
            meta["text_rev"] = rev
        except Exception as e:
            log("final pass for %s failed, keeping the block text: %s" % (sid, e))
    # 4. speakers over the whole meeting
    if SPEAKERS and os.path.exists(flac):
        try:
            with DIAR_LOCK:
                write_json(os.path.join(d, "speakers.json"), diarize(flac, d))
            recognize(d)
        except Exception as e:
            log("final diarization of %s failed, keeping the live speakers: %s" % (sid, e))
    meta["final"] = True
    meta["status"] = "done"
    if not meta.get("first_words"):
        meta["first_words"] = first_words(" ".join(e["text"] for e in merged_entries(meta)))
    save_meta(meta)
    write_transcripts(d, meta)
    if os.path.exists(flac):
        shutil.rmtree(cdir, ignore_errors=True)
    log("meeting %s finalized" % sid)
    ai_enqueue("lines", sid)
    ai_enqueue("summary", sid, True)


def retranscribe(sid, lang):
    with FINAL_SEM:
        d = sdir(sid)
        meta = read_json(os.path.join(d, "meta.json"))
        flac = os.path.join(d, "audio.flac")
        if not meta or meta.get("status") != "done" or not os.path.exists(flac):
            return
        meta["status"] = "finalizing"
        save_meta(meta)
        try:
            rev = meta.get("text_rev", 0) + 1
            ents = stt_entries(meta, flac, 0.0, [0, len(meta.get("chunks", []))], rev, lang,
                               timeout=max(900, int(meta.get("audio_sec", 0))))
            with LOCK:
                write_entries(sid, ents)
            meta["text_rev"], meta["language"] = rev, lang
            log("meeting %s re-transcribed as %s (%d lines)" % (sid, lang, len(ents)))
        except Exception as e:
            log("re-transcribing %s failed: %s" % (sid, e))
        meta["status"] = "done"
        save_meta(meta)
        write_transcripts(d, meta)
    ai_enqueue("lines", sid)
    ai_enqueue("summary", sid, True)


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
        sess = S.session
        if AI_ON and sess:
            mark = sess.get("refined_upto", 0)
            if (time.time() - S.last_summary_enq >= SUMMARY_MIN * 60
                    and mark > S.summary_mark.get(sess["id"], 0)):
                S.last_summary_enq = time.time()
                S.summary_mark[sess["id"]] = mark
                ai_enqueue("summary", sess["id"])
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
        ai_enqueue("lines", resume["id"])


# --- web ----------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Meetings</title>
<style>
:root{--bg:#f6f6f4;--panel:#fff;--text:#1c1c1a;--muted:#6d6d68;--line:#e2e2dd;--accent:#2b63d9;--rec:#d03b3b;--warn:#b7791f;--ok:#2e8b57;--mark:#fff0a8}
@media (prefers-color-scheme:dark){:root{--bg:#151514;--panel:#1e1e1c;--text:#ebebe8;--muted:#9b9b95;--line:#32322e;--accent:#7ea6ff;--rec:#ff6b6b;--warn:#e0b04a;--ok:#5cc98b;--mark:#5c4b00}}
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
button:disabled{opacity:.6;cursor:default}
#msg{width:100%;font-size:13px;color:var(--warn)}
#msg:empty{display:none}
main{flex:1;display:grid;grid-template-columns:260px 1fr;min-height:0}
nav{border-right:1px solid var(--line);overflow-y:auto}
nav a{display:block;padding:9px 16px;border-bottom:1px solid var(--line);color:inherit;text-decoration:none}
nav a.on{background:var(--panel);box-shadow:inset 3px 0 0 var(--accent)}
nav a.next .d{color:var(--accent)}
nav .d{font-weight:600;font-size:14px}
nav .m{color:var(--muted);font-size:12.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
section{overflow-y:auto;padding:14px 24px 40px}
.meta{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:center;color:var(--muted);font-size:13px;margin-bottom:10px}
.meta a{color:var(--accent);text-decoration:none}
.meta button,.meta select{font-size:12.5px;padding:2px 9px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:0 0 12px}
.card>summary{cursor:pointer;font-weight:600;font-size:14px}
.card label{display:block;font-size:12.5px;color:var(--muted);margin:10px 0 4px}
textarea{width:100%;font:inherit;font-size:14px;padding:8px;border:1px solid var(--line);border-radius:7px;background:var(--bg);color:var(--text);resize:vertical}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:20px;margin-top:8px}
.cols.one{grid-template-columns:1fr}
.col h4{margin:0 0 2px;font-size:12px;color:var(--muted);text-transform:uppercase;letter-spacing:.05em}
.col h5{margin:12px 0 3px;font-size:13.5px}
.col p{margin:0}
.col ul{margin:0;padding-left:18px}
ul.ag{list-style:none;padding-left:0}
ul.ag li{margin:4px 0}
.ic{display:inline-block;width:20px;font-weight:700}
.ag-discussed .ic{color:var(--ok)}.ag-partly .ic{color:var(--warn)}.ag-open .ic{color:var(--muted)}
.foot{display:flex;gap:12px;align-items:center;margin-top:10px}
.foot button{font-size:12.5px;padding:2px 9px}
#lines .ln{display:grid;grid-template-columns:70px 1fr;gap:10px;padding:3px 0}
#lines.tr .ln{grid-template-columns:70px 1fr 1fr;gap:10px 20px}
.ln .t{border:0;background:none;padding:2px 0 0;color:var(--muted);font-size:12.5px;font-variant-numeric:tabular-nums;text-align:left;cursor:pointer;align-self:start}
.ln .t:hover,.ln .t.playing{color:var(--accent)}
.ln .t.playing::after{content:' ▶'}
.ln.draft .x{color:var(--muted);font-style:italic}
.ln .tr{opacity:.9}
mark.fx{background:var(--mark);color:inherit;border-radius:3px;padding:0 2px;cursor:help}
del.fx{color:var(--muted);cursor:help}
.sprow{font-weight:600;font-size:13px;margin:12px 0 2px 80px;cursor:pointer;width:max-content}
.sprow:hover{text-decoration:underline}
.sp1{color:#2b63d9}.sp2{color:#c0392b}.sp3{color:#2e8b57}.sp4{color:#8e44ad}.sp5{color:#d35400}.sp6{color:#16a085}
@media (prefers-color-scheme:dark){.sp1{color:#7ea6ff}.sp2{color:#ff7b6b}.sp3{color:#5cc98b}.sp4{color:#c39bff}.sp5{color:#ffad60}.sp6{color:#4fd1c5}}
.empty{color:var(--muted);text-align:center;padding:48px 16px}
@media (max-width:720px){main{grid-template-columns:1fr;grid-template-rows:auto 1fr}nav{max-height:30vh;border-right:0;border-bottom:1px solid var(--line)}section{padding:12px 16px 32px}
 .cols{grid-template-columns:1fr}#lines.tr .ln{grid-template-columns:56px 1fr}#lines.tr .ln .tr{grid-column:2;color:var(--muted)}#lines .ln{grid-template-columns:56px 1fr}.sprow{margin-left:66px}}
</style></head><body>
<header>
 <div class="st"><span id="dot" class="dot"></span><span id="stxt">…</span></div>
 <span id="sess" class="sub"></span>
 <span class="grow"></span>
 <select id="lang" title="Transcription language of the current meeting"></select>
 <button id="pause"></button>
 <button id="end" hidden>End meeting</button>
 <div id="msg"></div>
</header>
<main><nav id="list"></nav><section id="view"></section></main>
<script>
const $=s=>document.querySelector(s);
let st=null,cur=location.hash.slice(1)||null,built=null,keys={},dirty=false;
const player=new Audio();
const pad=n=>String(n).padStart(2,'0');
const clock=ts=>{const d=new Date(ts*1000);return pad(d.getHours())+':'+pad(d.getMinutes())+':'+pad(d.getSeconds())};
const hm=ts=>clock(ts).slice(0,5);
const day=ts=>new Date(ts*1000).toLocaleDateString(undefined,{weekday:'short',day:'numeric',month:'short'});
const dur=s=>{s=Math.round(s||0);const h=Math.floor(s/3600),m=Math.floor(s%3600/60);return h?h+' h '+m+' min':m?m+' min':s+' s'};
function el(t,c,x){const e=document.createElement(t);if(c)e.className=c;if(x!=null)e.textContent=x;return e}
async function api(p,body){const o=body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};const r=await fetch(p,o);if(!r.ok)throw new Error(await r.text());return r.json()}
const CAP={recording:['Recording','rec'],'no-mic':['Microphone not connected',''],paused:['Paused',''],'no-permission':['No microphone permission','warn'],error:['Recording error','warn'],stale:['Capture agent not running','warn'],absent:['Capture agent not running','warn'],stopped:['Capture agent stopped','warn']};
const LN={en:'English',ru:'Русский',de:'Deutsch'};
const H={en:{summary:'Summary',goals:'Goals',decisions:'Decisions',open_questions:'Open questions',action_items:'Action items',notes:'Notes',agenda:'Your goals & questions'},
 ru:{summary:'Кратко',goals:'Цели',decisions:'Решения',open_questions:'Открытые вопросы',action_items:'Задачи',notes:'Заметки',agenda:'Ваши цели и вопросы'}};
const ICON={discussed:'✓',partly:'◐',open:'○'};
function fileLabel(f){return {'transcript.txt':'Text','transcript.srt':'SRT','summary.md':'Summary','audio.flac':'Audio'}[f]||(f.startsWith('transcript.')?'Text '+f.split('.')[1].toUpperCase():f)}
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
  if(st.ai_error)m.push(st.ai_error);
  if(st.backlog>3)m.push(st.backlog+' audio chunks waiting for transcription.');
  $('#msg').textContent=m.join('  ');
  return true;
}
async function list(){
  const ss=await api('/api/sessions');
  if(!cur&&ss.length)cur=ss[0].id;
  const nav=$('#list');nav.textContent='';
  const nx=el('a','next'+(cur==='next'?' on':''));nx.href='#next';nx.append(el('div','d','＋ Next meeting'),el('div','m','prepare goals, questions, notes'));nav.append(nx);
  if(!ss.length)nav.append(el('div','empty','No meetings yet'));
  for(const s of ss){
    const a=el('a');a.href='#'+s.id;if(s.id===cur)a.className='on';
    a.append(el('div','d',day(s.started)+', '+hm(s.started)+(s.status==='live'?'  ● live':s.status==='finalizing'?'  …':'')));
    a.append(el('div','m',dur(s.audio_sec)+(s.first_words?' · '+s.first_words:'')));
    nav.append(a);
  }
}
async function saveNotes(){
  if(!built)return;
  const body={memo:$('#memo').value,agenda:$('#agenda').value};
  const url=built==='next'?'/api/next':'/api/session/'+built+'/notes';
  try{await api(url,body);dirty=false;$('#saved').textContent='saved'}catch(e){$('#saved').textContent='not saved: '+e.message}
}
function build(kind){
  const v=$('#view');v.textContent='';keys={};dirty=false;
  const notes='<details class="card" open><summary>Goals, questions &amp; notes</summary>'+
   '<label for="agenda">Your goals and questions — one per line. The AI checks whether each one was discussed.</label><textarea id="agenda" rows="4"></textarea>'+
   '<label for="memo">Notes — context, names, terms. Helps the AI with corrections and the summary.</label><textarea id="memo" rows="3"></textarea>'+
   '<div class="sub" id="saved"></div></details>';
  if(kind==='next')v.innerHTML='<div class="meta"><span><b>Next meeting</b></span><span>Goals and notes entered here are attached to the next meeting when it starts.</span></div>'+notes;
  else v.innerHTML='<div class="meta" id="mh"></div>'+notes+'<details class="card" open id="cs"><summary>AI summary</summary><div id="sum"></div></details><div id="lines"></div>';
  let t=null;
  for(const id of ['memo','agenda']){const a=$('#'+id);a.oninput=()=>{dirty=true;$('#saved').textContent='…';clearTimeout(t);t=setTimeout(saveNotes,1000)};a.onblur=()=>{if(dirty)saveNotes()}}
  built=kind;
}
function setNotes(memo,agenda){if(dirty)return;for(const [id,val] of [['memo',memo],['agenda',agenda]]){const a=$('#'+id);if(a&&document.activeElement!==a&&a.value!==(val||''))a.value=val||''}}
function renderMeta(d){
  const k=JSON.stringify([d.meta,d.files]);if(keys.m===k)return;keys.m=k;
  const m=$('#mh');m.textContent='';
  m.append(el('span',null,day(d.meta.started)+', '+hm(d.meta.started)+(d.meta.ended?'–'+hm(d.meta.ended):'')));
  m.append(el('span',null,dur(d.meta.audio_sec)+' speech'));
  const sl={live:'live',finalizing:'finishing…'}[d.meta.status];if(sl)m.append(el('span',null,sl));
  for(const f of d.files){const a=el('a',null,fileLabel(f));a.href='/files/'+cur+'/'+f;m.append(a)}
  if(d.meta.status==='done'){
    const sel=el('select');sel.title='Language for re-transcribing';
    for(const l of st.languages){const o=el('option',null,l==='auto'?'Auto':l.toUpperCase());o.value=l;sel.append(o)}
    sel.value=d.meta.language||st.language;
    const rb=el('button',null,'Re-transcribe');rb.title='Transcribe the whole meeting again in the chosen language';
    rb.onclick=async()=>{if(!confirm('Transcribe this meeting again as '+sel.value.toUpperCase()+'? Corrections, translation and summary are redone.'))return;await api('/api/session/'+cur+'/retranscribe',{language:sel.value});keys={};tick()};
    const b=el('button',null,'Delete');b.onclick=async()=>{if(!confirm('Delete this meeting (text and audio)?'))return;await api('/api/session/'+cur+'/delete',{});cur=null;built=null;history.replaceState(null,'',location.pathname);tick()};
    m.append(sel,rb,b);
  }
}
function renderSummary(d){
  const box=$('#cs');
  if(!d.ai.enabled){box.hidden=true;return}
  const s=d.summary;const k=JSON.stringify([s&&s.updated,d.ai.summary_busy,d.ai.lines_busy]);if(keys.s===k)return;keys.s=k;
  const w=$('#sum');w.textContent='';
  if(!s)w.append(el('div','sub','The summary appears after the first minutes of conversation and is updated every '+d.ai.summary_min+' min.'));
  else{
    const cols=el('div',s.langs.length>1?'cols':'cols one');
    for(const l of s.langs){
      const c=el('div','col'),T=H[l]||H.en,p=s[l]||{};
      if(s.langs.length>1)c.append(el('h4',null,LN[l]||l.toUpperCase()));
      if(s.agenda&&s.agenda.length){
        c.append(el('h5',null,T.agenda));const ul=el('ul','ag');
        for(const a of s.agenda){const li=el('li','ag-'+a.status);li.append(el('span','ic',ICON[a.status]||'○'),el('b',null,a.item));const ans=a['answer_'+l];if(ans)li.append(document.createTextNode(' — '+ans));if(a.time)li.append(el('span','sub',' ('+a.time+')'));ul.append(li)}
        c.append(ul);
      }
      if(p.summary)c.append(el('h5',null,T.summary),el('p',null,p.summary));
      for(const key of ['goals','decisions','open_questions','action_items','notes']){const it=p[key]||[];if(!it.length)continue;c.append(el('h5',null,T[key]));const ul=el('ul');for(const x of it)ul.append(el('li',null,x));c.append(ul)}
      cols.append(c);
    }
    w.append(cols);
  }
  const f=el('div','sub foot');
  if(s)f.append(el('span',null,'Updated '+hm(s.updated)+(s.final?' · final':' · live, every '+d.ai.summary_min+' min')));
  if(d.ai.lines_busy)f.append(el('span',null,'correcting/translating…'));
  const b=el('button',null,d.ai.summary_busy?'Updating…':'Update now');b.disabled=!!d.ai.summary_busy;
  b.onclick=async()=>{b.disabled=true;await api('/api/session/'+cur+'/summarize',{});keys.s='';tick()};
  f.append(b);w.append(f);
}
function play(a,b,btn){
  player.pause();
  document.querySelectorAll('.t.playing').forEach(e=>e.classList.remove('playing'));
  if(btn.dataset.on==='1'){btn.dataset.on='';return}
  document.querySelectorAll('.t').forEach(e=>e.dataset.on='');
  btn.dataset.on='1';btn.classList.add('playing');
  player.src='/api/session/'+cur+'/clip?start='+a.toFixed(2)+'&end='+b.toFixed(2);
  player.onended=()=>{btn.classList.remove('playing');btn.dataset.on=''};
  player.play().catch(()=>{btn.classList.remove('playing');btn.dataset.on=''});
}
async function nameSpeaker(label,current){
  const n=prompt('Name for '+label+' (whole meeting; empty = back to "'+label+'"):',current);
  if(n===null)return;
  await api('/api/session/'+cur+'/speaker',{label:label,name:n});keys.l='';tick();
}
function renderLines(d){
  const box=$('#lines'),v=$('#view');
  const k=JSON.stringify(d.segments);if(keys.l===k)return;keys.l=k;
  const bottom=v.scrollHeight-v.scrollTop-v.clientHeight<120;
  box.className=d.ai.translate?'tr':'';box.textContent='';
  if(!d.segments.length){box.append(el('div','empty','No text yet'));return}
  let prev=null;
  for(const s of d.segments){
    if(s.label&&s.label!==prev){
      const n=parseInt(s.label.replace(/\D/g,''))||1,b=el('div','sprow sp'+(((n-1)%6)+1),s.speaker);
      b.title=s.auto?'Recognised voice — click to confirm or correct':'Click to name this speaker';
      b.onclick=()=>nameSpeaker(s.label,s.auto?s.speaker.replace(/\?$/,''):(s.speaker===s.label?'':s.speaker));
      box.append(b);
    }
    if(s.label)prev=s.label;
    const r=el('div',s.draft?'ln draft':'ln');
    const t=el('button','t',clock(s.wall));t.title='Listen to this passage';t.onclick=()=>play(s.start,s.end,t);
    const x=el('span','x');
    if(s.parts){for(const [txt,orig] of s.parts){
      if(orig==null)x.append(document.createTextNode(txt+' '));
      else if(txt===''){const dl=el('del','fx',orig);dl.title='removed by the AI correction';x.append(dl,document.createTextNode(' '))}
      else{const mk=el('mark','fx',txt);mk.title='heard: '+(orig||'—');x.append(mk,document.createTextNode(' '))}
    }}else x.append(document.createTextNode(s.text));
    r.append(t,x);
    if(d.ai.translate)r.append(el('span','tr',s.tr||''));
    box.append(r);
  }
  if(d.meta.status==='live'&&bottom)v.scrollTop=v.scrollHeight;
}
async function view(){
  const v=$('#view');
  if(cur==='next'){if(built!=='next'){build('next');const n=await api('/api/next');setNotes(n.memo,n.agenda)}return}
  if(!cur){built=null;v.textContent='';v.append(el('div','empty','Meetings appear here as soon as someone speaks.'));return}
  let d;try{d=await api('/api/session/'+cur)}catch(e){built=null;v.textContent='';v.append(el('div','empty','Meeting not found'));return}
  if(built!==cur)build(cur);
  setNotes(d.memo,d.agenda);renderMeta(d);renderSummary(d);renderLines(d);
}
async function tick(){if(await status()){await list();await view()}}
$('#pause').onclick=async()=>{await api('/api/pause',{paused:!st.paused});tick()};
$('#end').onclick=async()=>{if(confirm('End the current meeting now?')){await api('/api/end',{});tick()}};
$('#lang').onchange=async e=>{await api('/api/language',{language:e.target.value});tick()};
window.onhashchange=async()=>{if(dirty)await saveNotes();cur=location.hash.slice(1)||null;built=null;tick()};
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
        q = parse_qs(u.query)
        try:
            if p == "/":
                return self.send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            if p == "/api/status":
                return self.send(200, self.status())
            if p == "/api/sessions":
                return self.send(200, list_sessions())
            if p == "/api/next":
                return self.send(200, read_json(NEXT, {}) or {"memo": "", "agenda": ""})
            if p == "/api/live":
                try:
                    since = int((q.get("since") or ["0"])[0])
                except ValueError:
                    since = 0
                return self.send(200, [e for e in read_jsonl(LIVE) if e.get("i", 0) > since][-500:])
            m = re.match(r"^/api/session/([0-9_-]+)$", p)
            if m and SID_RE.match(m.group(1)):
                return self.session_detail(m.group(1))
            m = re.match(r"^/api/session/([0-9_-]+)/clip$", p)
            if m and SID_RE.match(m.group(1)):
                try:
                    a, b = float(q["start"][0]), float(q["end"][0])
                except (KeyError, ValueError, IndexError):
                    return self.send(400, {"error": "start and end (seconds) required"})
                data = clip_wav(m.group(1), a, b)
                return self.send(200, data, "audio/wav") if data else self.send(404, {"error": "no audio"})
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
        if not isinstance(body, dict):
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
        if p == "/api/next":
            write_json(NEXT, {"memo": str(body.get("memo", ""))[:20000], "agenda": str(body.get("agenda", ""))[:20000]})
            return self.send(200, {"saved": True})
        m = re.match(r"^/api/session/([0-9_-]+)/([a-z]+)$", p)
        if not m or not SID_RE.match(m.group(1)):
            return self.send(404, {"error": "not found"})
        sid, action = m.group(1), m.group(2)
        meta = load_meta(sid)
        if not meta:
            return self.send(404, {"error": "not found"})
        if action == "notes":
            write_notes(sdir(sid), str(body.get("memo", "")), str(body.get("agenda", "")))
            return self.send(200, {"saved": True})
        if action == "speaker":
            label = str(body.get("label", ""))
            name = " ".join(str(body.get("name", "")).split())[:60]
            if not re.match(r"^Speaker \d{1,3}$", label):
                return self.send(400, {"error": "label must be 'Speaker N'"})
            set_speaker_name(sid, label, name)
            return self.send(200, {"label": label, "name": name})
        if action == "summarize":
            if not AI_ON:
                return self.send(409, {"error": "AI is off (MEETINGS_AI=0)"})
            ai_enqueue("summary", sid, meta.get("status") == "done")
            return self.send(200, {"queued": True})
        if action == "retranscribe":
            lang = str(body.get("language", "")).lower()
            if not LANG_RE.match(lang):
                return self.send(400, {"error": "language must be a two-letter code or auto"})
            if meta.get("status") != "done" or not os.path.exists(os.path.join(sdir(sid), "audio.flac")):
                return self.send(409, {"error": "only finished meetings with audio can be re-transcribed"})
            threading.Thread(target=retranscribe, args=(sid, lang), daemon=True).start()
            return self.send(200, {"started": True})
        if action == "delete":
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
        return {"capture": capture_status(), "mic_access": read_text(os.path.join(RUN, "mic_access")) or "unknown",
                "paused": is_paused(), "language": get_language(), "languages": LANGS, "session": cur,
                "backlog": len(spool_chunks()), "error": S.last_error, "ai_error": S.ai_error,
                "gap_min": GAP_SEC // 60, "translate": TRANSLATE, "ai": AI_ON}

    def session_detail(self, sid):
        meta = load_meta(sid)
        if not meta:
            return self.send(404, {"error": "not found"})
        d = sdir(sid)
        files = [f for f in FILES if os.path.exists(os.path.join(d, f))]
        public = {k: meta.get(k) for k in ("id", "started", "ended", "audio_sec", "status", "final", "language")}
        segs = session_segments(meta)
        for s in segs:
            s.pop("speaker_plain", None)
        notes = read_notes(d)
        self.send(200, {"meta": public, "segments": segs, "files": files, "memo": notes["memo"],
                        "agenda": notes["agenda"], "summary": read_json(os.path.join(d, "summary.json")),
                        "ai": {"enabled": AI_ON, "translate": TRANSLATE, "summary_min": SUMMARY_MIN,
                               "summary_busy": ai_busy(sid, "summary"), "lines_busy": ai_busy(sid, "lines")}})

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
    if AI_ON:
        threading.Thread(target=ai_loop, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    log("meetings-server on :%d, data %s, STT %s, language %s, speakers %s, AI %s%s" % (
        PORT, DATA, STT_URL, get_language(), "on" if SPEAKERS else "off",
        "%s via %s" % (AI_MODEL, AI_URL) if AI_ON else "off", ", translate → %s" % TRANSLATE if TRANSLATE else ""))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
