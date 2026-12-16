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
DEFAULT_LANG = (os.environ.get("MEETINGS_LANGUAGE") or "auto").strip().lower()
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
# Capture apps: also keep both channels (stereo.flac, left = mic, right = call) for tuning the
# echo gate and re-mixing later. Deleted with the meeting / by the audio retention.
KEEP_STEREO = os.environ.get("MEETINGS_KEEP_STEREO", "1") == "1"
# 0 = no USB room microphone on this Mac: meetings come only from the capture apps (/api/ingest)
ROOM_CAPTURE = os.environ.get("MEETINGS_ROOM_CAPTURE", "1") == "1"
# Echo gate for calls played on loudspeakers (the mic hears the call again): measured on a real
# MacBook Air call — echo ~100 ms late and 2-4 dB LOUDER than the call channel, louder than the
# user's own voice, so the gate is half-duplex: mic muted while the other side speaks.
# With AEC_BIN (WebRTC AEC3, services/meetings-aec) the echo is subtracted instead and the user
# stays audible while the others talk; the gate is the fallback when that program is missing.
ECHO_FRAME = 160          # 10 ms at 16 kHz
ECHO_MAX_LAG = 100        # frames searched for the echo delay (1 s; also covers app clock offsets)
ECHO_ACTIVE_DB = -45.0    # call frames that count as "the other side speaks"
ECHO_MIN_CORR = 0.5       # mic level must follow the (shifted) call level this well
ECHO_SPREAD = 3           # +- frames around the delay
ECHO_HOLD = 20            # frames of reverb after the call audio (200 ms)
ECHO_MARGIN_DB = 6.0      # mic must exceed the expected echo by this much to stay open
ECHO_RAMP = 80            # samples (5 ms) gain ramp, no clicks
ECHO_KEEP_SEC = 60        # a chunk with too little call audio keeps the last estimate this long
ECHO_QUIET_SEC = 600      # … or this long after a real loudspeaker echo (≥ ECHO_LOUD_DB): short "yes"
ECHO_LOUD_DB = -6.0       # measured: loudspeakers -1…+5 dB, false echoes on headsets -8…-29 dB
AEC_BIN = os.environ.get("MEETINGS_AEC_BIN", "")
AEC_WARM_SEC = 10         # seconds before the chunk that the canceller hears first to adapt
AEC_LEFT_DB = -25.0       # echo still this loud (against the call) after cancelling → gate this chunk
# Headset crosstalk (PC calls): the call reaches the mic 35-44 dB below its own level — under the
# echo gate's range, but Parakeet still reads it and the remote words appeared again as "Me".
BLEED_DB = 25.0           # a mic line this far below the call that speaks at the same time is dropped
INGEST_END_GRACE = 90     # a call's end waits this long: a new call in between continues the meeting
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
INGEST = os.path.join(DATA, "ingest")   # chunks from capture apps (Teams calls on a PC/Mac), one dir per source
FAILED = os.path.join(SPOOL, "failed")
SESSIONS = os.path.join(DATA, "sessions")
RUN = os.path.join(DATA, "run")
LIVE = os.path.join(DATA, "live.jsonl")
STATE_FILE = os.path.join(DATA, "state.json")
VOICES = os.path.join(DATA, "voices.json")
NEXT = os.path.join(DATA, "next.json")

LANG_RE = re.compile(r"^(auto|[a-z]{2})$")
if not LANG_RE.match(DEFAULT_LANG):
    DEFAULT_LANG = "auto"
if not re.match(r"^[a-z]{2}$", TRANSLATE) or TRANSLATE == "en":
    TRANSLATE = ""
LANGS = ["auto", "en", "de", "ru"]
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
    last_error = ""
    ai_error = ""
    stt_retry_at = 0.0
    live_i = 0


class Stream:
    """One live meeting stream. 'room' = the USB microphone on this Mac (capture agent →
    SPOOL); any other name = a capture app on a computer (e.g. Teams calls on a PC or
    MacBook → INGEST/<name>). Each stream has its own open meeting; streams that record
    at the same time stay separate meetings."""

    def __init__(self, name, spool):
        self.name, self.spool = name, spool
        self.session = None       # meta dict of the open meeting
        self.end_cutoff = None    # epoch: chunks that started before this still belong to it
        self.end_reason = ""
        self.capture_prev = ""    # room: last capture-agent state
        self.last_seen = 0.0      # capture apps: last chunk received
        self.end_at = None        # capture apps: epoch when a reported call end takes effect
        self.echo = None          # capture apps: {"lag", "gain", "corr", "at"} of the loudspeaker echo
        self.call_hist = []       # call dB per 10 ms at the end of the previous chunk
        self.hist_end = 0.0       # epoch where that previous chunk ended
        self.raw_hist = b""       # last AEC_WARM_SEC seconds, both channels (warms the canceller up)
        self.last_summary_enq = 0.0
        self.summary_mark = 0


STREAMS = {}
STREAM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")


def get_stream(name):
    with LOCK:
        st = STREAMS.get(name)
        if not st:
            spool = SPOOL if name == "room" else os.path.join(INGEST, name)
            os.makedirs(spool, exist_ok=True)
            st = STREAMS[name] = Stream(name, spool)
        return st


def live_sessions():
    with LOCK:
        return [st.session for st in STREAMS.values() if st.session]


def stream_of(sid):
    with LOCK:
        for st in STREAMS.values():
            if st.session and st.session["id"] == sid:
                return st
    return None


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
    """An open meeting from memory (a copy), any other from disk."""
    with LOCK:
        for st in STREAMS.values():
            if st.session and st.session["id"] == sid:
                return json.loads(json.dumps(st.session))
    return read_json(os.path.join(sdir(sid), "meta.json"))


def update_meta(sid, **kv):
    """Set fields on a meeting's meta — an open meeting in memory, any other on disk."""
    with LOCK:
        st = stream_of(sid)
        if st:
            st.session.update(kv)
            save_meta(st.session)
            return
        meta = read_json(os.path.join(sdir(sid), "meta.json"))
        if meta:
            meta.update(kv)
            save_meta(meta)


def meeting_title(meta):
    return meta.get("title_manual") or meta.get("ai_title") or ""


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
        for sess in live_sessions():
            sess["language"] = lang
            save_meta(sess)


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
    if not ROOM_CAPTURE:
        return {"state": "off", "detail": "", "age": None}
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


def _dbfs(x, step=4):
    acc, cnt = 0, 0
    for i in range(0, len(x), step):
        v = x[i]
        acc += v * v
        cnt += 1
    rms = math.sqrt(acc / cnt) if cnt else 0.0
    return 20 * math.log10(rms / 32768.0) if rms > 0 else -120.0


def _frames_db(x, F=ECHO_FRAME):
    return [_dbfs(x[i:i + F], 2) for i in range(0, len(x) - F + 1, F)]


def _pearson(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxy = sxx = syy = 0.0
    for x, y in zip(xs, ys):
        dx, dy = x - mx, y - my
        sxy += dx * dy
        sxx += dx * dx
        syy += dy * dy
    return sxy / math.sqrt(sxx * syy) if sxx > 0 and syy > 0 else 0.0


def estimate_echo(md, full, h):
    """Loudspeaker echo of the call audio in the microphone. md = mic dB per 10 ms of this
    chunk, full = call dB per 10 ms with h frames of the previous chunk in front.
    Returns (lag frames, gain dB, correlation) or None if the call was too quiet to tell."""
    best = None
    for lag in range(0, ECHO_MAX_LAG + 1):
        xs, ys = [], []
        for f in range(len(md)):
            j = h + f - lag
            if j >= 0 and full[j] > ECHO_ACTIVE_DB:
                xs.append(md[f])
                ys.append(full[j])
        if len(xs) < 100:
            continue
        c = _pearson(xs, ys)
        if best is None or c > best[2]:
            best = (lag, sorted(x - y for x, y in zip(xs, ys))[len(xs) // 2], c)
    return best


def echo_state(st, est, now):
    """Pick the echo path for this chunk and remember it (caller holds LOCK)."""
    prev = st.echo
    if est and est[2] >= ECHO_MIN_CORR and est[1] > -30:
        cur = {"lag": est[0], "gain": round(est[1], 1), "corr": round(est[2], 2), "at": now}
        if (prev and now - prev["at"] < ECHO_KEEP_SEC and abs(est[0] - prev["lag"]) >= 3
                and est[2] < prev["corr"] - 0.15):
            # a clearly weaker estimate that disagrees (both sides talking): keep the known delay,
            # but let its confidence fade so a real change wins after a chunk or two
            cur = dict(prev, corr=round(prev["corr"] - 0.1, 2), at=now)
    elif est is None and prev and now - prev["at"] < (
            ECHO_QUIET_SEC if prev["gain"] >= ECHO_LOUD_DB else ECHO_KEEP_SEC):
        cur = prev                              # hardly any call audio: keep what we knew
    elif est and est[2] >= 0.3 and prev and now - prev["at"] < 30:
        cur = dict(prev)                        # weak (e.g. both talk a lot): trust the recent one
    else:
        cur = None
    if (prev is None) != (cur is None) or (cur and prev and abs(cur["lag"] - prev["lag"]) >= 3):
        if cur:
            log("%s: loudspeaker echo %d ms late, %+.1f dB (corr %.2f) — %s" % (
                st.name, cur["lag"] * 10, cur["gain"], cur["corr"],
                "echo cancelled" if AEC_BIN else "microphone muted while the call speaks"))
        else:
            log("%s: no echo of the call in the microphone (headphones?) — microphone open"
                % st.name + ("" if est is None else " (corr %.2f)" % est[2]))
    st.echo = cur
    return cur


def cancel_echo(stereo, warm, lag_ms):
    """Microphone without the call: s16 mono for `stereo` (16 kHz, left = mic, right = call), or
    None if the canceller is missing or fails. warm = the stereo audio right before it — every
    chunk starts a fresh canceller, which is as good as one that runs through the whole call."""
    if not AEC_BIN:
        return None
    try:
        r = subprocess.run([AEC_BIN, str(lag_ms)], input=warm + stereo, capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        log("echo canceller: %s — using the gate" % e)
        return None
    if r.returncode != 0 or len(r.stdout) != (len(warm) + len(stereo)) // 2:
        log("echo canceller failed (rc %d) — using the gate" % r.returncode)
        return None
    out = array.array("h")
    out.frombytes(r.stdout[len(warm) // 2:])
    return out


def mix_chunk(frames, ch, rate, st=None, start=None):
    """Capture-app chunk → (16 kHz mono mix, loudness profile or None, raw stereo or None,
    tracks or None), all s16 bytes. Input stereo = left: the user's microphone, right: the
    call audio. raw = both channels as received (KEEP_STEREO, for tuning); tracks = left:
    the microphone without the echo, right: the call — transcribed separately.
    If the microphone carries the call again (loudspeakers; delay and level of the echo measured
    per chunk), the echo is cancelled — or, without the canceller, the microphone is muted while
    the other side speaks. With headphones it stays as it is."""
    a = array.array("h")
    a.frombytes(frames[: len(frames) - len(frames) % (2 * ch)])
    mic, call = (a[0::2], a[1::2]) if ch == 2 else (a, None)

    def to16k(x):
        if x is None or rate == 16000:
            return x
        n, step = int(len(x) * 16000 / rate), rate / 16000.0
        out = array.array("h", bytes(2 * n))
        last = len(x) - 1
        for i in range(n):
            p = i * step
            j = int(p)
            out[i] = x[j] if j >= last else int(x[j] + (x[j + 1] - x[j]) * (p - j))
        return out

    mic, call = to16k(mic), to16k(call)
    if call is None:
        return mic.tobytes(), None, None, None
    n = min(len(mic), len(call))
    mic, call = mic[:n], call[:n]
    md, cd = _frames_db(mic), _frames_db(call)
    now = start or time.time()   # the audio's own clock: chunks may arrive late (queue) or replayed
    sa = array.array("h", bytes(4 * n))
    sa[0::2], sa[1::2] = mic, call
    stereo = sa.tobytes()
    with LOCK:
        cont = st is not None and start is not None and abs(start - st.hist_end) < 1.0
        hist = list(st.call_hist) if cont else []
        warm = st.raw_hist if cont else b""
        before = st.echo if st is not None else None
    full, h = hist + cd, len(hist)
    est = estimate_echo(md, full, h) if md else None
    echo = None
    if st is not None:
        with LOCK:
            echo = echo_state(st, est, now)
            st.call_hist = cd[-(ECHO_MAX_LAG + ECHO_HOLD + ECHO_SPREAD):]
            st.hist_end = now + n / 16000.0
            st.raw_hist = (warm + stereo)[-4 * 16000 * AEC_WARM_SEC:]
    cleaned = None
    if echo:
        if before and abs(echo["lag"] - before["lag"]) >= 3:
            warm = b""   # other device / delay: what came before would teach the wrong echo path
        cleaned = cancel_echo(stereo, warm, echo["lag"] * 10)
        left = estimate_echo(_frames_db(cleaned), full, h) if cleaned is not None else None
        if left and left[2] >= ECHO_MIN_CORR and left[1] > AEC_LEFT_DB:
            log("%s: %+.1f dB echo left after cancelling (corr %.2f) — gate for this chunk"
                % (st.name, left[1], left[2]))
            cleaned = None
    # per 10 ms: 1 = microphone open, 0 = muted (only echo expected there)
    target = [1.0] * max(1, len(md))
    if echo and cleaned is None:
        lag, gain = echo["lag"], echo["gain"]
        for f in range(len(md)):
            j = h + f - lag
            lo, hi = max(0, j - ECHO_HOLD), min(len(full), j + ECHO_SPREAD + 1)
            if hi <= lo:
                continue
            e = max(full[lo:hi]) + gain
            if e > -60 and md[f] < e + ECHO_MARGIN_DB:
                target[f] = 0.0
    src = mic if cleaned is None else cleaned
    out = array.array("h", bytes(2 * n))
    gm = array.array("h", bytes(2 * n))
    cg, step, F = target[0], 1.0 / ECHO_RAMP, ECHO_FRAME
    for f0 in range(0, n, F):
        t = target[min(f0 // F, len(target) - 1)]
        for i in range(f0, min(f0 + F, n)):
            if cg < t:
                cg = min(t, cg + step)
            elif cg > t:
                cg = max(t, cg - step)
            m = int(src[i] * cg)
            gm[i] = m
            v = call[i] + m
            out[i] = 32767 if v > 32767 else (-32768 if v < -32768 else v)
    pm, pc = [], []
    for f0 in range(0, n, 1600):
        pm.append(round(_dbfs(gm[f0:f0 + 1600]), 1))
        pc.append(round(_dbfs(call[f0:f0 + 1600]), 1))
    ta = array.array("h", bytes(4 * n))
    ta[0::2], ta[1::2] = gm, call
    prof = {"mic": pm, "call": pc, "frame": 0.1}
    if echo:
        prof["echo"] = {"lag_ms": echo["lag"] * 10, "gain": echo["gain"], "corr": echo["corr"],
                        "muted": round(target.count(0.0) / len(target), 2), "aec": cleaned is not None}
    return out.tobytes(), prof, stereo if KEEP_STEREO else None, ta.tobytes()


def load_me(d):
    """Loudness profiles of a capture-app meeting: [(audio offset, mic dB list, call dB list)]."""
    return sorted((r.get("off", 0.0), r.get("mic") or [], r.get("call") or [])
                  for r in read_jsonl(os.path.join(d, "me.jsonl")))


def is_me(me, a, b):
    """True if the user's own microphone clearly dominates [a, b] (audio seconds)."""
    voiced = mine = 0
    for off, mic, call in me:
        if off > b or off + len(mic) * 0.1 < a:
            continue
        for k in range(max(0, int((a - off) / 0.1)), min(len(mic), int((b - off) / 0.1) + 1)):
            m, c = mic[k], call[k] if k < len(call) else -120.0
            if max(m, c) > -48:
                voiced += 1
                if m > c + 6:
                    mine += 1
    return voiced >= 3 and mine >= 0.6 * voiced


def clean(text):
    t = " ".join((text or "").split())
    return "" if NOISE_RE.match(t) else t


class Transient(Exception):
    """A local service (stt / LLM) is unreachable — keep the work and retry later."""


UNK_RE = re.compile(r"<unk>", re.I)


def _unk(segs):
    n = sum(len(UNK_RE.findall(s["text"])) for s in segs)
    words = sum(len(s["text"].split()) for s in segs) or 1
    return n, n / float(words)


def stt(path, lang, timeout):
    """stt with a language fallback. A language hint is a SCRIPT filter for Parakeet:
    Russian speech under 'en' comes out as Latin garbage full of <unk> (seen live). Then
    the audio is transcribed again with auto-detection and the result with fewer <unk>
    wins. Leftover <unk> tokens are removed."""
    segs = stt_raw(path, lang, timeout)
    if lang and lang != "auto":
        unk, ratio = _unk(segs)
        if unk >= 2 and ratio >= 0.03:
            alt = stt_raw(path, "auto", timeout)
            aunk, _r = _unk(alt)
            if aunk < unk:
                log("stt: %d <unk> with language '%s' → auto-detect result used (%d <unk>)" % (unk, lang, aunk))
                segs = alt
    out = []
    for s in segs:
        if UNK_RE.search(s["text"]):
            s["text"] = clean(UNK_RE.sub(" ", s["text"]))
            s["words"] = [[a, b, UNK_RE.sub("", t)] for a, b, t in s["words"] if UNK_RE.sub("", t).strip()]
            if len(s["words"]) != len(s["text"].split()):
                s["words"] = []
        if s["text"]:
            out.append(s)
    return out


def stt_raw(path, lang, timeout):
    """POST the file to the speech server (OpenAI shape) → [{start,end,text,words}]."""
    boundary = uuid.uuid4().hex
    fields = [("model", "whisper-1"), ("response_format", "verbose_json"),
              ("timestamp_granularities[]", "word"), ("timestamp_granularities[]", "segment")]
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
            segs.append({"start": float(s.get("start") or 0), "end": float(s.get("end") or 0), "text": t, "words": []})
    if not segs:
        t = clean(d.get("text", ""))
        if t:
            segs.append({"start": 0.0, "end": float(d.get("duration") or 0), "text": t, "words": []})
    # word timings → the segment they start in (used to split a line where the speaker changes)
    k = 0
    for w in d.get("words") or []:
        try:
            ws, we, wt = float(w["start"]), float(w["end"]), str(w["word"]).strip()
        except (KeyError, TypeError, ValueError):
            continue
        if not wt or not segs:
            continue
        while k < len(segs) - 1 and ws >= segs[k + 1]["start"] - 0.01:
            k += 1
        segs[k]["words"].append([ws, we, wt])
    for s in segs:   # only keep word lists that really spell the segment
        if len(s["words"]) != len(s["text"].split()):
            s["words"] = []
    return segs


# --- meetings: chunks, drafts, refined blocks ------------------------------------

def chunk_epoch(stamp):
    return time.mktime(time.strptime(stamp, "%Y%m%d-%H%M%S"))


def spool_chunks(st):
    out = []
    try:
        names = sorted(os.listdir(st.spool))
    except OSError:
        return out
    for n in names:
        m = CHUNK_RE.match(n)
        if m:
            out.append((chunk_epoch(m.group(1)), n, os.path.join(st.spool, n)))
    return out


def ready_chunks(st):
    """Chunks that are complete. Capture apps upload whole chunks (written atomically),
    so all of theirs are ready. Room: while the capture agent records, the newest file is
    the one ffmpeg is writing — never touch it then; otherwise a file counts as finished
    once it has not changed for 10 s."""
    now, out = time.time(), []
    chunks = spool_chunks(st)
    if st.name != "room":
        return chunks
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


def new_session(epoch, lang, st):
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
            "refined_upto": 0, "text_rev": 0, "stream": st.name}
    st.session = meta
    save_meta(meta)
    log("meeting %s started (%s)" % (sid, st.name))
    return meta


def end_session(reason, st):
    """Close the stream's open meeting (caller holds LOCK) and finalize it in the background."""
    sess = st.session
    if not sess:
        return
    st.session = None
    sess["status"] = "finalizing"
    sess["ended"] = sess["last_speech"]
    sess["end_reason"] = reason
    save_meta(sess)
    log("meeting %s ended (%s), %.0f s speech" % (sess["id"], reason, sess["audio_sec"]))
    threading.Thread(target=finalize, args=(sess["id"],), daemon=True).start()


def request_end(reason, st):
    with LOCK:
        if not st.session and not spool_chunks(st):
            return False   # nothing open and nothing waiting (a capture app's chunks may still be queued)
        if st.end_cutoff is None:
            st.end_cutoff, st.end_reason = time.time(), reason
        if st.name == "room" and capture_status()["state"] == "recording":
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


def add_speech(epoch, name, path, secs, segs, lang, st):
    with LOCK:
        sess = st.session
        if sess and epoch - sess["last_speech"] > GAP_SEC:
            end_session("silence", st)
            sess = None
        if sess is None:
            sess = new_session(epoch, lang, st)
        d = sdir(sess["id"])
        os.replace(path, os.path.join(d, "chunks", name))
        off = sess["audio_sec"]
        stp = path + ".st.wav"   # capture apps: both channels, kept for tuning (KEEP_STEREO)
        if os.path.exists(stp):
            if KEEP_STEREO:
                os.replace(stp, os.path.join(d, "chunks", name + ".st.wav"))
            else:
                os.remove(stp)
        has_tracks = os.path.exists(path + ".tr.wav")   # capture apps: mic and call transcribed apart
        if has_tracks:
            os.replace(path + ".tr.wav", os.path.join(d, "chunks", name + ".tr.wav"))
            sess["tracks"] = True
        prof = read_json(path + ".me.json", None)   # capture apps: mic vs. call loudness per 100 ms
        if prof:
            append_jsonl(os.path.join(d, "me.jsonl"), [dict(prof, off=round(off, 3))])
            os.remove(path + ".me.json")
        cidx = len(sess["chunks"])
        tail = max(0.0, secs - max(s["end"] for s in segs))   # trailing silence → block border
        sess["chunks"].append({"file": name, "wall": epoch, "off": round(off, 3), "dur": round(secs, 3),
                               "tail": round(tail, 2)})
        if has_tracks:
            sess["chunks"][-1]["tr"] = True
        sess["audio_sec"] = off + secs
        sess["last_speech"] = epoch + secs
        entries = [{"session": sess["id"], "kind": "draft", "c": cidx, "wall": round(epoch + s["start"], 2),
                    "start": round(off + s["start"], 2), "end": round(off + s["end"], 2), "text": s["text"]}
                   for s in segs]
        for e, s in zip(entries, segs):
            if s.get("ch"):
                e["ch"] = s["ch"]
        if not sess["first_words"]:
            sess["first_words"] = first_words(" ".join(e["text"] for e in entries))
        write_entries(sess["id"], entries)
        save_meta(sess)


def drop_chunk(path):
    for p in (path, path + ".me.json", path + ".st.wav", path + ".tr.wav"):
        if os.path.exists(p):
            os.remove(p)


def process_chunk(epoch, name, path, st):
    """Returns False when the STT is unreachable (stop and retry later)."""
    secs, dbfs = wav_info(path)
    if secs < 0.5 or dbfs < MIN_DBFS:
        drop_chunk(path)
        return True
    lang = get_language()
    try:
        trp = path + ".tr.wav"
        segs = stt_tracks(trp, lang, timeout=120) if os.path.exists(trp) else stt(path, lang, timeout=120)
    except Transient as e:
        S.last_error, S.stt_retry_at = str(e), time.time() + 30
        log("%s — retrying in 30 s" % e)
        return False
    except ValueError as e:
        os.makedirs(FAILED, exist_ok=True)
        os.replace(path, os.path.join(FAILED, name))
        drop_chunk(path)
        S.last_error = str(e)
        log(e)
        return True
    S.last_error = ""
    if not segs:
        drop_chunk(path)
        return True
    add_speech(epoch, name, path, secs, segs, lang, st)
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


TRACKS = ("mic", "call")   # left / right of a capture app's tracks (mic after the echo gate | call)


def split_tracks(stereo):
    """Stereo tracks file (wav/flac) → {"mic": path, "call": path}, temporary mono WAVs.
    pan, not channelsplit: that keeps FL/FR as the layout → an "extensible" WAV header the
    wave module of Python 3.9 refuses."""
    base = re.sub(r"\.(wav|flac)$", "", stereo)
    paths = {ch: "%s.%s.tmp.wav" % (base, ch) for ch in TRACKS}
    r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", stereo, "-filter_complex",
                        "[0:a]asplit[a][b];[a]pan=mono|c0=c0[L];[b]pan=mono|c0=c1[R]", "-map", "[L]", "-ar", "16000",
                        paths["mic"], "-map", "[R]", "-ar", "16000", paths["call"]],
                       capture_output=True, text=True)
    if r.returncode != 0:
        for q in paths.values():
            if os.path.exists(q):
                os.remove(q)
        raise ValueError("splitting the tracks failed: %s" % r.stderr.strip()[-200:])
    return paths


def _level(w, a, b):
    """Speech level (dB, 80th percentile of 10-ms frames) of [a, b] seconds in an open mono WAV."""
    rate, n = w.getframerate(), w.getnframes()
    i, j = max(0, int(a * rate)), min(n, int(b * rate))
    if j - i < ECHO_FRAME:
        return -120.0
    w.setpos(i)
    x = array.array("h")
    x.frombytes(w.readframes(j - i))
    f = sorted(_frames_db(x))
    return f[int(0.8 * (len(f) - 1))]


def drop_bleed(segs, mic_wav, call_wav):
    """Microphone lines without the ones that are only the call leaking into a headset's mic.
    Decided per transcribed line, not by muting audio: the own voice dips that low between
    syllables too (a level gate cost 2-9 % of it), a whole line of it never stays that quiet."""
    out = []
    try:
        with wave.open(mic_wav, "rb") as m, wave.open(call_wav, "rb") as c:
            for s in segs:
                diff = []
                for a, b, _t in s.get("words") or [[s["start"], s["end"], ""]]:
                    b = max(b, a + 0.05)
                    call = _level(c, a - 0.05, b + 0.05)
                    diff.append(_level(m, a, b) - call if call > ECHO_ACTIVE_DB else 99.0)
                if sorted(diff)[len(diff) // 2] >= -BLEED_DB:
                    out.append(s)
    except (wave.Error, EOFError, OSError) as e:
        log("crosstalk filter skipped: %s" % e)   # doubled lines are better than lost ones
        return segs
    return out


def stt_tracks(stereo, lang, timeout, only=None):
    """Transcribe the microphone and the call track of a capture app separately — overlapping
    speech stays complete and every line knows its side. Segments carry "ch"."""
    paths = split_tracks(stereo)
    try:
        segs = []
        for ch in TRACKS:
            if only and ch not in only:
                continue
            secs, dbfs = wav_info(paths[ch])
            if secs < 0.3 or dbfs < MIN_DBFS:
                continue   # nobody spoke on this side (the gated mic is silence while the call speaks)
            found = stt(paths[ch], lang, timeout)
            if ch == "mic" and found:
                found = drop_bleed(found, paths["mic"], paths["call"])
            for sg in found:
                sg["ch"] = ch
                segs.append(sg)
        segs.sort(key=lambda sg: sg["start"])
        return segs
    finally:
        for q in paths.values():
            if os.path.exists(q):
                os.remove(q)


def stt_entries(meta, audio, off0, block, rev, lang, timeout, tracks=False, only=None):
    """Transcribe audio that starts at audio-second off0 as refined lines (not yet numbered).
    tracks=True: audio is a capture app's tracks file (mic | call), each side on its own."""
    segs = stt_tracks(audio, lang, timeout, only) if tracks else stt(audio, lang, timeout)
    out = []
    for s in segs:
        e = {"session": meta["id"], "kind": "refined", "block": block, "rev": rev,
             "wall": round(audio_to_wall(meta, off0 + s["start"]), 2),
             "start": round(off0 + s["start"], 2), "end": round(off0 + s["end"], 2), "text": s["text"],
             "w": [[round(off0 + a, 2), round(off0 + b, 2), t] for a, b, t in s["words"]]}
        if s.get("ch"):
            e["ch"] = s["ch"]
        out.append(e)
    return out


def refine_range(meta, first, last):
    """Chunks [first, last) as one block. Raises Transient; [] if the STT refused it."""
    files = [os.path.join(sdir(meta["id"]), "chunks", c["file"]) for c in meta["chunks"][first:last]]
    tracks = all(c.get("tr") and os.path.exists(f + ".tr.wav") for c, f in zip(meta["chunks"][first:last], files))
    if tracks:
        files = [f + ".tr.wav" for f in files]
    tmp = os.path.join(sdir(meta["id"]), "block-%d.wav" % first)
    try:
        if not concat_wav(files, tmp):
            return []
        return stt_entries(meta, tmp, meta["chunks"][first]["off"], [first, last], meta.get("text_rev", 0),
                           meta.get("language") or DEFAULT_LANG, timeout=300, tracks=tracks)
    except ValueError as e:
        log("refine failed, keeping the drafts: %s" % e)
        return []
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def maybe_refine(st):
    if REFINE_SEC <= 0:
        return
    with LOCK:
        sess = st.session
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
        cur = st.session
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

    # a refined block covers the drafts of its chunks — per track (mic / call / mix)
    covered, replaced, blocks = set(), set(), set()
    for e in entries:
        if e.get("kind") == "refined" and e.get("rev", 0) == rev:
            if e.get("block"):
                blocks.add((e["block"][0], e["block"][1]))
                covered.update((k, e.get("ch")) for k in range(e["block"][0], e["block"][1]))
            replaced.update(e.get("replaces") or [])   # lines re-transcribed on request
    tracked = any(c.get("tr") for c in chunks)
    if tracked:   # a refined block where one side was silent still covers that side's drafts
        for b0, b1 in blocks:
            covered.update((k, ch) for k in range(b0, b1) for ch in TRACKS)
    out = []
    for e in entries:
        if e.get("kind") == "refined":
            if e.get("rev", 0) == rev and e["i"] not in replaced:
                out.append(dict(e, draft=False))
        elif (chunk_of(e), e.get("ch")) not in covered:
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
            st = stream_of(sid)
            if not st:
                return
            files = [os.path.join(sdir(sid), "chunks", c["file"]) for c in st.session["chunks"]]
        if concat_wav(files, tmp):
            write_json(os.path.join(sdir(sid), "speakers.json"), diarize(tmp, sdir(sid)))
            recognize(sdir(sid))
    except Exception as e:
        log("live diarization of %s failed: %s" % (sid, e))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
        DIAR_LOCK.release()


def speaker_for(turns, a, b, near=2.0):
    """Speaker with the largest overlap with [a, b]; turns sorted by start. Without any
    overlap (the diarizer drops very short pieces) the nearest turn within `near` s."""
    best, best_ov = None, 0.0
    near_lbl, near_d = None, near
    for s0, s1, name in turns:
        if s0 >= b + near:
            break
        ov = min(b, s1) - max(a, s0)
        if ov > best_ov:
            best, best_ov = name, ov
        elif ov <= 0 and -ov < near_d:
            near_lbl, near_d = name, -ov
    return best or near_lbl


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
    mark_dirty(sid)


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


def parse_json_reply(raw):
    """JSON object from an LLM reply; repairs the usual small slips (code fences, trailing
    commas, raw control characters inside strings)."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b < a:
        raise ValueError("LLM reply without JSON: %r" % raw[:200])
    s = t[a:b + 1]
    try:
        return json.loads(s)
    except ValueError as e:
        first = e
    s = re.sub(r",\s*([}\]])", r"\1", s)                                    # trailing commas
    # list closed too early: '..."}], {"title": …' (seen live with gemma in long summaries) —
    # inside an object a ',' after ']' must be followed by a key, never by '{'
    s = re.sub(r"\}\s*\]\s*,\s*\{", "}, {", s)
    s = re.sub(r"\}\s*\]\s*,\s*\[\s*\{", "}, {", s)   # … or reopened as a new list: '"}], [{"title"'
    s = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)', r'\1"\2"\3', s)  # unquoted keys
    try:
        return json.loads(s, strict=False)
    except ValueError:
        pos = getattr(first, "pos", 0) or 0
        raise ValueError("%s — near: %r" % (first, t[a:b + 1][max(0, pos - 60):pos + 60]))


def llm(messages, max_tokens, temperature, timeout=900, tag="AI"):
    """→ (parsed JSON object, raw reply text). One retry when the reply is cut off (more
    room) or not valid JSON (the bad reply + a short correction request are appended, so
    the prompt prefix — and with it the KV/SSD cache — stays the same)."""
    try:
        return llm_once(messages, max_tokens, temperature, timeout, tag)
    except ValueError as e:
        log("%s: %s — retrying once" % (tag, e))
        bad = getattr(e, "raw", None)
        retry = list(messages)
        if bad:
            retry += [{"role": "assistant", "content": bad},
                      {"role": "user", "content": "That reply was not valid JSON (%s). Answer again with the "
                                                  "complete reply as valid JSON only." % str(e).split(" — near")[0]}]
        return llm_once(retry, int(max_tokens * 1.5), min(temperature, 0.1), timeout, tag + " (retry)")


def llm_once(messages, max_tokens, temperature, timeout, tag):
    """Logs prompt/cached tokens: the prompts are built append-only so oMLX's paged
    KV/SSD prefix cache can reuse earlier calls."""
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
    choice = (d.get("choices") or [{}])[0]
    raw = ((choice.get("message") or {}).get("content") or "").strip()
    u = d.get("usage") or {}
    log("%s: prompt %s tokens (cached %s), reply %s" % (
        tag, u.get("prompt_tokens"), (u.get("prompt_tokens_details") or {}).get("cached_tokens"),
        u.get("completion_tokens")))
    if choice.get("finish_reason") == "length":
        raise ValueError("reply cut off at max_tokens=%d" % max_tokens)
    try:
        return parse_json_reply(raw), raw
    except ValueError as e:
        e.raw = raw
        raise


def notes_block(notes):
    out = ""
    if notes.get("agenda"):
        out += "The participants' goals and questions for this meeting:\n%s\n\n" % notes["agenda"]
    if notes.get("memo"):
        out += "The participants' notes (context, names, vocabulary):\n%s\n\n" % notes["memo"]
    return out


# Corrections run as ONE growing conversation per meeting: static system prompt, then
# batch after batch (user: lines, assistant: its exact JSON reply). Each call is the
# previous call + the new batch, so oMLX's paged KV/SSD prefix cache reuses the whole
# history. The model returns ONLY the lines it changes (most lines need nothing — writing
# them all back was the slow part). A new conversation starts when the notes or the text
# revision change, or the history passes CONV_MAX_CHARS (~8k tokens) — then it is seeded
# with a glossary of the corrections made so far, the topics and the last lines, so terms
# stay consistent without carrying the whole meeting.
CONV_MAX_CHARS = 30000
CONV_VERSION = "v2-changes-only"


def lines_system_prompt():
    p = ("You correct automatic speech recognition (ASR) output of %s, batch by batch as the meeting goes on. "
         "For every batch, first decide which topic is being discussed right now — from the earlier batches, the "
         "glossary, the participants' notes and the lines themselves (if it has not changed, repeat the previous "
         "topic text exactly) — and use that topic to judge which terms, names and numbers are plausible. Then "
         "list ONLY the numbered lines that contain clear recognition errors — misheard technical or medical "
         "terms, names, numbers, units, wrong homophones, broken words — each with 'fixed' = the whole line with "
         "just those errors corrected. Do not paraphrase, do not shorten, do not reorder, keep filler words and "
         "the speaker's own grammar. Lines you do not list stay as they are; most batches need few or no "
         "changes. Keep earlier corrections consistent (glossary)." % AI_CONTEXT)
    p += (' Answer with JSON only: {"topic": "the current topic in a few words", '
          '"changes": [{"n": 3, "fixed": "..."}]} — "changes" may be empty.')
    return p


def correction_glossary(ents, done, limit=40):
    """'heard → corrected' word pairs the AI applied so far, most frequent first."""
    from collections import Counter
    pairs = Counter()
    for e in ents:
        rec = done.get(e["i"])
        if not rec or rec.get("rejected") or not rec.get("fixed") or rec["fixed"] == e["text"]:
            continue
        for txt, orig in diff_parts(e["text"], rec["fixed"]):
            if orig and txt and len(orig) <= 40 and len(txt) <= 40:
                pairs[(orig.strip(".,;:!?"), txt.strip(".,;:!?"))] += 1
    return ["%s → %s" % p for p, _n in pairs.most_common(limit) if p[0] and p[1] and p[0] != p[1]]


def translate_system_prompt():
    tl = LANG_NAMES.get(TRANSLATE, TRANSLATE)
    return ("You translate lines of %s into %s. Translate every numbered line faithfully and completely, with "
            "correct %s technical and medical terminology; keep drug names, abbreviations and numbers; do not "
            "merge or split lines. Answer with JSON only: {\"lines\": [{\"n\": 1, \"tr\": \"...\"}]}"
            % (AI_CONTEXT, tl, tl))


def tr_map(d):
    """Line index → its translation; the last record wins and "" means "no (longer a)
    translation" (written when the user edits a line)."""
    return {r["i"]: r.get("tr") or "" for r in read_jsonl(os.path.join(d, "tr.jsonl")) if "i" in r}


def translation_of(i, trs, ai):
    t = trs[i] if i in trs else (ai.get(i) or {}).get("tr")
    return t or None


EDIT_KEY_RE = re.compile(r"^\d{1,9}@\d{1,7}\.\d{2}$")


def edit_key(i, start):
    """A line piece's identity for user edits: live index + audio start (pieces of a split
    line share the index)."""
    return "%d@%.2f" % (i, start)


def edit_map(d):
    m = {}
    for r in read_jsonl(os.path.join(d, "edits.jsonl")):
        if "k" in r:
            m[r["k"]] = r.get("text") or ""
    return {k: v for k, v in m.items() if v}


def del_map(d):
    """Line-piece key → why it is deleted ('deleted', 'cut', 'moved:<id>'); reversible —
    the last record per key wins and a restore writes del=false."""
    m = {}
    for r in read_jsonl(os.path.join(d, "deleted.jsonl")):
        if "k" in r:
            m[r["k"]] = r.get("why") or "deleted" if r.get("del") else None
    return {k: v for k, v in m.items() if v}


def set_deleted(sid, keys, deleted, why="deleted"):
    d = sdir(sid)
    with LOCK:
        append_jsonl(os.path.join(d, "deleted.jsonl"),
                     [{"k": k, "del": bool(deleted), "why": why, "ts": round(time.time())} for k in keys])
    meta = load_meta(sid)
    if meta and meta.get("status") == "done":
        write_transcripts(d, meta)
    mark_dirty(sid)


def set_edit(sid, key, text):
    d = sdir(sid)
    with LOCK:
        append_jsonl(os.path.join(d, "edits.jsonl"), [{"k": key, "text": text or None, "ts": round(time.time())}])
        append_jsonl(os.path.join(d, "tr.jsonl"), [{"i": int(key.split("@")[0]), "tr": ""}])   # stale now
    meta = load_meta(sid)
    if meta and meta.get("status") == "done":
        write_transcripts(d, meta)
    mark_dirty(sid)


# Translation is on request only, and runs outside the AI queue: each request starts
# right away (oMLX batches concurrent requests), and a long range is split into groups
# of TR_GROUP lines translated TR_PARALLEL at a time. Static system prompt = cache prefix.
TR_GROUP = 15
TR_PARALLEL = 3
TR_SEM = threading.Semaphore(TR_PARALLEL)


def translate_group(sid, group, ai, edits=None):
    def src(e):   # the user's edit of the whole line wins, then the AI correction
        return (edits or {}).get(edit_key(e["i"], e["start"])) or (ai.get(e["i"]) or {}).get("fixed") or e["text"]
    user = "Lines:\n" + "\n".join("%d. %s" % (n, src(e)) for n, e in enumerate(group, 1))
    with TR_SEM:
        res, _raw = llm([{"role": "system", "content": translate_system_prompt()}, {"role": "user", "content": user}],
                        max_tokens=300 + 200 * len(group), temperature=0.1, tag="AI translate %s" % sid)
    by_n = {}
    for x in res.get("lines") or []:
        try:
            by_n[int(x.get("n"))] = x
        except (TypeError, ValueError, AttributeError):
            pass
    return [{"i": e["i"], "tr": " ".join(str((by_n.get(n) or {}).get("tr") or "").split())}
            for n, e in enumerate(group, 1)]


def ai_translate(sid, rng):
    """Translate the lines with live index in [a, b] that have no translation yet."""
    if not TRANSLATE:
        return
    a, b = rng
    meta = load_meta(sid)
    if not meta:
        return
    d = sdir(sid)
    ai, trs, edits = ai_map(d), tr_map(d), edit_map(d)
    ents = [e for e in merged_entries(meta) if not e["draft"]]
    todo = [e for e in ents if a <= e["i"] <= b and not translation_of(e["i"], trs, ai)]
    groups = [todo[k:k + TR_GROUP] for k in range(0, len(todo), TR_GROUP)]
    results, errors = [], []

    def run(g):
        for attempt in range(3):
            try:
                recs = translate_group(sid, g, ai, edits)
                with LOCK:
                    if os.path.isdir(d):
                        append_jsonl(os.path.join(d, "tr.jsonl"), [r for r in recs if r["tr"]])
                return
            except Transient as e:
                S.ai_error = str(e)
                time.sleep(10)
            except Exception as e:
                errors.append(e)
                return

    threads = [threading.Thread(target=run, args=(g,), daemon=True) for g in groups]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    if errors:
        S.ai_error = "AI translate: %s" % errors[0]
        log("translation of %s: %d group(s) failed: %s" % (sid, len(errors), errors[0]))
    meta = load_meta(sid)
    if meta and meta.get("status") == "done":
        write_transcripts(d, meta)


def translate_async(sid, rng):
    """Start a translation now (not via the queue); the page polls ai.translating."""
    if not (AI_ON and TRANSLATE):
        return
    key = ("translate", sid, rng)
    with LOCK:
        if key in AI_PENDING:
            return
        AI_PENDING.add(key)

    def run():
        try:
            ai_translate(sid, rng)
        except Exception:
            log("translation of %s failed:\n%s" % (sid, traceback.format_exc()))
        finally:
            with LOCK:
                AI_PENDING.discard(key)

    threading.Thread(target=run, daemon=True).start()


def new_conversation(key, notes, ents, done, first_i):
    """Seed text for a fresh correction conversation (goes before the first batch)."""
    head = ""
    if notes.get("agenda") or notes.get("memo"):
        head += "Participants' notes for this meeting:\n%s\n\n" % "\n".join(
            x for x in (notes.get("agenda"), notes.get("memo")) if x)
    before = [e for e in ents if e["i"] < first_i]
    gl = correction_glossary(before, done)
    if gl:
        head += "Glossary — corrections already made in this meeting (keep them consistent):\n%s\n\n" % "; ".join(gl)
    topics = []
    for e in before:
        t = (done.get(e["i"]) or {}).get("topic")
        if t and (not topics or topics[-1] != t):
            topics.append(t)
    if topics:
        head += "Topics earlier in this meeting: %s\n\n" % "; ".join(topics[-8:])
    if before:
        head += "Last lines before this batch (already corrected, context only):\n%s\n\n" % "\n".join(
            (done.get(e["i"]) or {}).get("fixed") or e["text"] for e in before[-8:])
    return {"key": key, "head": head, "msgs": [], "chars": len(head)}


def ai_lines(sid):
    meta = load_meta(sid)
    if not meta:
        return
    d = sdir(sid)
    done = ai_map(d)
    ents = [e for e in merged_entries(meta) if not e["draft"]]
    todo = [e for e in ents if e["i"] not in done]
    if not todo:
        return
    notes = read_notes(d)
    key = "%s|%s|%s|%s" % (CONV_VERSION, meta.get("text_rev", 0), AI_CONTEXT, notes["memo"] + "\x00" + notes["agenda"])
    conv_file = os.path.join(d, "ai_conv.json")
    conv = read_json(conv_file, None)
    system = {"role": "system", "content": lines_system_prompt()}
    for k in range(0, len(todo), AI_BATCH):
        group = todo[k:k + AI_BATCH]
        if not conv or conv.get("key") != key or conv.get("chars", 0) > CONV_MAX_CHARS:
            conv = new_conversation(key, notes, ents, done, group[0]["i"])
        user = ("" if conv["msgs"] else conv["head"]) + "Batch:\n" + "\n".join(
            "%d. %s" % (n, e["text"]) for n, e in enumerate(group, 1))
        res, raw = llm([system] + conv["msgs"] + [{"role": "user", "content": user}],
                       max_tokens=250 + 120 * len(group), temperature=0.1, tag="AI lines %s" % sid)
        topic = " ".join(str(res.get("topic") or "").split())[:80] or None
        by_n = {}
        for x in (res.get("changes") if isinstance(res.get("changes"), list) else res.get("lines")) or []:
            try:
                by_n[int(x.get("n"))] = x
            except (TypeError, ValueError, AttributeError):
                pass
        recs = []
        for n, e in enumerate(group, 1):
            x = by_n.get(n, {})
            fixed = " ".join(str(x.get("fixed") or "").split())   # not listed = unchanged
            ok = bool(fixed) and fix_ok(e["text"], fixed)
            recs.append({"i": e["i"], "fixed": fixed if ok else e["text"], "rejected": bool(fixed) and not ok,
                         "topic": topic})
        if not os.path.isdir(d):
            return   # deleted meanwhile
        append_jsonl(os.path.join(d, "ai.jsonl"), recs)
        done.update({r["i"]: r for r in recs})
        conv["msgs"] += [{"role": "user", "content": user}, {"role": "assistant", "content": raw}]
        conv["chars"] += len(user) + len(raw)
        write_json(conv_file, conv)
    meta = load_meta(sid)
    if meta and meta.get("status") == "done":
        write_transcripts(d, meta)
    mark_dirty(sid)


# --- vector index (for search by meaning and the chat across all meetings) -------------------
# Each meeting is cut into passages of ~PASSAGE_WORDS words (break at topic changes), embedded
# with the gateway's `embed` alias (BGE-M3, multilingual) and stored per meeting in
# vectors.json (float32, base64) together with the embed model id (ALIAS_EMBED). Only passages
# whose text changed are embedded again; a different model id re-embeds everything. Queries:
# cosine over all passages → the gateway's `rerank` alias picks the best.

import base64
import hashlib
import heapq
import operator

GATEWAY = AI_URL.rsplit("/v1/", 1)[0]
EMBED_ID = os.environ.get("MEETINGS_EMBED_ID") or "embed"
INDEX_ON = AI_ON
PASSAGE_WORDS = 90
INDEX_DIRTY = set()
VEC_CACHE = {}   # sid → (mtime, [passages with unpacked vectors])


def gateway_post(path, body, timeout=300):
    req = Request(GATEWAY + path, data=json.dumps(body).encode("utf-8"),
                  headers={"Content-Type": "application/json", "Authorization": "Bearer sk-local"})
    try:
        with urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except HTTPError as e:
        msg = e.read()[:300].decode("utf-8", "replace")
        if e.code >= 500 or e.code == 429:
            raise Transient("gateway %s HTTP %s %s" % (path, e.code, msg))
        raise ValueError("gateway %s HTTP %s: %s" % (path, e.code, msg))
    except (URLError, socket.timeout, ConnectionError) as e:
        raise Transient("gateway not reachable (%s)" % getattr(e, "reason", e))


def embed(texts):
    out = []
    for k in range(0, len(texts), 32):
        d = gateway_post("/v1/embeddings", {"model": "embed", "input": texts[k:k + 32]})
        for item in sorted(d.get("data") or [], key=lambda x: x.get("index", 0)):
            out.append(unit(item["embedding"]))
    if len(out) != len(texts):
        raise ValueError("embed returned %d vectors for %d texts" % (len(out), len(texts)))
    return out


def rerank(query, docs, top_n):
    d = gateway_post("/v1/rerank", {"model": "rerank", "query": query, "documents": docs,
                                    "top_n": top_n, "return_documents": False})
    return [r["index"] for r in d.get("results") or []]


def vpack(v):
    return base64.b64encode(array.array("f", v).tobytes()).decode("ascii")


def vunpack(s):
    a = array.array("f")
    a.frombytes(base64.b64decode(s))
    return a


def mark_dirty(sid):
    if INDEX_ON:
        with LOCK:
            INDEX_DIRTY.add(sid)


def build_passages(meta):
    segs = [s for s in session_segments(meta) if not s["draft"]]
    day = time.strftime("%a %d %b %Y", time.localtime(meta["started"]))
    out, cur = [], None
    for s in segs:
        if cur and (cur["words"] >= PASSAGE_WORDS or (s.get("topic") and s["topic"] != cur["topic"])):
            out.append(cur)
            cur = None
        if not cur:
            cur = {"wall": s["wall"], "start": s["start"], "topic": s.get("topic") or "", "lines": [], "words": 0}
        cur["lines"].append("%s%s" % (s["speaker_plain"] + ": " if s["speaker_plain"] else "", s["text"]))
        cur["end"] = s["wall"]
        cur["words"] += len(s["text"].split())
    if cur:
        out.append(cur)
    for p in out:
        p["text"] = "\n".join(p.pop("lines"))
        p["etext"] = "Meeting %s%s\n%s" % (day, ", topic: " + p["topic"] if p["topic"] else "", p["text"])
        p["h"] = hashlib.sha1(p["etext"].encode("utf-8")).hexdigest()[:16]
        p.pop("words", None)
    return out


def index_session(sid, force=False):
    meta = load_meta(sid)
    d = sdir(sid)
    if not meta or meta.get("status") not in ("done", "live") or not os.path.isdir(d):
        return 0
    passages = build_passages(meta)
    old = read_json(os.path.join(d, "vectors.json"), {}) or {}
    cache = {} if force or old.get("model") != EMBED_ID else {c["h"]: c["v"] for c in old.get("passages") or []}
    need = [p for p in passages if p["h"] not in cache]
    if need:
        for p, v in zip(need, embed([p["etext"] for p in need])):
            cache[p["h"]] = vpack(v)
    for p in passages:
        p["v"] = cache[p["h"]]
        p.pop("etext", None)
    if os.path.isdir(d):
        write_json(os.path.join(d, "vectors.json"), {"model": EMBED_ID, "updated": time.time(), "passages": passages})
    return len(need)


def index_loop():
    """Background: (re)index meetings marked dirty; at start every meeting whose index is
    missing or was built with another embed model."""
    for m in list_sessions():
        v = read_json(os.path.join(sdir(m["id"]), "vectors.json"), {}) or {}
        if m["status"] == "done" and v.get("model") != EMBED_ID:
            mark_dirty(m["id"])
    while True:
        time.sleep(20)
        with LOCK:
            todo = sorted(INDEX_DIRTY)
            INDEX_DIRTY.clear()
        for sid in todo:
            try:
                n = index_session(sid)
                if n:
                    log("index %s: %d passages embedded" % (sid, n))
            except Transient as e:
                log("index %s: %s — later" % (sid, e))
                mark_dirty(sid)
            except Exception:
                log("index %s failed:\n%s" % (sid, traceback.format_exc()))


def load_vectors(sid):
    p = os.path.join(sdir(sid), "vectors.json")
    try:
        mt = os.path.getmtime(p)
    except OSError:
        VEC_CACHE.pop(sid, None)
        return []
    c = VEC_CACHE.get(sid)
    if c and c[0] == mt:
        return c[1]
    d = read_json(p, {}) or {}
    if d.get("model") != EMBED_ID:
        return []
    ps = []
    for x in d.get("passages") or []:
        x = dict(x)
        x["vec"] = vunpack(x.pop("v"))
        x["session"] = sid
        ps.append(x)
    VEC_CACHE[sid] = (mt, ps)
    return ps


def vsearch(query, limit=8, sid=None, pool=40):
    """Passages by meaning: cosine pre-selection, then the reranker."""
    sessions = [sid] if sid else [m["id"] for m in list_sessions()]
    allp = [p for s in sessions for p in load_vectors(s)]
    if not allp:
        return []
    qv = embed([query])[0]
    top = heapq.nlargest(pool, allp, key=lambda p: sum(map(operator.mul, qv, p["vec"])))
    try:
        order = rerank(query, [p["text"] for p in top], min(limit, len(top)))
        hits = [top[i] for i in order if 0 <= i < len(top)]
    except (Transient, ValueError) as e:
        log("rerank unavailable, cosine order used: %s" % e)
        hits = top[:limit]
    return [{k: p.get(k) for k in ("session", "wall", "end", "start", "topic", "text")} for p in hits[:limit]]


def index_status():
    ms = [m for m in list_sessions() if m["status"] == "done"]
    n, passages = 0, 0
    for m in ms:
        v = load_vectors(m["id"])
        if v:
            n += 1
            passages += len(v)
    with LOCK:
        dirty = len(INDEX_DIRTY)
    return {"model": EMBED_ID, "meetings": len(ms), "indexed": n, "passages": passages, "pending": dirty,
            "enabled": INDEX_ON}


# --- chat across all meetings ------------------------------------------------------------

def ask_all_system_prompt():
    return ("You answer questions across a collection of recorded meetings (%s). With every question you get "
            "numbered passages [#n] from those meetings (date, time, speaker, topic) — use ONLY them. Never "
            "invent facts, names, numbers, dates, results or decisions. If the passages do not answer the "
            "question, say so plainly ('I could not find this in the meetings.') and, if useful, what related "
            "things were said. Mention the meeting date when it matters. Support statements with the passage "
            "numbers in square brackets, e.g. [#2], right after the statement — at most %d per answer. Answer in "
            "the language of the question, concisely. Answer with JSON only: "
            '{"answer": "text with [#n] citations", "found": true or false}' % (AI_CONTEXT, CHAT_MAX_REFS))


def ask_all(history):
    """history: earlier turns exactly as returned by this endpoint (user turns already carry
    their passages) + the new plain question last."""
    q = history[-1]["content"]
    prev = [m["content"] for m in history[:-1] if m["role"] == "user"]
    query = q if not prev else (prev[-1].rsplit("Question: ", 1)[-1] + " " + q)
    hits = vsearch(query, limit=8)
    lines = []
    for n, h in enumerate(hits, 1):
        meta = load_meta(h["session"]) or {}
        lines.append("[#%d] Meeting %s · %s%s\n%s" % (
            n, time.strftime("%a %d %b %Y %H:%M", time.localtime(meta.get("started") or h["wall"])),
            time.strftime("%H:%M:%S", time.localtime(h["wall"])),
            " · topic: " + h["topic"] if h.get("topic") else "", h["text"]))
    turn = ("Passages:\n%s\n\nQuestion: %s" % ("\n\n".join(lines), q)) if lines else \
        "Passages: (none found)\n\nQuestion: %s" % q
    msgs = [{"role": "system", "content": ask_all_system_prompt()}] + history[:-1] + [{"role": "user", "content": turn}]
    res, raw = llm(msgs, max_tokens=900, temperature=0.2, timeout=600, tag="AI ask-all")
    answer = " ".join(str(res.get("answer") or "").split())
    answer = re.sub(r"\[#(\d+(?:\s*[,;]\s*#?\d+)+)\]",
                    lambda m: " ".join("[#%s]" % t.strip().lstrip("#") for t in re.split(r"[,;]", m.group(1))), answer)
    refs, seen = [], set()

    def sub(m):
        n = int(m.group(1))
        if not 1 <= n <= len(hits):
            return ""
        if n not in seen:
            if len(seen) >= CHAT_MAX_REFS:
                return ""
            seen.add(n)
            h = hits[n - 1]
            meta = load_meta(h["session"]) or {}
            refs.append({"t": "#%d" % n, "session": h["session"], "wall": h["wall"],
                         "label": time.strftime("%d %b %H:%M", time.localtime(h["wall"])),
                         "meeting": time.strftime("%a %d %b, %H:%M", time.localtime(meta.get("started") or h["wall"])),
                         "speaker": "", "text": h["text"][:160]})
        return "[#%d]" % n

    answer = re.sub(r"\s+([.,;:])", r"\1", re.sub(r"\[#(\d+)\]", sub, answer))
    answer = re.sub(r"\s{2,}", " ", answer).strip()
    return {"answer": answer or "(no answer)", "found": bool(res.get("found", True)), "refs": refs,
            "raw": raw, "turn": turn}


# --- MCP server for agents (anonymised, aggregated) ---------------------------------------
# POST /mcp (JSON-RPC, MCP streamable-HTTP transport, JSON responses), Bearer token. For
# agents on the LAN that plan work around the meetings. Never hands out transcripts or
# quotes. Two privacy layers: (1) the local LLM rewrites/answers with names → neutral roles
# and private matters left out (and reports the names it removed); (2) a fixed redaction
# of every known name (speaker names, voice library, names the LLM found, MEETINGS_MCP_REDACT)
# plus e-mail addresses and phone numbers.

MCP_ON = os.environ.get("MEETINGS_MCP", "0") == "1" and AI_ON
MCP_TOKEN = os.environ.get("MEETINGS_MCP_TOKEN", "")
MCP_EXTRA = [x.strip() for x in (os.environ.get("MEETINGS_MCP_REDACT") or "").split(",") if x.strip()]
MCP_NAMES = os.path.join(DATA, "mcp_names.json")
MCP_LOCK = threading.Lock()
PRIVACY_RULES = (
    "PRIVACY — the output goes to external agents: never output names of people (replace them by a neutral "
    "role such as 'the PhD candidate', 'the supervisor', 'a clinician', 'a team member'); leave out personal "
    "and private matters entirely — family, private life, where someone lives or would move, career, PhD, "
    "hiring, application or HR matters of individuals, salaries, health or circumstances of participants, "
    "opinions about colleagues, contact data; if a question asks about such matters, decline. No verbatim "
    "quotes. Keep project facts: methods, analyses, data sets, cohorts, numbers, decisions, tasks, timelines, "
    "open questions.")
PRIVATE_REPLY = ("This touches personal matters — automatic answers about them are not given. Please ask the "
                 "people involved directly.")
NO_INFO_REPLY = "There is no information about this in the meetings."
FILTER_PROMPT = (
    "You are a strict privacy filter for text that leaves the organisation for external agents. Remove every "
    "statement about individual people's personal or private matters: family, private life, where someone lives "
    "or wants to live or move, career, PhD, hiring, application or HR matters of individuals, salaries, health or "
    "personal circumstances, opinions about colleagues, contact data, and any person names. Keep project and study "
    "content unchanged (methods, analyses, data, cohorts, results, decisions, tasks with roles, timelines, open "
    "questions). Examples of statements to REMOVE completely: 'a researcher wants to do the PhD remotely from "
    "Berlin', 'the candidate does not want to move to another city', 'someone has a family', 'a team member is "
    "applying for a position', 'the student's thesis deadline'. Do not add or rephrase anything else.")


def personal_ranges(sid):
    """Wall-clock ranges of a meeting's topics that are mainly personal / HR — excluded from
    everything the MCP hands out (cached per summary version). Privacy first: a topic that
    mixes personal and project matters is excluded too."""
    d = sdir(sid)
    meta = load_meta(sid)
    summ = read_json(os.path.join(d, "summary.json"), None)
    if not meta or not summ or not (summ.get("en") or {}).get("topics"):
        return []
    cache = read_json(os.path.join(d, "mcp_private.json"), None)
    if cache and cache.get("src") == summ.get("updated"):
        return cache["ranges"]
    topics = summ["en"]["topics"]
    res, _raw = llm([{"role": "system", "content":
                      "Which of these meeting topics are about personal, private, career, PhD, hiring, application "
                      "or HR matters of individual people — fully OR partly? Answer with JSON only: "
                      "{\"personal\": [topic numbers]}"},
                     {"role": "user", "content": "\n".join("%d. %s — %s" % (n, t.get("title", ""), t.get("summary", ""))
                                                           for n, t in enumerate(topics, 1))}],
                    max_tokens=100, temperature=0.0, tag="MCP private-topics %s" % sid)
    day0 = time.localtime(meta["started"])

    def at(hhmm, end=False):
        m = re.match(r"^(\d{1,2}):(\d{2})", hhmm or "")
        if not m:
            return None
        t = time.mktime((day0.tm_year, day0.tm_mon, day0.tm_mday, int(m.group(1)), int(m.group(2)), 0, 0, 0, -1))
        return t + 59 if end else t

    ranges = []
    for n in res.get("personal") or []:
        try:
            t = topics[int(n) - 1]
        except (ValueError, TypeError, IndexError):
            continue
        a, b = at(t.get("from")), at(t.get("to") or t.get("from"), True)
        if a and b:
            ranges.append([a - 30, b + 30])
    write_json(os.path.join(d, "mcp_private.json"), {"src": summ.get("updated"), "ranges": ranges})
    if ranges:
        log("MCP %s: %d personal topic range(s) excluded" % (sid, len(ranges)))
    return ranges


def is_private(sid, wall, cache={}):
    r = cache.get(sid)
    if r is None:
        r = cache[sid] = personal_ranges(sid)
    return any(a <= wall <= b for a, b in r)


def private_answer(question, meeting_id=None):
    """Mild block for a personal question: say whether it was discussed (meeting date only,
    and to ask the people involved) or that there is nothing about it. The local model reads
    the personal passages only to answer yes/no — no content leaves."""
    try:
        hits = vsearch(question, limit=8, sid=meeting_id)
    except (Transient, ValueError):
        hits = []
    cache = {}
    private = [h for h in hits if is_private(h["session"], h["wall"], cache)]
    if private:
        material = "\n\n".join(h["text"] for h in private)[:20000]
        res, _raw = llm([{"role": "system", "content": "Does the material contain information that answers or "
                          "directly concerns the question? Answer with JSON only: {\"related\": true or false}"},
                         {"role": "user", "content": "Material:\n%s\n\nQuestion: %s" % (material, question)}],
                        max_tokens=30, temperature=0.0, tag="MCP private-check")
        if res.get("related"):
            dates = sorted({time.strftime("%Y-%m-%d", time.localtime((load_meta(h["session"]) or {}).get("started")
                                                                     or h["wall"])) for h in private})
            return ("This was discussed in the meeting%s on %s, but it concerns personal matters — automatic answers "
                    "about this are not given. Please ask the people involved directly."
                    % ("s" if len(dates) > 1 else "", ", ".join(dates)))
    return NO_INFO_REPLY


def privacy_gate(question):
    """True if a question asks about individuals' personal matters → declined before any lookup."""
    res, _raw = llm([{"role": "system", "content":
                      "Decide whether a question from an external agent asks about personal or private matters of "
                      "individual people: family, private life, where someone lives or would move, career, PhD, "
                      "hiring, application or HR matters of a person, salary, health, opinions about colleagues, or "
                      "who exactly said what. Questions about the project or study itself (methods, data, analyses, "
                      "decisions, tasks by role, timelines, open questions) are not personal. Answer with JSON only: "
                      "{\"personal\": true or false}"},
                     {"role": "user", "content": question}], max_tokens=30, temperature=0.0, tag="MCP gate")
    return bool(res.get("personal"))


def privacy_filter_text(text, tag):
    """Third layer: an independent pass over an outgoing answer."""
    if not text:
        return text
    res, _raw = llm([{"role": "system", "content": FILTER_PROMPT + " If nothing project-related remains, the answer "
                      "is exactly: '%s'. Answer with JSON only: {\"text\": \"the filtered text\"}" % PRIVATE_REPLY},
                     {"role": "user", "content": text}], max_tokens=200 + len(text) // 2, temperature=0.0, tag=tag)
    return " ".join(str(res.get("text") or "").split()) or PRIVATE_REPLY


def privacy_filter_json(obj, tag):
    res, _raw = llm([{"role": "system", "content": FILTER_PROMPT + " Return the same JSON with such list items "
                      "removed and such sentences deleted from strings (same keys). Answer with JSON only."},
                     {"role": "user", "content": json.dumps(obj, ensure_ascii=False)}],
                    max_tokens=400 + len(json.dumps(obj)) // 2, temperature=0.0, tag=tag)
    return res if isinstance(res, dict) else obj


def known_names():
    names = set(MCP_EXTRA) | set((read_json(VOICES, {}) or {}).keys()) | set(read_json(MCP_NAMES, []) or [])
    for m in list_sessions():
        names.update(v.get("name", "") for v in read_names(sdir(m["id"])).values())
    return {n for n in names if n and len(n) >= 2 and n.lower() not in ("me", "i", "we", "speaker", "you")}


def remember_names(found):
    found = {" ".join(str(x).split()) for x in (found or []) if str(x).strip()}
    if not found:
        return
    with MCP_LOCK:
        have = set(read_json(MCP_NAMES, []) or [])
        if not found <= have:
            write_json(MCP_NAMES, sorted(have | found))


def redact(text, names=None):
    if not text:
        return text
    for n in sorted(names if names is not None else known_names(), key=len, reverse=True):
        for part in {n} | ({p for p in n.split() if len(p) >= 3} if " " in n else set()):
            text = re.sub(r"(?i)(?<!\w)%s(?!\w)" % re.escape(part), "[person]", text)
    text = re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "[e-mail]", text)
    text = re.sub(r"(?<!\w)\+?\d[\d ()/.-]{8,}\d(?!\w)", lambda m: "[number]" if len(re.sub(r"\D", "", m.group(0))) >= 9 else m.group(0), text)
    return text


def redact_obj(o, names):
    if isinstance(o, str):
        return redact(o, names)
    if isinstance(o, list):
        return [redact_obj(x, names) for x in o]
    if isinstance(o, dict):
        return {k: redact_obj(v, names) for k, v in o.items()}
    return o


def mcp_brief(sid):
    """Anonymised brief of a finished meeting (from its English summary; cached per version)."""
    d = sdir(sid)
    meta = load_meta(sid)
    summ = read_json(os.path.join(d, "summary.json"), None)
    if not meta or meta.get("status") != "done" or not summ or not summ.get("en"):
        return None
    cache = read_json(os.path.join(d, "mcp_brief.json"), None)
    if cache and cache.get("src") == summ.get("updated") and cache.get("title") == meeting_title(meta):
        return redact_obj(cache["brief"], known_names())
    en = summ["en"]
    priv = personal_ranges(sid)
    day0 = time.localtime(meta["started"])

    def topic_private(t):
        m = re.match(r"^(\d{1,2}):(\d{2})", t.get("from") or "")
        if not m:
            return False
        w = time.mktime((day0.tm_year, day0.tm_mon, day0.tm_mday, int(m.group(1)), int(m.group(2)), 0, 0, 0, -1))
        return any(a <= w + 30 <= b for a, b in priv)

    src = {"title": meeting_title(meta), "summary": en.get("summary", ""),
           "topics": [t for t in en.get("topics", []) if not topic_private(t)],
           "decisions": en.get("decisions", []), "action_items": en.get("action_items", []),
           "open_questions": en.get("open_questions", []), "goals": en.get("goals", []), "notes": en.get("notes", []),
           "agenda": [{"item": a["item"], "status": a["status"], "answer": a.get("answer_en", "")}
                      for a in summ.get("agenda") or []]}
    sys_p = ("You prepare meeting minutes of %s for sharing with external planning agents. %s Rewrite the JSON "
             "below accordingly: same structure and keys, items that are purely personal are dropped, nothing new "
             "is added. Add 'names_found': every person name you removed. Answer with JSON only." % (AI_CONTEXT, PRIVACY_RULES))
    res, _raw = llm([{"role": "system", "content": sys_p},
                     {"role": "user", "content": json.dumps(src, ensure_ascii=False)}],
                    max_tokens=600 + len(json.dumps(src)) // 2, temperature=0.1, tag="MCP brief %s" % sid)
    remember_names(res.get("names_found"))
    res.pop("names_found", None)
    res = privacy_filter_json(res, "MCP brief-filter %s" % sid)   # third layer, independent pass
    brief = {"meeting_id": sid, "date": time.strftime("%Y-%m-%d", time.localtime(meta["started"])),
             "time": time.strftime("%H:%M", time.localtime(meta["started"])),
             "duration_min": round((meta.get("audio_sec") or 0) / 60),
             "title": " ".join(str(res.get("title") or "").split())[:100],
             "summary": " ".join(str(res.get("summary") or "").split()),
             "topics": [{k: " ".join(str(t.get(k) or "").split()) for k in ("title", "from", "to", "summary")}
                        for t in (res.get("topics") or []) if isinstance(t, dict)][:30]}
    for k in ("decisions", "action_items", "open_questions", "goals", "notes"):
        brief[k] = _str_list(res.get(k))
    brief["agenda"] = [{k: " ".join(str(a.get(k) or "").split()) for k in ("item", "status", "answer")}
                       for a in (res.get("agenda") or []) if isinstance(a, dict)][:30]
    write_json(os.path.join(d, "mcp_brief.json"), {"src": summ.get("updated"), "title": meeting_title(meta), "brief": brief})
    return redact_obj(brief, known_names())


def mcp_meetings(since=None, limit=50):
    names, out = known_names(), []
    for m in list_sessions():
        if m["status"] != "done":
            continue
        day = time.strftime("%Y-%m-%d", time.localtime(m["started"]))
        if since and day < since:
            continue
        summ = read_json(os.path.join(sdir(m["id"]), "summary.json"), {}) or {}
        out.append({"meeting_id": m["id"], "date": day, "time": time.strftime("%H:%M", time.localtime(m["started"])),
                    "duration_min": round((m.get("audio_sec") or 0) / 60), "title": redact(m.get("title") or "", names),
                    "topics": [redact(t.get("title", ""), names) for t in ((summ.get("en") or {}).get("topics") or [])]})
        if len(out) >= limit:
            break
    return out


def mcp_overview(since=None, limit=10):
    briefs = []
    for m in mcp_meetings(since, limit):
        b = mcp_brief(m["meeting_id"])
        if b:
            briefs.append({k: b[k] for k in ("meeting_id", "date", "title", "decisions", "action_items",
                                              "open_questions", "agenda")})
    return {"meetings": briefs, "note": "Newest first. Names are replaced by roles; private matters are left out."}


def mcp_ask(question, meeting_id=None):
    if privacy_gate(question):
        log("MCP ask: personal question — mild block")
        return {"answer": private_answer(question, meeting_id)}
    names = known_names()
    priv = {}   # per-call cache of personal ranges
    if meeting_id:
        meta = load_meta(meeting_id)
        if not meta or meta.get("status") != "done":
            return {"answer": "Unknown or unfinished meeting."}
        segs = [s for s in session_segments(meta) if not is_private(meeting_id, s["wall"], priv)]
        day = time.strftime("%Y-%m-%d", time.localtime(meta["started"]))
        material = "Meeting %s:\n%s" % (day, "\n".join(
            "[%s] %s" % (time.strftime("%H:%M", time.localtime(s["wall"])), s["text"]) for s in segs))[:150000]
    else:
        hits = [h for h in vsearch(question, limit=14) if not is_private(h["session"], h["wall"], priv)][:10]
        material = "\n\n".join("Meeting %s %s:\n%s" % (
            time.strftime("%Y-%m-%d", time.localtime((load_meta(h["session"]) or {}).get("started") or h["wall"])),
            time.strftime("%H:%M", time.localtime(h["wall"])),
            re.sub(r"(?m)^[^:\n]{1,40}: ", "", h["text"])) for h in hits) or "(nothing found)"
    sys_p = ("You answer questions of external planning agents about recorded project meetings (%s), using ONLY the "
             "material given. %s Give aggregated, factual answers (decisions, tasks, methods, numbers, status, open "
             "questions) and mention meeting dates (YYYY-MM-DD) where useful. If the material does not contain the "
             "answer, say so. Answer in English. Answer with JSON only: {\"answer\": \"...\", \"names_found\": [\"every "
             "person name in the material\"]}" % (AI_CONTEXT, PRIVACY_RULES))
    res, _raw = llm([{"role": "system", "content": sys_p},
                     {"role": "user", "content": "Material:\n%s\n\nQuestion: %s" % (material, question)}],
                    max_tokens=900, temperature=0.2, timeout=600, tag="MCP ask")
    remember_names(res.get("names_found"))
    answer = " ".join(str(res.get("answer") or "").split())
    answer = privacy_filter_text(answer, "MCP ask-filter")   # third layer, independent pass
    return {"answer": redact(answer, known_names() | names)}


MCP_TOOLS = [
    {"name": "list_meetings",
     "description": "List finished, recorded project meetings (newest first): id, date, duration, title, topics. "
                    "No content, no names.",
     "inputSchema": {"type": "object", "properties": {
         "since": {"type": "string", "description": "only meetings on/after this date, YYYY-MM-DD"},
         "limit": {"type": "integer", "description": "max meetings (default 50)"}}}},
    {"name": "meeting_brief",
     "description": "Anonymised brief of one meeting: summary, topics with times, decisions, action items, open "
                    "questions, goals and the check of the participants' own goals. People appear as roles.",
     "inputSchema": {"type": "object", "properties": {"meeting_id": {"type": "string"}}, "required": ["meeting_id"]}},
    {"name": "project_overview",
     "description": "For planning: decisions, action items and open questions across recent meetings (anonymised).",
     "inputSchema": {"type": "object", "properties": {
         "since": {"type": "string", "description": "YYYY-MM-DD"},
         "limit": {"type": "integer", "description": "max meetings (default 10)"}}}},
    {"name": "ask",
     "description": "Ask a question about the meetings (all, or one via meeting_id). Answered by a local model from "
                    "the recordings — aggregated and anonymised: no names, no quotes, no private matters.",
     "inputSchema": {"type": "object", "properties": {
         "question": {"type": "string"}, "meeting_id": {"type": "string"}}, "required": ["question"]}},
]


def mcp_call(name, args):
    lim = lambda v, d: max(1, min(int(v), 200)) if str(v or "").isdigit() else d
    since = args.get("since") if re.match(r"^\d{4}-\d{2}-\d{2}$", str(args.get("since") or "")) else None
    if name == "list_meetings":
        return mcp_meetings(since, lim(args.get("limit"), 50))
    if name == "meeting_brief":
        sid = str(args.get("meeting_id") or "")
        if not SID_RE.match(sid):
            raise ValueError("meeting_id like 2026-11-30_094433 (see list_meetings)")
        return mcp_brief(sid) or {"error": "no brief — unknown meeting, not finished, or no summary yet"}
    if name == "project_overview":
        return mcp_overview(since, lim(args.get("limit"), 10))
    if name == "ask":
        q = " ".join(str(args.get("question") or "").split())[:1000]
        if not q:
            raise ValueError("question required")
        sid = str(args.get("meeting_id") or "") or None
        if sid and not SID_RE.match(sid):
            raise ValueError("meeting_id like 2026-11-30_094433")
        return mcp_ask(q, sid)
    raise KeyError(name)


def mcp_handle(msg):
    """One JSON-RPC message → response dict, or None for notifications."""
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None   # notification (e.g. notifications/initialized)

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def err(code, text):
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": text}}

    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "meetings", "version": "1.0"},
                   "instructions": "Recorded project meetings (%s), anonymised: people appear as roles, private "
                                   "matters are left out, no transcripts. Start with list_meetings or "
                                   "project_overview; ask answers free questions." % AI_CONTEXT})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        log("MCP %s %s" % (name, ",".join(sorted(args))))
        try:
            data = mcp_call(name, args)
        except KeyError:
            return err(-32602, "unknown tool %s" % name)
        except (ValueError, Transient) as e:
            return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
        return ok({"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}],
                   "isError": False})
    return err(-32601, "method not found: %s" % method)


# --- chat about a meeting --------------------------------------------------------------
# Prompt = static system prompt → first user turn: transcript + notes + question → the
# follow-ups. A new chat on the same meeting shares the transcript prefix (KV/SSD cache),
# a follow-up shares the whole previous chat. Citations are checked against real line
# times; anything the model cites that is not a line of this meeting is dropped.

CITE_RE = re.compile(r"\[(\d{1,2}:\d{2}(?::\d{2})?)\]")
CHAT_MAX_REFS = 4


def chat_system_prompt():
    return ("You answer questions about one meeting (%s), using ONLY its transcript and the participants' notes "
            "given in the first message. Never invent facts, names, numbers, dates, results or decisions. If the "
            "transcript does not contain the answer, say so plainly (for example 'This was not discussed in the "
            "meeting.') and, if useful, what related things were said. The transcript comes from speech "
            "recognition and may contain errors; speaker names may be placeholders like 'Speaker 2'. Support "
            "statements with the exact line times from the transcript in square brackets, e.g. [10:23:45], placed "
            "right after the statement — only times that appear in the transcript, at most %d per answer. Answer "
            "in the language of the question, concisely. Answer with JSON only: "
            '{"answer": "text with [HH:MM:SS] citations", "found": true or false}' % (AI_CONTEXT, CHAT_MAX_REFS))


def ask_meeting(sid, history):
    """history = [{"role": "user"|"assistant", "content": str}, …], ending with the new
    question; assistant turns are the model's raw replies sent back by the page."""
    meta = load_meta(sid)
    if not meta:
        raise ValueError("meeting not found")
    d = sdir(sid)
    segs = session_segments(meta)
    rows, topic, by_time = [], None, {}
    for s in segs:
        if s.get("topic") and s["topic"] != topic:
            topic = s["topic"]
            rows.append("--- topic: %s ---" % topic)
        hms = time.strftime("%H:%M:%S", time.localtime(s["wall"]))
        by_time.setdefault(hms, s)
        rows.append("[%s] %s%s" % (hms, s["speaker_plain"] + ": " if s["speaker_plain"] else "", s["text"]))
    if not rows:
        raise ValueError("this meeting has no text yet")
    notes = read_notes(d)
    head = "Transcript:\n%s\n\n" % "\n".join(rows)
    if len(head) > 150000 and INDEX_ON:
        # very long meeting (> ~40k tokens): the passages most relevant to the first question
        # instead of everything (the first turn stays fixed, so follow-ups keep the cache)
        try:
            hits = vsearch(history[0]["content"], limit=14, sid=sid)
            keep = sorted({k for h in hits for k, s in enumerate(segs) if h["wall"] - 1 <= s["wall"] <= h["end"] + 1})
            head = ("Transcript excerpts (the meeting is long — the passages most relevant to the question):\n%s\n\n"
                    % "\n".join("[%s] %s%s" % (time.strftime("%H:%M:%S", time.localtime(segs[k]["wall"])),
                                                segs[k]["speaker_plain"] + ": " if segs[k]["speaker_plain"] else "",
                                                segs[k]["text"]) for k in keep))
        except (Transient, ValueError) as e:
            log("chat %s: no excerpts (%s), using the start of the transcript" % (sid, e))
            head = head[:150000] + "\n…\n\n"
    if notes["agenda"] or notes["memo"]:
        head += "Participants' notes:\n%s\n\n" % "\n".join(x for x in (notes["agenda"], notes["memo"]) if x)
    msgs = [{"role": "system", "content": chat_system_prompt()}]
    for k, m in enumerate(history):
        content = m["content"]
        if k == 0:
            content = head + "Question: " + content
        msgs.append({"role": m["role"], "content": content})
    res, raw = llm(msgs, max_tokens=900, temperature=0.2, timeout=600, tag="AI chat %s" % sid)
    answer = " ".join(str(res.get("answer") or "").split())

    walls = sorted((s["wall"], hms, s) for hms, s in by_time.items())
    refs, seen = [], {}

    def resolve(t):
        if t in by_time:
            return t, by_time[t]
        hh, mm, ss = (t.split(":") + ["0"])[:3]
        try:
            day0 = time.localtime(meta["started"])
            target = time.mktime((day0.tm_year, day0.tm_mon, day0.tm_mday, int(hh), int(mm), int(ss), 0, 0, -1))
        except (ValueError, OverflowError):
            return None, None
        best = min(walls, key=lambda w: abs(w[0] - target), default=None)
        if best and abs(best[0] - target) <= 90:
            return best[1], best[2]
        return None, None

    def sub(m):
        t, s = resolve(m.group(1))
        if not s:
            return ""   # cited a time that is not a line of this meeting — drop it
        if t not in seen:
            if len(seen) >= CHAT_MAX_REFS:
                return ""
            seen[t] = len(seen)
            refs.append({"t": t, "wall": s["wall"], "speaker": s["speaker_plain"], "text": s["text"][:160]})
        return "[%s]" % t

    # "[10:25:17, 10:32:18]" → "[10:25:17] [10:32:18]" (the model sometimes groups citations)
    answer = re.sub(r"\[(\d{1,2}:\d{2}(?::\d{2})?(?:\s*[,;]\s*\d{1,2}:\d{2}(?::\d{2})?)+)\]",
                    lambda m: " ".join("[%s]" % t.strip() for t in re.split(r"[,;]", m.group(1))), answer)
    answer = re.sub(r"\s+([.,;:])", r"\1", CITE_RE.sub(sub, answer))
    answer = re.sub(r"\(\s*\)|\s{2,}", " ", answer).strip()
    return {"answer": answer or "(no answer)", "found": bool(res.get("found", True)), "refs": refs, "raw": raw}


def _str_list(v):
    return [" ".join(str(x).split()) for x in (v if isinstance(v, list) else []) if str(x).strip()][:20]


def summary_system_prompt(with_tr):
    """Static (cache prefix): instructions + output format; nothing meeting-specific."""
    langs = ["en"] + ([TRANSLATE] if TRANSLATE and with_tr else [])
    # Example items, not empty lists: with "[]" in the format the model tends to copy the
    # empty list (seen live: a 55-min meeting came back with no decisions/action items).
    one = ('{"summary": "3-6 sentences", "topics": [{"title": "...", "from": "HH:MM", "to": "HH:MM", '
           '"summary": "1-3 sentences"}], "goals": ["goal the meeting names"], '
           '"decisions": ["what was agreed or decided"], "open_questions": ["question left unanswered"], '
           '"action_items": ["who does what (by when, if said)"], "notes": ["other important point, number or name"]}')
    fmt = ('{"title": "what the meeting was about, at most 8 words", '
           + ", ".join('"%s": %s' % (l, one) for l in langs)
           + ', "agenda": [{"n": 1, "status": "discussed | partly | open", "time": "HH:MM or empty", '
           + ", ".join('"answer_%s": "..."' % l for l in langs) + "}]}")
    p = ("You write the minutes of %s. Use only what the transcript and the participants' notes say — never "
         "invent facts, numbers, names or results. The transcript comes from speech recognition and may contain "
         "errors; speaker names may be placeholders like 'Speaker 2'; '--- topic: … ---' lines mark where an "
         "assistant saw the topic change (a hint, merge or split topics as the content requires). "
         "Write the minutes in %s%s. 'title' = a short, specific title of what the meeting was about (no date, "
         "no 'Meeting about'). 'topics' = the meeting's topics in the order they came up, each with its "
         "time range and what was said about it. 'goals' = goals the meeting itself names. 'decisions' = "
         "everything agreed, chosen or settled, also small practical ones ('we use relative scaling', 'we "
         "meet again on Monday'). 'action_items' = every task someone takes on or is asked to do — 'I will…', "
         "'can you…', 'let's…', 'next step is…' — with the person if known (name or speaker label). "
         "'open_questions' = questions raised but not answered. 'notes' = other important facts, numbers, "
         "names. Go through the WHOLE transcript for these lists; each item is one short sentence; a list is "
         "empty only if the transcript really has nothing for it. 'agenda' = one entry per numbered goal/question of the participants (empty "
         "list if they gave none): status 'discussed' (clearly covered), 'partly', or 'open' (not covered yet); "
         "time = when it was mainly discussed; answer = what was said or decided about it in one or two "
         "sentences (empty if open). Answer with JSON only, in this format:\n%s"
         % (AI_CONTEXT, " and ".join(LANG_NAMES.get(l, l) for l in langs),
            " — the %s part is a faithful translation of the English part" % LANG_NAMES.get(TRANSLATE, TRANSLATE)
            if len(langs) > 1 else "", fmt))
    return p, langs


def ai_summary_translate(sid):
    """On request: translate the finished English summary (not the meeting) into
    MEETINGS_TRANSLATE — a few hundred words, so seconds; content identical to the English."""
    if not TRANSLATE:
        return
    d = sdir(sid)
    summ = read_json(os.path.join(d, "summary.json"), None)
    if not summ or not summ.get("en"):
        meta = load_meta(sid)
        ai_summary(sid, "final" if meta and meta.get("status") == "done" else "live")
        summ = read_json(os.path.join(d, "summary.json"), None)
        if not summ or not summ.get("en"):
            return
    tl = LANG_NAMES.get(TRANSLATE, TRANSLATE)
    src_updated = summ.get("updated")
    src = dict(summ["en"])
    src["agenda"] = [{"n": n, "answer": a.get("answer_en", "")} for n, a in enumerate(summ.get("agenda") or [], 1)]
    sys_p = ("You translate the minutes of %s from English into %s. Translate every string value faithfully, "
             "with correct %s medical terminology; keep names, numbers, abbreviations and times (HH:MM) "
             "unchanged; keep the JSON structure and keys exactly; do not add, drop, merge or reorder items. "
             "Answer with JSON only." % (AI_CONTEXT, tl, tl))
    body = json.dumps(src, ensure_ascii=False)
    res, _raw = llm([{"role": "system", "content": sys_p}, {"role": "user", "content": body}],
                    max_tokens=600 + len(body), temperature=0.1, tag="AI summary-translate %s" % sid)
    summ = read_json(os.path.join(d, "summary.json"), None) or summ   # a newer English version may have
    # arrived meanwhile — the translation is attached to it and tr_updated marks it as older
    t = {"summary": " ".join(str(res.get("summary") or "").split()), "topics": []}
    for x in (res.get("topics") if isinstance(res.get("topics"), list) else [])[:30]:
        if isinstance(x, dict) and str(x.get("title") or "").strip():
            t["topics"].append({k: " ".join(str(x.get(k) or "").split())[:400 if k == "summary" else 80]
                                for k in ("title", "from", "to", "summary")})
    for k in SUMMARY_KEYS:
        t[k] = _str_list(res.get(k))
    summ[TRANSLATE] = t
    by_n = {}
    for x in res.get("agenda") or []:
        try:
            by_n[int(x.get("n"))] = x
        except (TypeError, ValueError, AttributeError):
            pass
    for n, a in enumerate(summ.get("agenda") or [], 1):
        a["answer_" + TRANSLATE] = " ".join(str((by_n.get(n) or {}).get("answer") or "").split())
    summ["langs"] = ["en", TRANSLATE]
    summ["tr_updated"] = src_updated
    if not os.path.isdir(d):
        return
    write_json(os.path.join(d, "summary.json"), summ)
    meta = load_meta(sid)
    if meta:
        write_summary_md(d, meta, summ, read_notes(d))


def ai_summary(sid, mode):
    """mode: 'live' (every few minutes) / 'final' (end of the meeting) — English only. The
    translation is a separate, on-request step over the summary (ai_summary_translate)."""
    final = mode.startswith("final")
    meta = load_meta(sid)
    if not meta:
        return
    d = sdir(sid)
    segs = session_segments(meta)
    if not segs:
        return
    # Prompt order for the prefix cache: static system prompt → transcript (only grows
    # between runs) → notes/goals (may be edited) → the one line that differs live/final.
    rows, topic = [], None
    for s in segs:
        if s.get("topic") and s["topic"] != topic:
            topic = s["topic"]
            rows.append("--- topic: %s ---" % topic)
        rows.append("[%s] %s%s" % (time.strftime("%H:%M", time.localtime(s["wall"])),
                                   (s["speaker_plain"] + ": ") if s["speaker_plain"] else "", s["text"]))
    text = "\n".join(rows)
    if len(text) > 150000:
        text = "…\n" + text[-150000:]
    notes = read_notes(d)
    agenda = agenda_items(notes["agenda"])
    sys_p, langs = summary_system_prompt(False)
    user = "Transcript:\n%s\n\n" % text
    if notes["memo"]:
        user += "The participants' notes (context, names, vocabulary):\n%s\n\n" % notes["memo"]
    user += ("The participants' own goals and questions:\n%s\n\n" % "\n".join(
        "%d. %s" % (n, a) for n, a in enumerate(agenda, 1)) if agenda else "The participants gave no goals or questions.\n\n")
    user += "The meeting has ended." if final else "The meeting is still running — this is the state so far."
    res, _raw = llm([{"role": "system", "content": sys_p}, {"role": "user", "content": user}],
                    max_tokens=4000 * len(langs) + 250 * len(agenda), temperature=0.3, timeout=1500,
                    tag="AI summary %s" % sid)
    out = {"updated": time.time(), "final": final, "langs": langs, "agenda": [],
           "title": " ".join(str(res.get("title") or "").split()).strip(" .\"'")[:80]}
    if final and out["title"]:   # the AI's title of a finished meeting (a manual one wins)
        update_meta(sid, ai_title=out["title"])
    for l in langs:
        p = res.get(l) if isinstance(res.get(l), dict) else {}
        out[l] = {"summary": " ".join(str(p.get("summary") or "").split()), "topics": []}
        for t in (p.get("topics") if isinstance(p.get("topics"), list) else [])[:30]:
            if isinstance(t, dict) and str(t.get("title") or "").strip():
                out[l]["topics"].append({k: " ".join(str(t.get(k) or "").split())[:400 if k == "summary" else 80]
                                         for k in ("title", "from", "to", "summary")})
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
    prev = read_json(os.path.join(d, "summary.json"), {}) or {}
    if TRANSLATE and TRANSLATE in langs:
        out["tr_updated"] = out["updated"]
    elif TRANSLATE and prev.get(TRANSLATE):
        # English-only live update: keep the last translation (older state, shown with its time)
        out[TRANSLATE] = prev[TRANSLATE]
        out["langs"] = langs + [TRANSLATE]
        out["tr_updated"] = prev.get("tr_updated") or prev.get("updated")
        old = {a.get("item"): a for a in prev.get("agenda") or []}
        for a in out["agenda"]:
            a["answer_" + TRANSLATE] = (old.get(a["item"]) or {}).get("answer_" + TRANSLATE, "")
    write_json(os.path.join(d, "summary.json"), out)
    write_summary_md(d, meta, out, notes)


AI_PRIO = {"lines": 0, "translate": 1, "trsum": 1, "summary": 2}


def ai_enqueue(kind, sid, arg=None):
    """kind 'lines' (corrections), 'translate' (arg = (first_i, last_i)), 'summary'
    (arg = 'live' | 'tr' | 'final'). One queue, one job at a time (one LLM)."""
    if not AI_ON or (kind == "translate" and not TRANSLATE):
        return
    key = (kind, sid, arg)
    with LOCK:
        if key in AI_PENDING:
            return
        AI_PENDING.add(key)
    AI_Q.put((AI_PRIO[kind], next(AI_SEQ), key))


def ai_busy(sid, kind):
    with LOCK:
        return [k[2] for k in AI_PENDING if k[0] == kind and k[1] == sid]


def ai_loop():
    while True:
        _p, _s, key = AI_Q.get()
        kind, sid, arg = key
        try:
            if kind == "lines":
                ai_lines(sid)
            elif kind == "translate":
                ai_translate(sid, arg)
            elif kind == "trsum":
                ai_summary_translate(sid)
            else:
                ai_summary(sid, arg)
            S.ai_error = ""
        except Transient as e:
            S.ai_error = str(e)
            log("AI %s for %s: %s — retrying in 30 s" % (kind, sid, e))
            time.sleep(30)
            with LOCK:
                AI_PENDING.discard(key)
            ai_enqueue(kind, sid, arg)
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


SENT_END_RE = re.compile(r"[.?!…][\"')\]]*$")


def _map_index(ops, k, n):
    """Position in the corrected word list that corresponds to original word k."""
    for tag, i1, i2, j1, j2 in ops:
        if i1 <= k < i2:
            return j1 + (k - i1) if tag == "equal" else j1
    return n


def split_entry(e, label_of, fixed, tr):
    """A refined line spoken by more than one person (Parakeet does not cut at speaker
    changes): split it at sentence borders where the diarization changes speaker, using
    the stt's word timestamps. The AI-corrected text is cut at the matching word via a
    word alignment; a translation is cut per sentence when the sentence counts match.
    Returns None when the line stays whole."""
    words = e.get("w")
    if not words or len(words) < 4 or not label_of:
        return None
    sents, cur = [], []
    for k, w in enumerate(words):
        cur.append(k)
        if SENT_END_RE.search(w[2]):
            sents.append(cur)
            cur = []
    if cur:
        sents.append(cur)
    if len(sents) < 2:
        return None
    groups = []   # [label, word indices, sentence indices]
    for si, s in enumerate(sents):
        lbl = label_of(words[s[0]][0], words[s[-1]][1])
        if groups and (lbl is None or groups[-1][0] == lbl):
            groups[-1][1].extend(s)
            groups[-1][2].append(si)
        else:
            groups.append([lbl, list(s), [si]])
    if len(groups) < 2:
        return None
    orig = [w[2] for w in words]
    fx = fixed.split() if fixed else orig
    ops = difflib.SequenceMatcher(None, [norm_word(x) for x in orig], [norm_word(x) for x in fx],
                                  autojunk=False).get_opcodes()
    tr_sents = re.split(r"(?<=[.?!…])\s+", tr.strip()) if tr else []
    pieces = []
    for g, (lbl, idx, sidx) in enumerate(groups):
        a, b = idx[0], idx[-1] + 1
        ja = 0 if g == 0 else _map_index(ops, a, len(fx))
        jb = len(fx) if g == len(groups) - 1 else _map_index(ops, b, len(fx))
        if tr is None:
            ptr = None
        elif len(tr_sents) == len(sents):
            ptr = " ".join(tr_sents[i] for i in sidx)
        else:
            ptr = tr if g == 0 else ""   # cannot cut it: whole translation on the first piece
        pieces.append({"start": words[a][0], "end": words[b - 1][1], "orig": " ".join(orig[a:b]),
                       "text": " ".join(fx[ja:jb]) or " ".join(orig[a:b]), "label": lbl, "tr": ptr})
    return pieces


def session_segments(meta, include_deleted=False):
    """The meeting's lines as shown/exported. Deleted lines (block delete, cut, moved by a
    split) are left out unless include_deleted (the page's edit mode shows them)."""
    d = sdir(meta["id"])
    turns, _c = load_turns(d)
    names = read_names(d)
    ai = ai_map(d)
    trs = tr_map(d)
    edits = edit_map(d)
    dels = del_map(d)
    me = load_me(d)   # capture-app meetings: where the user's own microphone dominates → "Me"
    out = []
    entries = merged_entries(meta)
    # Someone else in the room may also reach the microphone: "Me" is only the voice that the
    # diarization finds most often on the microphone; other voices there keep their own label.
    me_spk = None
    if me and turns:
        from collections import Counter
        on_mic = Counter()
        for e in entries:
            if not e["draft"] and is_me(me, e["start"], e["end"]):
                on_mic[speaker_for(turns, e["start"], e["end"])] += e["end"] - e["start"]
        on_mic.pop(None, None)
        me_spk = on_mic.most_common(1)[0][0] if on_mic else None

    def label_of(a, b):
        spk = speaker_for(turns, a, b) if turns else None
        if me and is_me(me, a, b) and (spk is None or me_spk is None or spk == me_spk):
            return "Me"
        return spk

    # Calls transcribed per track: the side is known. Call-track lines are never "Me"; mic-track
    # lines are "Me" — unless the diarization finds a voice there that lives (almost) only on the
    # microphone track and is not the main one: someone else in the room keeps their own label.
    tracked = any(e.get("ch") for e in entries)
    mic_t, call_t = {}, {}
    if tracked and turns:
        for e in entries:
            spk = speaker_for(turns, e["start"], e["end"]) if not e["draft"] and e.get("ch") else None
            if spk:
                tgt = mic_t if e["ch"] == "mic" else call_t
                tgt[spk] = tgt.get(spk, 0.0) + e["end"] - e["start"]
        if mic_t:
            me_spk = max(mic_t, key=mic_t.get)
    call_turns = [t for t in turns if t[2] != me_spk] if tracked else turns

    def label_mic(a, b):
        spk = speaker_for(turns, a, b) if turns else None
        if spk and spk != me_spk and mic_t.get(spk, 0.0) >= 5 and mic_t.get(spk, 0.0) > 2 * call_t.get(spk, 0.0):
            return spk
        return "Me"

    remote = [k for k in sorted(call_t, key=call_t.get, reverse=True) if k != me_spk]

    def label_call(a, b):
        # both talking at once: the diarization (on the mix) may give the overlap to "Me" —
        # the call track is never "Me", so take the nearest other voice, else the main remote one
        if not call_turns:
            return None
        return speaker_for(call_turns, a, b) or speaker_for(call_turns, a, b, near=60.0) or (remote[0] if remote else None)

    def labeler(e):
        ch = e.get("ch")
        if ch == "mic":
            return label_mic
        if ch == "call":
            return label_call
        return label_of if (turns or me) else None

    def add(e, start, end, orig, text, tr, topic, lbl):
        key = edit_key(e["i"], start)
        why = dels.get(key) if not e["draft"] else None
        if why and not include_deleted:
            return
        edited = key in edits and not e["draft"]
        if edited:
            text = edits[key]   # the user's own correction wins over the AI's
        parts = None
        if text != orig:
            parts = diff_parts(orig, text)
            if all(p[1] is None for p in parts):
                parts = None
        out.append({"i": e["i"], "k": key, "wall": round(audio_to_wall(meta, start), 2) if start != e["start"] else e["wall"],
                    "start": start, "end": end, "text": text, "parts": parts, "edited": edited, "tr": tr,
                    "deleted": why,
                    "topic": topic, "draft": e["draft"], "label": lbl, "speaker": display_name(names, lbl),
                    "speaker_plain": display_name(names, lbl, False),
                    "auto": bool(lbl and names.get(lbl, {}).get("auto"))})

    for e in entries:
        a = None if e["draft"] else ai.get(e["i"])
        tr, topic, fixed = None, None, None
        if a or e["i"] in trs:
            tr = translation_of(e["i"], trs, ai)
        if a:
            topic = a.get("topic") or None
            if a.get("fixed") and not a.get("rejected"):
                fixed = a["fixed"]
        lf = labeler(e)
        pieces = None if e["draft"] else split_entry(e, lf, fixed, tr)
        if pieces:
            for p in pieces:
                add(e, p["start"], p["end"], p["orig"], p["text"], p["tr"], topic, p["label"])
        else:
            add(e, e["start"], e["end"], e["text"], fixed or e["text"], tr, topic,
                lf(e["start"], e["end"]) if lf else None)
    return out


def write_transcripts(d, meta):
    segs = session_segments(meta)
    head = "Meeting %s\n\n" % time.strftime("%Y-%m-%d %H:%M", time.localtime(meta["started"]))

    def body(pick):
        out, topic = [], None
        for s in segs:
            if s.get("topic") and s["topic"] != topic:
                topic = s["topic"]
                out.append("\n— %s —\n" % topic)
            out.append("[%s] %s%s\n" % (time.strftime("%H:%M:%S", time.localtime(s["wall"])),
                                        s["speaker_plain"] + ": " if s["speaker_plain"] else "", pick(s)))
        return head + "".join(out)

    write_text(os.path.join(d, "transcript.txt"), body(lambda s: s["text"]))
    if TRANSLATE and any(s["tr"] for s in segs):   # translations exist only on request
        write_text(os.path.join(d, "transcript.%s.txt" % TRANSLATE),
                   body(lambda s: s["tr"] or "(%s) %s" % ("not translated", s["text"])))
    write_text(os.path.join(d, "transcript.srt"), "".join(
        "%d\n%s --> %s\n%s%s\n\n" % (k, srt_time(s["start"]), srt_time(max(s["end"], s["start"] + 0.5)),
                                     s["speaker_plain"] + ": " if s["speaker_plain"] else "", s["text"])
        for k, s in enumerate(segs, 1)))


SUMMARY_TITLES = {
    "en": {"summary": "Summary", "goals": "Goals", "decisions": "Decisions", "open_questions": "Open questions",
           "action_items": "Action items", "notes": "Notes", "agenda": "Your goals and questions",
           "topics": "Topics"},
    "ru": {"summary": "Кратко", "goals": "Цели", "decisions": "Решения", "open_questions": "Открытые вопросы",
           "action_items": "Задачи", "notes": "Заметки", "agenda": "Ваши цели и вопросы", "topics": "Темы"},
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
        if p.get("topics"):
            md += ["### " + tt["topics"], ""]
            for t in p["topics"]:
                span = "–".join(x for x in (t.get("from"), t.get("to")) if x)
                md.append("- **%s**%s%s" % (t["title"], " (%s)" % span if span else "",
                                            " — " + t["summary"] if t.get("summary") else ""))
            md.append("")
        for k in SUMMARY_KEYS:
            if p.get(k):
                md += ["### " + tt[k], ""] + ["- " + x for x in p[k]] + [""]
    write_text(os.path.join(d, "summary.md"), "\n".join(md))


def clip_wav(sid, start, end, pad=0.5, max_len=180, suffix="", whole="audio.flac"):
    """WAV bytes of audio-seconds [start, end] (+pad on both sides, at most max_len s).
    suffix/whole: another file of the same timeline (".tr.wav" / "tracks.flac")."""
    meta = load_meta(sid)
    if not meta:
        return None
    d = sdir(sid)
    start, end = max(0.0, start - pad), end + pad
    end = min(end, start + max_len)
    files = [(c, os.path.join(d, "chunks", c["file"] + suffix)) for c in meta.get("chunks") or []
             if c.get("file") and c["off"] < end and c["off"] + c["dur"] > start]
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
    flac = os.path.join(d, whole)
    if os.path.exists(flac):
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-ss", "%.2f" % start,
                            "-t", "%.2f" % (end - start), "-i", flac, "-f", "wav", "-"],
                           capture_output=True, timeout=60)
        if r.returncode == 0 and r.stdout:
            return r.stdout
    return None


# --- finishing / re-transcribing ----------------------------------------------------

def concat_flac(files, out, d, sid):
    lst = os.path.join(d, "concat.txt")
    with open(lst, "w") as f:
        for p in files:
            f.write("file '%s'\n" % p.replace("'", "'\\''"))
    tmp = out[:-5] + ".tmp.flac"
    r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                        "-i", lst, "-c:a", "flac", tmp], capture_output=True, text=True)
    if r.returncode == 0:
        os.replace(tmp, out)
    else:
        log("ffmpeg concat failed for %s (%s): %s" % (sid, os.path.basename(out), r.stderr.strip()[-300:]))
    os.remove(lst)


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
        concat_flac(files, flac, d, sid)
    # 2a. capture apps: the transcribed tracks (mic after the echo gate | call), for re-transcribing
    tracks = os.path.join(d, "tracks.flac")
    tfiles = [p + ".tr.wav" for p in files]
    if tfiles and not os.path.exists(tracks) and all(os.path.exists(p) for p in tfiles):
        concat_flac(tfiles, tracks, d, sid)
    # 2b. capture apps: both channels on the same timeline (only if every chunk has its copy)
    stereo = os.path.join(d, "stereo.flac")
    sfiles = [p + ".st.wav" for p in files]
    if KEEP_STEREO and sfiles and not os.path.exists(stereo) and all(os.path.exists(p) for p in sfiles):
        concat_flac(sfiles, stereo, d, sid)
    # 3. optional: the whole meeting once more in one piece (always when there are no blocks)
    if (FINAL_PASS or REFINE_SEC <= 0) and os.path.exists(flac):
        try:
            rev = meta.get("text_rev", 0) + 1
            src, tr = (tracks, True) if os.path.exists(tracks) else (flac, False)
            ents = stt_entries(meta, src, 0.0, [0, len(meta.get("chunks", []))], rev, lang,
                               timeout=max(900, int(meta.get("audio_sec", 0))), tracks=tr)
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
    mark_dirty(sid)
    ai_enqueue("lines", sid)
    ai_enqueue("summary", sid, "final")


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
            tracks = os.path.join(d, "tracks.flac")
            src, tr = (tracks, True) if os.path.exists(tracks) else (flac, False)
            ents = stt_entries(meta, src, 0.0, [0, len(meta.get("chunks", []))], rev, lang,
                               timeout=max(900, int(meta.get("audio_sec", 0))), tracks=tr)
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
    ai_enqueue("summary", sid, "final")


# --- uploaded recordings (iPhone voice memos, mp3, wav, …) ------------------------------

UPLOADS = os.path.join(DATA, "uploads")
UPLOAD_MAX = 4 * 1024 ** 3
IMPORT_SEM = threading.Semaphore(1)


def start_import(path, filename, end_epoch, lang):
    """Create the meeting right away (status 'processing') and import in the background."""
    probe = subprocess.run([FFMPEG, "-hide_banner", "-i", path], capture_output=True, text=True)
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", probe.stderr)
    secs = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0
    if not m:
        raise ValueError("not an audio file ffmpeg can read")
    started = (end_epoch - secs) if end_epoch else time.time() - secs
    with LOCK:
        sid = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(started))
        while os.path.exists(sdir(sid)):
            started += 1
            sid = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(started))
        os.makedirs(sdir(sid))
        meta = {"id": sid, "started": started, "ended": started + secs, "last_speech": started + secs,
                "audio_sec": round(secs, 3), "language": lang, "status": "processing", "progress": "queued",
                "final": False, "first_words": "", "source": "upload", "filename": filename[:200],
                "upload_path": path, "chunks": [{"file": None, "wall": started, "off": 0.0, "dur": round(secs, 3)}],
                "refined_upto": 1, "text_rev": 0}
        save_meta(meta)
    threading.Thread(target=import_upload, args=(sid,), daemon=True).start()
    log("upload %s → meeting %s (%.0f s)" % (filename, sid, secs))
    return sid


def import_upload(sid):
    with IMPORT_SEM:
        d = sdir(sid)
        meta = read_json(os.path.join(d, "meta.json"))
        if not meta or meta.get("status") != "processing":
            return

        def progress(p):
            meta["progress"] = p
            save_meta(meta)

        src, flac, wav = meta.get("upload_path"), os.path.join(d, "audio.flac"), os.path.join(d, "import.wav")
        try:
            progress("converting")
            r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-vn", "-ac", "1",
                                "-ar", "16000", "-c:a", "pcm_s16le", wav], capture_output=True, text=True)
            if r.returncode != 0:
                raise ValueError("ffmpeg: " + r.stderr.strip()[-300:])
            subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", wav, "-c:a", "flac", flac],
                           check=True, capture_output=True)
            secs, _db = wav_info(wav)
            meta["audio_sec"], meta["chunks"][0]["dur"] = round(secs, 3), round(secs, 3)
            meta["ended"] = meta["last_speech"] = meta["started"] + secs
            progress("transcribing")
            for attempt in range(3):
                try:
                    ents = stt_entries(meta, flac, 0.0, [0, 1], 0, meta.get("language") or DEFAULT_LANG,
                                       timeout=max(900, int(secs)))
                    break
                except Transient as e:
                    if attempt == 2:
                        raise
                    log("import %s: %s — retrying" % (sid, e))
                    time.sleep(30)
            with LOCK:
                write_entries(sid, ents)
            if SPEAKERS:
                progress("finding speakers")
                try:
                    with DIAR_LOCK:
                        write_json(os.path.join(d, "speakers.json"), diarize(wav, d))
                    recognize(d)
                except Exception as e:
                    log("diarization of upload %s failed: %s" % (sid, e))
            meta["first_words"] = first_words(" ".join(e["text"] for e in ents))
            meta["status"], meta["final"] = "done", True
            meta.pop("progress", None)
            save_meta(meta)
            write_transcripts(d, meta)
            ai_enqueue("lines", sid)
            ai_enqueue("summary", sid, "final")
            log("upload %s imported: %d lines" % (sid, len(ents)))
        except Exception as e:
            log("import of %s failed:\n%s" % (sid, traceback.format_exc()))
            meta["status"], meta["error"] = "failed", str(e)[:300]
            meta.pop("progress", None)
            save_meta(meta)
        finally:
            for p in (wav, src):
                if p and os.path.exists(p):
                    os.remove(p)


def search(q, limit=200):
    """Case-insensitive search in the (corrected/edited) text and translations of all
    meetings, newest first."""
    ql, hits = q.lower(), []
    for m in list_sessions():
        meta = load_meta(m["id"])
        if not meta:
            continue
        for s in session_segments(meta):
            if ql in s["text"].lower() or (s["tr"] and ql in s["tr"].lower()):
                hits.append({"session": m["id"], "started": meta["started"], "wall": s["wall"],
                             "speaker": s["speaker_plain"], "text": s["text"][:400],
                             "tr": s["tr"][:400] if s["tr"] and ql in s["tr"].lower() else None,
                             "title": meta.get("filename") or meta.get("first_words") or ""})
                if len(hits) >= limit:
                    return hits
    return hits


def cut_meeting(sid, key, undo=False):
    """Mark every line from the piece `key` to the end as deleted ('cut'), or undo it."""
    meta = load_meta(sid)
    if not meta:
        return 0
    d = sdir(sid)
    segs = session_segments(meta, include_deleted=True)
    if undo:
        keys = [s["k"] for s in segs if s["deleted"] == "cut"]
        set_deleted(sid, keys, False, "cut")
    else:
        t0 = next((s["start"] for s in segs if s["k"] == key), None)
        if t0 is None:
            return 0
        keys = [s["k"] for s in segs if s["start"] >= t0 - 0.01 and not s["draft"] and not s["deleted"]]
        set_deleted(sid, keys, True, "cut")
    ai_enqueue("summary", sid, "final")
    log("meeting %s: %s %d lines" % (sid, "cut undone for" if undo else "cut", len(keys)))
    return len(keys)


def split_meeting(sid, key):
    """Everything from the piece `key` onward becomes a new meeting (two meetings recorded
    as one): audio, lines, AI corrections, translations, edits, speakers and names move
    along on a shifted timeline. In the original these lines stay, marked 'moved:<new>'
    (restorable). Returns the new meeting's id."""
    with FINAL_SEM:
        d = sdir(sid)
        meta = read_json(os.path.join(d, "meta.json"))
        flac = os.path.join(d, "audio.flac")
        if not meta or meta.get("status") != "done" or not os.path.exists(flac):
            raise ValueError("only finished meetings with audio can be split")
        segs = session_segments(meta, include_deleted=True)
        t0 = next((s["start"] for s in segs if s["k"] == key), None)
        if t0 is None:
            raise ValueError("line not found")
        wall0 = audio_to_wall(meta, t0)
        with LOCK:
            nsid = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(wall0))
            w = wall0
            while os.path.exists(sdir(nsid)):
                w += 1
                nsid = time.strftime("%Y-%m-%d_%H%M%S", time.localtime(w))
            nd = sdir(nsid)
            os.makedirs(nd)
        r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", "%.3f" % t0, "-i", flac,
                            "-c:a", "flac", os.path.join(nd, "audio.flac")], capture_output=True, text=True)
        if r.returncode != 0:
            shutil.rmtree(nd, ignore_errors=True)
            raise ValueError("ffmpeg: " + r.stderr.strip()[-200:])
        for fn in ("stereo.flac", "tracks.flac"):
            if os.path.exists(os.path.join(d, fn)):
                r = subprocess.run([FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-ss", "%.3f" % t0,
                                    "-i", os.path.join(d, fn), "-c:a", "flac", os.path.join(nd, fn)],
                                   capture_output=True, text=True)
                if r.returncode != 0:
                    log("split %s: %s copy failed: %s" % (sid, fn, r.stderr.strip()[-200:]))
        me = []
        for rec in read_jsonl(os.path.join(d, "me.jsonl")):   # 'Me' loudness profile, shifted
            off, k = rec.get("off", 0.0), 0
            if off + len(rec.get("mic") or []) * 0.1 <= t0:
                continue
            if off < t0:
                k = int((t0 - off) / 0.1)
            me.append(dict(rec, mic=rec["mic"][k:], call=(rec.get("call") or [])[k:],
                           off=round(max(0.0, off + k * 0.1 - t0), 3)))
        if me:
            append_jsonl(os.path.join(nd, "me.jsonl"), me)
        chunks = []
        for c in meta.get("chunks") or []:
            if c["off"] + c["dur"] <= t0:
                continue
            nc = dict(c, file=None)
            if c["off"] < t0:
                nc.update(wall=c["wall"] + (t0 - c["off"]), off=0.0, dur=round(c["off"] + c["dur"] - t0, 3))
            else:
                nc["off"] = round(c["off"] - t0, 3)
            chunks.append(nc)
        dur = max(0.0, meta.get("audio_sec", 0) - t0)
        nmeta = {"id": nsid, "started": wall0, "ended": meta.get("ended") or meta.get("last_speech"),
                 "last_speech": meta.get("last_speech"), "audio_sec": round(dur, 3),
                 "language": meta.get("language"), "status": "done", "final": True, "first_words": "",
                 "chunks": chunks, "refined_upto": len(chunks), "text_rev": 0, "split_from": sid}
        # lines (current text) from t0 on; a line that starts before t0 keeps only its later words
        moved = []   # (old entry, new entry)
        for e in merged_entries(meta):
            if e["draft"] or e["end"] <= t0 + 0.01:
                continue
            ws = [x for x in (e.get("w") or []) if x[0] >= t0 - 0.01]
            if e["start"] < t0 - 0.01:
                if not ws:
                    continue
                text, start, end = " ".join(x[2] for x in ws), ws[0][0], e["end"]
                whole = False
            else:
                text, start, end, whole = e["text"], e["start"], e["end"], True
            moved.append((e, whole, {"session": nsid, "kind": "refined", "block": None, "rev": 0,
                                     "wall": round(audio_to_wall(meta, start), 2), "start": round(start - t0, 2),
                                     "end": round(end - t0, 2), "text": text,
                                     "w": [[round(a - t0, 2), round(b - t0, 2), t] for a, b, t in ws]}))
        with LOCK:
            write_entries(nsid, [n for _e, _w, n in moved])
        imap = {e["i"]: n["i"] for e, whole, n in moved if whole}
        ai = ai_map(d)
        append_jsonl(os.path.join(nd, "ai.jsonl"),
                     [dict(ai[o], i=n) for o, n in imap.items() if o in ai])
        trs = tr_map(d)
        append_jsonl(os.path.join(nd, "tr.jsonl"), [{"i": n, "tr": trs[o]} for o, n in imap.items() if trs.get(o)])
        edits = []
        for k, v in edit_map(d).items():
            i, st = k.split("@")
            if int(i) in imap and float(st) >= t0 - 0.01:
                edits.append({"k": edit_key(imap[int(i)], float(st) - t0), "text": v})
        append_jsonl(os.path.join(nd, "edits.jsonl"), edits)
        turns, cents = load_turns(d)
        write_json(os.path.join(nd, "speakers.json"),
                   {"turns": [[round(max(0.0, a - t0), 2), round(b - t0, 2), l] for a, b, l in turns if b > t0],
                    "centroids": cents})
        for f in ("names.json", "memo.txt"):
            if os.path.exists(os.path.join(d, f)):
                shutil.copy(os.path.join(d, f), os.path.join(nd, f))
        nmeta["first_words"] = first_words(" ".join(n["text"] for _e, _w, n in moved))
        save_meta(nmeta)
        write_transcripts(nd, nmeta)
        # the original ends where the new one begins
        keys = [s["k"] for s in segs if s["start"] >= t0 - 0.01 and not s["deleted"]]
        append_jsonl(os.path.join(d, "deleted.jsonl"),
                     [{"k": k, "del": True, "why": "moved:" + nsid, "ts": round(time.time())} for k in keys])
        meta["ended"] = wall0
        meta.setdefault("split_to", []).append(nsid)
        save_meta(meta)
        write_transcripts(d, meta)
    log("meeting %s split at %.1f s → new meeting %s (%d lines)" % (sid, t0, nsid, len(moved)))
    mark_dirty(sid)
    mark_dirty(nsid)
    ai_enqueue("lines", nsid)
    ai_enqueue("summary", sid, "final")
    ai_enqueue("summary", nsid, "final")
    return nsid


REBLOCK_PENDING = set()


def reblock(sid, a, b, lang):
    """Transcribe the lines with index in [a, b] again in another language (on request,
    e.g. a passage in Russian inside an English meeting). The new lines carry
    'replaces' = the old indices; the AI corrects them like any other line."""
    try:
        meta = load_meta(sid)
        if not meta:
            return
        d = sdir(sid)
        ents = [e for e in merged_entries(meta) if not e["draft"] and a <= e["i"] <= b]
        if not ents:
            return
        start, end = min(e["start"] for e in ents), max(e["end"] for e in ents)
        chs = {e.get("ch") for e in ents}
        tracks = None not in chs   # lines of a capture-app call: transcribe their side(s) only
        data = (clip_wav(sid, start, end, pad=0.15, max_len=1800, suffix=".tr.wav", whole="tracks.flac")
                if tracks else None)
        if not data:
            tracks = False
            data = clip_wav(sid, start, end, pad=0.15, max_len=1800)
        if not data:
            log("reblock %s: no audio for %.1f–%.1f" % (sid, start, end))
            return
        tmp = os.path.join(d, "reblock-%d.wav" % a)
        with open(tmp, "wb") as f:
            f.write(data)
        try:
            new = stt_entries(meta, tmp, max(0.0, start - 0.15), None, meta.get("text_rev", 0), lang,
                              timeout=max(300, int(end - start) * 2), tracks=tracks,
                              only=chs if tracks else None)
        finally:
            os.remove(tmp)
        for n in new:
            n["replaces"] = [e["i"] for e in ents]
        with LOCK:
            write_entries(sid, new)
        log("meeting %s: lines %d–%d re-transcribed as %s (%d → %d lines)" % (sid, a, b, lang, len(ents), len(new)))
        ai_enqueue("lines", sid)
        meta = load_meta(sid)
        if meta and meta.get("status") == "done":
            write_transcripts(d, meta)
    except Exception:
        log("reblock %s failed:\n%s" % (sid, traceback.format_exc()))
    finally:
        with LOCK:
            REBLOCK_PENDING.discard((sid, a, b))


def list_sessions():
    out = []
    try:
        names = os.listdir(SESSIONS)
    except OSError:
        return out
    with LOCK:
        live = {s["id"]: dict(s) for s in live_sessions()}
    for n in names:
        if not SID_RE.match(n):
            continue
        meta = live.get(n) or read_json(os.path.join(sdir(n), "meta.json"))
        if not meta:
            continue
        row = {k: meta.get(k) for k in ("id", "started", "ended", "audio_sec", "status", "final",
                                        "first_words", "language", "source", "filename", "progress", "stream")}
        row["title"] = meeting_title(meta)
        out.append(row)
    out.sort(key=lambda m: m["started"] or 0, reverse=True)
    return out


# --- background loops -------------------------------------------------------

CLIENT_SILENT_SEC = 180   # a capture app that sent nothing for this long has gone away


def worker_tick():
    room = get_stream("room")
    cap = capture_status()["state"]
    with LOCK:
        if room.capture_prev == "recording" and cap == "no-mic":
            request_end("mic unplugged", room)
        room.capture_prev = cap
        streams = list(STREAMS.values())
    if time.time() >= S.stt_retry_at:
        # the oldest ready chunk over all streams first (fair when two record at once)
        ready = sorted((ep, n, p, st) for st in streams for ep, n, p in ready_chunks(st)[:1])
        if ready:
            ep, n, p, st = ready[0]
            ok = process_chunk(ep, n, p, st)
            if ok:
                maybe_refine(st)
            return ok
    now = time.time()
    with LOCK:
        for st in streams:
            if st.end_at is not None and now >= st.end_at:
                st.end_at = None
                request_end("call ended", st)
            sess = st.session
            if st.end_cutoff is not None:
                if not any(ep < st.end_cutoff for ep, _n, _p in spool_chunks(st)):
                    if sess and sess["started"] < st.end_cutoff:
                        end_session(st.end_reason, st)
                    st.end_cutoff = None
            elif sess and now - sess["last_speech"] > GAP_SEC:
                end_session("silence", st)
            elif (sess and st.name != "room" and st.last_seen and now - st.last_seen > CLIENT_SILENT_SEC
                  and not spool_chunks(st)):
                end_session("capture app silent", st)
            sess = st.session
            if AI_ON and sess:
                mark = sess.get("refined_upto", 0)
                if now - st.last_summary_enq >= SUMMARY_MIN * 60 and mark > st.summary_mark:
                    st.last_summary_enq, st.summary_mark = now, mark
                    ai_enqueue("summary", sess["id"], "live")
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
                    if m["status"] != "done" or (m["ended"] or m["started"] or 0) >= cutoff:
                        continue
                    for fn in ("audio.flac", "stereo.flac", "tracks.flac"):
                        flac = os.path.join(sdir(m["id"]), fn)
                        if os.path.exists(flac):
                            os.remove(flac)
                            log("%s of %s removed (older than %d days)" % (fn, m["id"], RETENTION_DAYS))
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
    get_stream("room")
    for name in (os.listdir(INGEST) if os.path.isdir(INGEST) else []):   # capture apps seen before
        if STREAM_RE.match(name) and name != "room":
            get_stream(name)
    resume = {}   # stream → meta
    for m in sorted(list_sessions(), key=lambda m: m["started"] or 0):
        meta = read_json(os.path.join(sdir(m["id"]), "meta.json"))
        if not meta or meta.get("status") not in ("live", "finalizing"):
            continue
        st = get_stream(meta.get("stream") or "room")
        if meta.get("status") == "live" and time.time() - meta.get("last_speech", 0) <= GAP_SEC:
            if st.name in resume:
                st.session = resume[st.name]
                end_session("superseded", st)
            resume[st.name] = meta
        else:
            st.session = meta
            end_session("restart", st)
    for name, meta in resume.items():
        get_stream(name).session = meta
        log("resuming meeting %s (%s)" % (meta["id"], name))
        ai_enqueue("lines", meta["id"])
    for m in list_sessions():   # uploads a restart interrupted
        if m["status"] == "processing":
            meta = read_json(os.path.join(sdir(m["id"]), "meta.json")) or {}
            if meta.get("upload_path") and os.path.exists(meta["upload_path"]):
                threading.Thread(target=import_upload, args=(m["id"],), daemon=True).start()
            else:
                meta.update(status="failed", error="upload lost by a restart — please upload again")
                meta.pop("progress", None)
                save_meta(meta)
    for m in list_sessions():   # finished meetings whose AI work a restart interrupted
        if m["status"] == "done" and AI_ON:
            d = sdir(m["id"])
            if os.path.exists(os.path.join(d, "live.jsonl")) and not os.path.exists(os.path.join(d, "summary.json")):
                ai_enqueue("lines", m["id"])
                ai_enqueue("summary", m["id"], "final")


# --- web ----------------------------------------------------------------------

# The page lives in meetings-ui.html next to this file (installed to libexec by setup.sh) and is
# read on every request, so a UI change needs no daemon restart.
UI_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "meetings-ui.html")


# Recorder apps for other computers (clients/windows, clients/macos), copied here after a build.
DOWNLOADS = os.path.join(DATA, "downloads")
DOWNLOAD_RE = re.compile(r"^MeetingRecorder[A-Za-z0-9._-]*\.(exe|zip)$")
HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}(:\d{1,5})?$")


def list_downloads():
    out = []
    for name in sorted(os.listdir(DOWNLOADS) if os.path.isdir(DOWNLOADS) else []):
        path = os.path.join(DOWNLOADS, name)
        if DOWNLOAD_RE.match(name) and os.path.isfile(path):
            out.append({"name": name, "size": os.path.getsize(path), "mtime": os.path.getmtime(path),
                        "kind": "windows" if name.endswith(".exe") else "mac"})
    return out


def bonjour_name():
    """This Mac's Bonjour host name (System Settings → Sharing → Local hostname), e.g. Macs-Mac-Studio."""
    try:
        out = subprocess.run(["/usr/sbin/scutil", "--get", "LocalHostName"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
        return out if re.match(r"^[A-Za-z0-9-]{1,63}$", out) else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def mac_install_script(host):
    """One-line install for a Mac: curl … | bash. curl sets no quarantine flag, so the ad-hoc
    signed app opens without the Gatekeeper 'unidentified developer' block. The app gets the
    address it was installed from plus fallbacks (home.arpa DNS name and Bonjour .local name)."""
    host = host if host and HOST_RE.match(host) else "mac.home.arpa:%d" % PORT
    server = "http://" + host
    alts = ["http://mac.home.arpa:%d" % PORT]
    bj = bonjour_name()
    if bj:
        alts.append("http://%s.local:%d" % (bj, PORT))
    fallbacks = [u for u in alts if u.lower() != server.lower()]
    fb_json = json.dumps(fallbacks)
    return ("""#!/bin/bash
# Meeting Recorder for macOS — installs into ~/Applications and starts it.
set -euo pipefail
server="%s"
fallbacks='%s'
app="$HOME/Applications/Meeting Recorder.app"
tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
echo "downloading from $server ..."
curl -fsSL "$server/download/MeetingRecorder-mac.zip" -o "$tmp/app.zip"
pkill -x MeetingRecorder 2>/dev/null && sleep 1 || true
mkdir -p "$HOME/Applications"
rm -rf "$app"
ditto -x -k "$tmp/app.zip" "$HOME/Applications"
xattr -dr com.apple.quarantine "$app" 2>/dev/null || true
cfg="$HOME/Library/Application Support/MeetingRecorder/config.json"
mkdir -p "$(dirname "$cfg")"
if ! { [ -f "$cfg" ] && plutil -replace server -string "$server" "$cfg" 2>/dev/null \\
       && plutil -replace fallbacks -json "$fallbacks" "$cfg" 2>/dev/null; }; then
  printf '{\\n  "server" : "%%s",\\n  "fallbacks" : %%s\\n}\\n' "$server" "$fallbacks" > "$cfg"
fi
open "$app"
echo "Meeting Recorder installed: look for the microphone icon in the menu bar."
echo "Server: $server (fallbacks: $fallbacks)"
echo "Allow 'Microphone', 'System Audio Recording' and 'Local Network' when macOS asks."
""" % (server, fb_json))


def page():
    try:
        with open(UI_FILE, "rb") as f:
            return f.read()
    except OSError:
        return b"<!doctype html><meta charset=utf-8><title>Meetings</title><p>meetings-ui.html is missing."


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
                return self.send(200, page(), "text/html; charset=utf-8")
            if p == "/api/status":
                return self.send(200, self.status())
            if p == "/api/sessions":
                return self.send(200, list_sessions())
            if p == "/api/next":
                return self.send(200, read_json(NEXT, {}) or {"memo": "", "agenda": ""})
            if p == "/api/search":
                q = " ".join((q.get("q") or [""])[0].split())[:100]
                if len(q) < 2:
                    return self.send(200, {"exact": [], "related": []})
                exact, related = search(q), []
                if INDEX_ON and len(q) >= 3:
                    try:
                        have = {(h["session"], round(h["wall"])) for h in exact}
                        for h in vsearch(q, limit=8):
                            if (h["session"], round(h["wall"])) not in have:
                                meta = load_meta(h["session"]) or {}
                                related.append(dict(h, started=meta.get("started"), title=meeting_title(meta)))
                    except (Transient, ValueError) as e:
                        log("search by meaning unavailable: %s" % e)
                return self.send(200, {"exact": exact, "related": related})
            if p == "/api/index":
                return self.send(200, index_status())
            if p == "/mcp":   # no server-initiated stream; POST only
                return self.send(405, {"error": "use POST"}, extra={"Allow": "POST"})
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
            if p == "/api/downloads":
                return self.send(200, list_downloads())
            if p == "/download/install-mac.sh":
                return self.send(200, mac_install_script(self.headers.get("Host")).encode("utf-8"), "text/plain; charset=utf-8")
            m = re.match(r"^/download/([A-Za-z0-9][A-Za-z0-9._-]{0,80})$", p)
            if m and DOWNLOAD_RE.match(m.group(1)):
                return self.download(m.group(1))
            m = re.match(r"^/files/([0-9_-]+)/([a-z.]+)$", p)
            if m and SID_RE.match(m.group(1)) and m.group(2) in FILES:
                return self.file(m.group(1), m.group(2))
            self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def upload(self):
        # Raw body (no multipart). The custom X-Requested-With header makes a cross-site
        # browser request need a CORS preflight, which this server never answers.
        if self.headers.get("X-Requested-With") != "meetings":
            return self.send(403, {"error": "missing X-Requested-With"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > UPLOAD_MAX:
            return self.send(413, {"error": "empty or too large (max 4 GB)"})
        from urllib.parse import unquote
        name = os.path.basename(unquote(self.headers.get("X-Filename") or "recording")) or "recording"
        ext = (os.path.splitext(name)[1].lower() or ".bin")[:8]
        try:
            end = float(self.headers.get("X-File-Date") or 0) / 1000.0 or None
        except ValueError:
            end = None
        if end and not (946684800 < end < time.time() + 86400):
            end = None
        lang = str(self.headers.get("X-Language") or get_language()).lower()
        if not LANG_RE.match(lang):
            lang = get_language()
        os.makedirs(UPLOADS, exist_ok=True)
        path = os.path.join(UPLOADS, uuid.uuid4().hex + re.sub(r"[^.a-z0-9]", "", ext))
        left = n
        with open(path, "wb") as f:
            while left > 0:
                buf = self.rfile.read(min(left, 1 << 20))
                if not buf:
                    break
                f.write(buf)
                left -= len(buf)
        if left:
            os.remove(path)
            return self.send(400, {"error": "upload interrupted"})
        try:
            sid = start_import(path, name, end, lang)
        except Exception as e:
            if os.path.exists(path):
                os.remove(path)
            return self.send(400, {"error": str(e)})
        return self.send(200, {"id": sid})

    def mcp(self):
        """MCP streamable-HTTP endpoint (JSON responses only, no SSE stream)."""
        import hmac
        if not MCP_ON:
            return self.send(404, {"error": "MCP is off (MEETINGS_MCP=0)"})
        auth = self.headers.get("Authorization", "")
        if not MCP_TOKEN or not hmac.compare_digest(auth.encode(), ("Bearer " + MCP_TOKEN).encode()):
            return self.send(401, {"error": "Authorization: Bearer <MEETINGS_MCP_TOKEN> required"},
                             extra={"WWW-Authenticate": "Bearer"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            msg = json.loads(self.rfile.read(n) or b"null")
        except ValueError:
            return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
        if isinstance(msg, list):
            out = [r for r in (mcp_handle(m) for m in msg if isinstance(m, dict)) if r]
        elif isinstance(msg, dict):
            out = mcp_handle(msg)
        else:
            return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
        if not out:
            return self.send(202, b"", "application/json")
        self.send(200, out)

    def ingest(self, end=False):
        """Capture apps (Teams calls on a PC/Mac): POST /api/ingest?source=<name>&start=<epoch ms>
        with a WAV chunk — 16-bit, 2 channels (left = the user's microphone, right = the call
        audio), any rate. Stored as a mono mix at 16 kHz (call audio + microphone; when the
        microphone carries the call again — loudspeakers — that echo is removed, see
        mix_chunk), a loudness profile per 100 ms for the 'Me' labels and, with
        KEEP_STEREO, both channels (→ stereo.flac).
        POST /api/ingest/end?source=<name>: the call ended (sent after the last chunk); takes
        effect after INGEST_END_GRACE unless new chunks arrive."""
        q = parse_qs(urlparse(self.path).query)
        name = (q.get("source") or [""])[0]
        if self.headers.get("X-Requested-With") != "meetings":
            return self.send(403, {"error": "missing X-Requested-With"})
        if not STREAM_RE.match(name) or name == "room":
            return self.send(400, {"error": "source = letters, digits, _ . - (not 'room')"})
        st = get_stream(name)
        if end:
            # not at once: Teams opens the microphone before/while joining, so a "call" can end
            # and start again within seconds — a new chunk within the grace continues the meeting
            st.last_seen = time.time()
            with LOCK:
                open_ = bool(st.session or spool_chunks(st))
                if open_:
                    st.end_at = time.time() + INGEST_END_GRACE
            return self.send(200, {"ending": open_, "after_sec": INGEST_END_GRACE if open_ else 0})
        try:
            start = float((q.get("start") or ["0"])[0]) / 1000.0
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return self.send(400, {"error": "start (epoch ms) and a body required"})
        if not (946684800 < start < time.time() + 3600) or not 0 < n <= 64 * 1024 * 1024:
            return self.send(400, {"error": "bad start or size"})
        data = self.rfile.read(n)
        try:
            with wave.open(io.BytesIO(data), "rb") as w:
                ch, width, rate = w.getnchannels(), w.getsampwidth(), w.getframerate()
                frames = w.readframes(w.getnframes())
        except (wave.Error, EOFError) as e:
            return self.send(400, {"error": "not a WAV: %s" % e})
        if width != 2 or ch not in (1, 2) or not 8000 <= rate <= 96000:
            return self.send(400, {"error": "need 16-bit PCM, 1 or 2 channels"})
        mono, prof, stereo, tracks = mix_chunk(frames, ch, rate, st, start)
        stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(start))
        path = os.path.join(st.spool, stamp + ".wav")
        k = 0
        while os.path.exists(path):   # same second twice (rare): next second
            k += 1
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(start + k))
            path = os.path.join(st.spool, stamp + ".wav")
        if prof:
            write_json(path + ".me.json", prof)
        for suffix, data in ((".st.wav", stereo), (".tr.wav", tracks)):
            if data:
                with wave.open(path + ".part2", "wb") as w:
                    w.setnchannels(2)
                    w.setsampwidth(2)
                    w.setframerate(16000)
                    w.writeframes(data)
                os.replace(path + ".part2", path + suffix)
        tmp = path + ".part"
        with wave.open(tmp, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(mono)
        os.replace(tmp, path)
        with LOCK:
            st.end_at = None   # the call goes on (or a new one started within the grace)
        st.last_seen = time.time()
        return self.send(200, {"stored": stamp})

    def do_POST(self):
        p = urlparse(self.path).path.rstrip("/")
        if p == "/mcp":
            return self.mcp()
        if p == "/api/ingest":
            return self.ingest()
        if p == "/api/ingest/end":
            return self.ingest(end=True)
        if p == "/api/upload":
            return self.upload()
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
        if p == "/api/end":   # {"session": id} ends that meeting, else the room's
            st = stream_of(str(body.get("session") or "")) or get_stream("room")
            return self.send(200, {"ending": request_end("ended on the web page", st)})
        if p == "/api/next":
            write_json(NEXT, {"memo": str(body.get("memo", ""))[:20000], "agenda": str(body.get("agenda", ""))[:20000]})
            return self.send(200, {"saved": True})
        if p == "/api/reindex":
            if not INDEX_ON:
                return self.send(409, {"error": "AI is off (MEETINGS_AI=0)"})

            def run():
                for m in list_sessions():
                    if m["status"] == "done":
                        try:
                            index_session(m["id"], force=True)
                        except Exception as e:
                            log("reindex %s: %s" % (m["id"], e))
                log("index rebuilt (%s)" % EMBED_ID)
            threading.Thread(target=run, daemon=True).start()
            return self.send(200, {"started": True})
        if p == "/api/ask_all":
            if not INDEX_ON:
                return self.send(409, {"error": "AI is off (MEETINGS_AI=0)"})
            hist = body.get("history")
            if (not isinstance(hist, list) or not hist or len(hist) > 30
                    or any(not isinstance(m, dict) or m.get("role") not in ("user", "assistant")
                           or not isinstance(m.get("content"), str) for m in hist)
                    or hist[-1]["role"] != "user"):
                return self.send(400, {"error": "history = [{role, content}, …] ending with the question"})
            try:
                return self.send(200, ask_all([{"role": m["role"], "content": m["content"][:20000]} for m in hist]))
            except Transient as e:
                return self.send(503, {"error": str(e)})
            except ValueError as e:
                return self.send(400, {"error": str(e)})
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
            if not re.match(r"^(Speaker \d{1,3}|Me)$", label):
                return self.send(400, {"error": "label must be 'Speaker N' or 'Me'"})
            set_speaker_name(sid, label, name)
            return self.send(200, {"label": label, "name": name})
        if action == "title":
            title = " ".join(str(body.get("title") or "").split())[:80]
            update_meta(sid, title_manual=title or None)   # empty = back to the AI's title
            mark_dirty(sid)
            return self.send(200, {"title": title or meta.get("ai_title") or ""})
        if action == "ask":
            if not AI_ON:
                return self.send(409, {"error": "AI is off (MEETINGS_AI=0)"})
            hist = body.get("history")
            if (not isinstance(hist, list) or not hist or len(hist) > 30
                    or any(not isinstance(m, dict) or m.get("role") not in ("user", "assistant")
                           or not isinstance(m.get("content"), str) for m in hist)
                    or hist[-1]["role"] != "user"):
                return self.send(400, {"error": "history = [{role, content}, …] ending with the question"})
            hist = [{"role": m["role"], "content": m["content"][:6000]} for m in hist]
            try:
                return self.send(200, ask_meeting(sid, hist))
            except Transient as e:
                return self.send(503, {"error": str(e)})
            except ValueError as e:
                return self.send(400, {"error": str(e)})
        if action == "lines":   # delete / restore line pieces (a block)
            keys = [str(k) for k in (body.get("keys") or []) if EDIT_KEY_RE.match(str(k))][:2000]
            if not keys:
                return self.send(400, {"error": "keys required"})
            set_deleted(sid, keys, bool(body.get("deleted", True)), "deleted")
            return self.send(200, {"changed": len(keys)})
        if action == "cut":
            key = str(body.get("k", ""))
            if not body.get("undo") and not EDIT_KEY_RE.match(key):
                return self.send(400, {"error": "k required"})
            return self.send(200, {"changed": cut_meeting(sid, key, bool(body.get("undo")))})
        if action == "split":
            key = str(body.get("k", ""))
            if not EDIT_KEY_RE.match(key):
                return self.send(400, {"error": "k required"})
            try:
                return self.send(200, {"id": split_meeting(sid, key)})
            except ValueError as e:
                return self.send(409, {"error": str(e)})
        if action == "reblock":
            lang = str(body.get("language", "")).lower()
            try:
                a, b = int(body.get("from")), int(body.get("to"))
            except (TypeError, ValueError):
                return self.send(400, {"error": "from/to must be line indices"})
            if not LANG_RE.match(lang):
                return self.send(400, {"error": "language must be a two-letter code or auto"})
            with LOCK:
                if (sid, a, b) in REBLOCK_PENDING:
                    return self.send(200, {"started": False})
                REBLOCK_PENDING.add((sid, a, b))
            threading.Thread(target=reblock, args=(sid, a, b, lang), daemon=True).start()
            return self.send(200, {"started": True})
        if action == "edit":
            key = str(body.get("k", ""))
            text = " ".join(str(body.get("text") or "").split())[:4000]
            if not EDIT_KEY_RE.match(key):
                return self.send(400, {"error": "k must be '<line>@<start>'"})
            set_edit(sid, key, text)
            return self.send(200, {"k": key, "text": text})
        if action == "summarize":
            if not AI_ON:
                return self.send(409, {"error": "AI is off (MEETINGS_AI=0)"})
            if body.get("translate"):
                if not TRANSLATE:
                    return self.send(409, {"error": "translation is off (MEETINGS_TRANSLATE empty)"})
                ai_enqueue("trsum", sid)
                return self.send(200, {"queued": "translate summary"})
            mode = "final" if meta.get("status") == "done" else "live"
            ai_enqueue("summary", sid, mode)
            return self.send(200, {"queued": mode})
        if action == "translate":
            if not (AI_ON and TRANSLATE):
                return self.send(409, {"error": "translation is off (MEETINGS_TRANSLATE empty)"})
            try:
                rng = (int(body.get("from", 0)), int(body.get("to", 10 ** 12)))
            except (TypeError, ValueError):
                return self.send(400, {"error": "from/to must be line indices"})
            translate_async(sid, rng)
            return self.send(200, {"started": list(rng)})
        if action == "retranscribe":
            lang = str(body.get("language", "")).lower()
            if not LANG_RE.match(lang):
                return self.send(400, {"error": "language must be a two-letter code or auto"})
            if meta.get("status") != "done" or not os.path.exists(os.path.join(sdir(sid), "audio.flac")):
                return self.send(409, {"error": "only finished meetings with audio can be re-transcribed"})
            threading.Thread(target=retranscribe, args=(sid, lang), daemon=True).start()
            return self.send(200, {"started": True})
        if action == "delete":
            if meta.get("status") not in ("done", "failed"):
                return self.send(409, {"error": "meeting is still running"})
            shutil.rmtree(sdir(sid), ignore_errors=True)
            VEC_CACHE.pop(sid, None)
            log("meeting %s deleted" % sid)
            return self.send(200, {"deleted": sid})
        self.send(404, {"error": "not found"})

    def status(self):
        now = time.time()
        with LOCK:
            room = get_stream("room")
            sess = room.session
            cur = ({"id": sess["id"], "started": sess["started"], "audio_sec": sess["audio_sec"],
                    "last_speech": sess["last_speech"]} if sess else None)
            # capture apps (Teams calls on a PC/Mac): active = sent a chunk within the last minute
            clients = [{"name": st.name, "active": bool(st.last_seen and now - st.last_seen < 60),
                        "last_seen": st.last_seen or None,
                        "session": st.session["id"] if st.session else None,
                        "started": st.session["started"] if st.session else None,
                        "audio_sec": st.session["audio_sec"] if st.session else 0}
                       for st in STREAMS.values() if st.name != "room"]
            backlog = sum(len(spool_chunks(st)) for st in STREAMS.values())
        return {"capture": capture_status(), "mic_access": read_text(os.path.join(RUN, "mic_access")) or "unknown",
                "paused": is_paused(), "room_capture": ROOM_CAPTURE, "language": get_language(), "languages": LANGS, "session": cur,
                "clients": clients, "backlog": backlog, "error": S.last_error, "ai_error": S.ai_error,
                "gap_min": GAP_SEC // 60, "translate": TRANSLATE, "ai": AI_ON}

    def session_detail(self, sid):
        meta = load_meta(sid)
        if not meta:
            return self.send(404, {"error": "not found"})
        d = sdir(sid)
        files = [f for f in FILES if os.path.exists(os.path.join(d, f))]
        public = {k: meta.get(k) for k in ("id", "started", "ended", "audio_sec", "status", "final", "language",
                                           "source", "filename", "progress", "error", "split_from", "split_to",
                                           "ai_title", "title_manual")}
        public["title"] = meeting_title(meta)
        segs = session_segments(meta, include_deleted=True)
        for s in segs:
            s.pop("speaker_plain", None)
        notes = read_notes(d)
        self.send(200, {"meta": public, "segments": segs, "files": files, "memo": notes["memo"],
                        "agenda": notes["agenda"], "summary": read_json(os.path.join(d, "summary.json")),
                        "ai": {"enabled": AI_ON, "translate": TRANSLATE, "summary_min": SUMMARY_MIN,
                               "summary_busy": bool(ai_busy(sid, "summary") or ai_busy(sid, "trsum")),
                               "lines_busy": bool(ai_busy(sid, "lines")),
                               "translating": [list(r) for r in ai_busy(sid, "translate")],
                               "reblocking": [[a, b] for s_, a, b in list(REBLOCK_PENDING) if s_ == sid]}})

    def download(self, name):
        path = os.path.join(DOWNLOADS, name)
        if not os.path.isfile(path):
            return self.send(404, {"error": "not found"})
        self.send_response(200)
        self.send_header("Content-Type", "application/zip" if name.endswith(".zip") else "application/octet-stream")
        self.send_header("Content-Length", str(os.path.getsize(path)))
        self.send_header("Content-Disposition", 'attachment; filename="%s"' % name)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with open(path, "rb") as f:
            shutil.copyfileobj(f, self.wfile, 1 << 16)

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
    if INDEX_ON:
        threading.Thread(target=index_loop, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    log("meetings-server on :%d, data %s, STT %s, language %s, speakers %s, AI %s%s" % (
        PORT, DATA, STT_URL, get_language(), "on" if SPEAKERS else "off",
        "%s via %s" % (AI_MODEL, AI_URL) if AI_ON else "off", ", translate → %s" % TRANSLATE if TRANSLATE else ""))
    httpd.serve_forever()


if __name__ == "__main__":
    main()
