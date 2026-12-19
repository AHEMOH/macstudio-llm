#!/usr/bin/env python3
"""Living-room listener of the voice to-do service (child of VoiceTodo.app, LaunchAgent
com.local.voicetodo.bridge, auto-login session — that app holds the microphone permission).

USB mic (ReSpeaker 4 Mic Array) → wake word (microWakeWord, CPU) → checks → beep →
record until the pause (microVAD) → stt (Parakeet, :VOICESTT_PUBLIC_PORT) →
com.local.voicetodo /api/command → spoken answer (say) on the Mac's own speakers. When the
answer is a question ("Удалить …?", expect_reply), the reply is recorded right away — no
wake word needed (up to MAX_FOLLOW questions in a row).

Nothing is stored: audio lives in memory only, one utterance at a time.

The TV is the enemy (the array cannot cancel sound that does not go through it):
  1. direction filter — the array reports where speech comes from (DoA over USB). After
     "learn the TV direction" (POST /api/calibrate-tv on com.local.voicetodo → run/calibrate_tv)
     a wake word from that direction ± VOICETODO_TV_SECTOR degrees is ignored;
  2. the wake word must be followed by real speech (VAD), else nothing happens;
  3. the LLM answers intent "none" for chatter → nothing is added, nothing is said;
  4. deleting is always asked back first; "отмени" / "верни" take back what was done;
  5. while a capture app records a call (meeting recorder), wake words are ignored.

Runs in its own venv (pymicro-wakeword, pymicro-vad, pyusb) — not a launchd daemon.
State line for the service/health: run/listener = "<epoch> <state> <detail>".
"""
import array
import collections
import io
import json
import math
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
import uuid
import wave
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pymicro_vad import MicroVad
from pymicro_wakeword import MicroWakeWord, MicroWakeWordFeatures, Model

DATA = os.environ.get("VOICETODO_DATA_DIR") or "/Users/Shared/voicetodo"
RUN = os.path.join(DATA, "run")
DEVICE = os.environ.get("VOICETODO_DEVICE") or "ReSpeaker"
WAKEWORD = (os.environ.get("VOICETODO_WAKEWORD") or "okay_nabu").strip().upper()
CUTOFF = os.environ.get("VOICETODO_WAKE_CUTOFF") or ""
DEBUG = os.environ.get("VOICETODO_DEBUG") == "1"
TV_SECTOR = float(os.environ.get("VOICETODO_TV_SECTOR") or 30)
# During a command, speech more than this many degrees away from the speaker's direction is
# checked against the speaker's voice; another voice there counts as a pause. 0 = off.
DIR_TOL = float(os.environ.get("VOICETODO_DIR_TOL") or 50)
# Voice check: cosine similarity of speaker embeddings at or above this = the same person. 0 = off.
VOICE_SAME = float(os.environ.get("VOICETODO_VOICE_SAME") or 0.25)
SPEAKER_MODEL = os.path.join(sys.prefix, "share", "voicetodo", "speaker-campplus.onnx")
AUDIO_OUT = os.environ.get("VOICETODO_AUDIO_OUT") or "Mac Studio Speakers"
VOICE = os.environ.get("VOICETODO_VOICE") or os.environ.get("VOICE_TTS_DEFAULT_VOICE") or "Milena"
# German answers ("lang": "de") get a German voice — the Russian one mangles whole German sentences.
VOICE_DE = os.environ.get("VOICETODO_VOICE_DE", "Anna (Premium)")
PAUSE_IN_CALLS = os.environ.get("VOICETODO_PAUSE_IN_CALLS", "1") == "1"
API = "http://127.0.0.1:%s" % (os.environ.get("VOICETODO_PORT") or "8766")
STT_URL = "http://127.0.0.1:%s/v1/audio/transcriptions" % (os.environ.get("VOICESTT_PUBLIC_PORT") or "5006")
MEETINGS_URL = ("http://127.0.0.1:%s/api/status" % (os.environ.get("MEETINGS_PORT") or "8765")
                if os.environ.get("INSTALL_MEETINGS") == "1" else "")
# The document search pauses its background LLM work for a while after a wake word.
DOCSEARCH_BUSY_URL = ("http://127.0.0.1:%s/api/busy" % (os.environ.get("DOCSEARCH_PORT") or "8767")
                      if os.environ.get("INSTALL_DOCSEARCH") == "1" else "")
FFMPEG = "/opt/homebrew/bin/ffmpeg"
LIBUSB = "/opt/homebrew/lib/libusb-1.0.dylib"
_beep = os.environ.get("VOICETODO_BEEP") or "Glass"
BEEP = _beep if "/" in _beep else "/System/Library/Sounds/%s.aiff" % _beep
_end = os.environ.get("VOICETODO_BEEP_END", "Pop")
BEEP_END = "" if not _end else (_end if "/" in _end else "/System/Library/Sounds/%s.aiff" % _end)
BEEP_VOLUME = os.environ.get("VOICETODO_BEEP_VOLUME") or "5"
OUTPUT_VOLUME = os.environ.get("VOICETODO_OUTPUT_VOLUME", "60")
USB_CONTROL = os.environ.get("VOICETODO_USB_CONTROL", "1") == "1"

CHUNK = 320                 # 10 ms of 16 kHz 16-bit mono
WAIT_SPEECH_SEC = 4.0       # after the beep: give up when nobody speaks
END_SILENCE_SEC = 0.9       # this much silence after speech ends the command
MAX_COMMAND_SEC = 12.0
FOLLOW_WAIT_SEC = 7.0       # after every answer: wait this long for a reply / follow-up
MAX_FOLLOW = 6              # turns in a row without the wake word
VAD_ON = 0.5


def log(msg):
    sys.stdout.write("%s listener: %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def status(state, detail=""):
    try:
        tmp = os.path.join(RUN, "listener.tmp")
        with open(tmp, "w") as f:
            f.write("%d %s %s\n" % (time.time(), state, detail))
        os.replace(tmp, os.path.join(RUN, "listener"))
    except OSError:
        pass


# --- ReSpeaker over USB: direction of arrival, its own VAD, LED ring --------------------

class Array:
    """Vendor control requests of the ReSpeaker USB Mic Array v2.0 (XVF-3000). Works next to
    the macOS audio driver: only endpoint-0 control transfers, no interface is claimed."""
    LED_TRACE, LED_MONO, LED_LISTEN, LED_SPEAK, LED_THINK, LED_SPIN = 0, 1, 2, 3, 4, 5
    RECORDING = (0, 200, 0)     # solid green ring = "speak now"

    def __init__(self):
        self.dev = None
        self.lock = threading.Lock()
        self.last_reset = 0.0
        if not USB_CONTROL:
            log("USB control off (VOICETODO_USB_CONTROL=0) — no direction filter, no LED ring")
            return
        try:
            import usb.backend.libusb1
            import usb.core
            import usb.util
            self.usb = usb.util
            be =usb.backend.libusb1.get_backend(find_library=lambda _x: LIBUSB)
            self.dev = usb.core.find(idVendor=0x2886, idProduct=0x0018, backend=be)
        except Exception as e:
            log("USB control not available (%s) — no direction filter, no LED ring" % e)
        if self.dev is None:
            log("ReSpeaker USB control not found — no direction filter, no LED ring")

    def _read(self, pid, off):
        u = self.usb
        r = self.dev.ctrl_transfer(u.CTRL_IN | u.CTRL_TYPE_VENDOR | u.CTRL_RECIPIENT_DEVICE,
                                   0, 0x80 | 0x40 | off, pid, 8, 500)
        return struct.unpack("ii", bytes(r))[0]

    def sample(self):
        """(angle 0-359, speech 0/1) or None."""
        if self.dev is None:
            return None
        with self.lock:
            try:
                return self._read(21, 0), self._read(19, 22)
            except Exception:
                return None

    def led(self, cmd, data=None):
        if self.dev is None:
            return
        u = self.usb
        with self.lock:
            try:
                self.dev.ctrl_transfer(u.CTRL_OUT | u.CTRL_TYPE_VENDOR | u.CTRL_RECIPIENT_DEVICE, 0, cmd, 0x1C,
                                       data or [0], 500)
            except Exception:
                pass

    def mono(self, rgb):
        self.led(self.LED_MONO, [rgb[0], rgb[1], rgb[2], 0])

    def reset(self):
        """USB re-enumeration — revives an audio stream that stopped delivering samples
        (seen after an ffmpeg was killed mid-stream). At most once per minute."""
        if self.dev is None or time.time() - self.last_reset < 60:
            return False
        self.last_reset = time.time()
        with self.lock:
            try:
                self.dev.reset()
                return True
            except Exception as e:
                log("USB reset failed: %s" % e)
                return False


def circ_mean(angles):
    if not angles:
        return None
    s = sum(math.sin(math.radians(a)) for a in angles)
    c = sum(math.cos(math.radians(a)) for a in angles)
    return (math.degrees(math.atan2(s, c)) + 360) % 360


def circ_dist(a, b):
    d = abs(a - b) % 360
    return min(d, 360 - d)


class Doa(threading.Thread):
    """Samples the direction 10× per second; keeps the last few seconds of voiced angles."""

    def __init__(self, arr):
        threading.Thread.__init__(self, daemon=True)
        self.arr, self.hist = arr, collections.deque(maxlen=60)

    def run(self):
        while True:
            s = self.arr.sample()
            if s:
                self.hist.append((time.time(), s[0], s[1]))
            time.sleep(0.1)

    def recent(self, sec):
        t = time.time() - sec
        return [a for ts, a, sp in list(self.hist) if ts >= t and sp]


def tv_angle():
    try:
        with open(os.path.join(RUN, "tv.json")) as f:
            return json.load(f).get("angle")
    except (OSError, ValueError):
        return None


def calibrate(arr, doa):
    """Learn where the TV is: 60 s of TV sound (nobody talking), voiced directions averaged."""
    status("calibrating", "60 s")
    log("learning the TV direction for 60 s")
    arr.led(Array.LED_SPIN)
    t0, angles = time.time(), []
    while time.time() - t0 < 60:
        s = arr.sample()
        if s and s[1]:
            angles.append(s[0])
        time.sleep(0.1)
    arr.led(Array.LED_TRACE)
    m = circ_mean(angles)
    if m is None or len(angles) < 30:
        log("TV direction: too little sound (%d voiced samples) — nothing saved" % len(angles))
        say("Не услышала телевизор. Включи звук погромче и попробуй ещё раз.")
        return
    spread = sum(circ_dist(a, m) for a in angles) / len(angles)
    with open(os.path.join(RUN, "tv.json"), "w") as f:
        json.dump({"angle": round(m), "spread": round(spread), "samples": len(angles), "ts": int(time.time())}, f)
    log("TV direction saved: %d° (mean deviation %d°, %d samples)" % (m, spread, len(angles)))
    say("Запомнила, где телевизор.")


# --- audio in ---------------------------------------------------------------------------

def device_index():
    p = subprocess.run([FFMPEG, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
                       capture_output=True, text=True)
    audio = False
    for line in p.stderr.splitlines():
        if "AVFoundation audio devices" in line:
            audio = True
            continue
        m = re.search(r"\] \[(\d+)\] (.*)$", line)
        if audio and m and DEVICE.lower() in m.group(2).lower():
            return m.group(1)
    return None


class Mic(threading.Thread):
    """ffmpeg → 10 ms chunks into a queue; the main loop never blocks the pipe."""

    def __init__(self, idx):
        threading.Thread.__init__(self, daemon=True)
        self.q = queue.Queue(maxsize=3000)
        self.proc = subprocess.Popen([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "avfoundation",
                                      "-i", ":" + idx, "-ac", "1", "-ar", "16000", "-f", "s16le", "-"],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def run(self):
        while True:
            b = self.proc.stdout.read(CHUNK)
            if not b or len(b) < CHUNK:
                self.q.put(None)
                return
            try:
                self.q.put_nowait(b)
            except queue.Full:
                pass

    def read(self, timeout=2.0):
        return self.q.get(timeout=timeout)

    def drain(self):
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                return

    def stop(self):
        # ffmpeg stuck inside avfoundation ignores SIGTERM — never leave one behind holding the device
        try:
            self.proc.terminate()
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass


# --- out: beep, speech ------------------------------------------------------------------

def beep(sound=None):
    sound = sound or BEEP
    if sound:
        subprocess.Popen(["/usr/bin/afplay", "-v", BEEP_VOLUME, sound], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


VOLUME_FILE = os.path.join(RUN, "volume")   # the last volume set by voice — kept across restarts


def get_volume():
    """Output volume 0-100 of the default output (the Mac Studio speakers); 0 when muted."""
    try:
        r = subprocess.run(["/usr/bin/osascript", "-e", "get volume settings"], capture_output=True, text=True, timeout=10)
        vol = re.search(r"output volume:(\d+)", r.stdout)
        if not vol:
            return None
        return 0 if "output muted:true" in r.stdout else int(vol.group(1))
    except Exception as e:
        log("cannot read the output volume: %s" % e)
        return None


def set_volume(n):
    try:
        subprocess.run(["/usr/bin/osascript", "-e", "set volume output volume %d without output muted" % n],
                       capture_output=True, timeout=10)
        return True
    except Exception as e:
        log("cannot set the output volume: %s" % e)
        return False


def saved_volume():
    try:
        with open(VOLUME_FILE) as f:
            n = int(json.load(f)["volume"])
        return n if 0 <= n <= 100 else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_volume(n):
    try:
        tmp = VOLUME_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"volume": n, "ts": int(time.time())}, f)
        os.replace(tmp, VOLUME_FILE)
    except OSError as e:
        log("cannot save the volume: %s" % e)


def ensure_output_volume():
    """At start: the volume last set by voice (run/volume) wins; without one, VOICETODO_OUTPUT_VOLUME
    is the starting value. Either way the speakers are unmuted — a headless Mac may come up muted
    or at 0, and then every answer is silent. Empty VOICETODO_OUTPUT_VOLUME and nothing saved =
    leave the speakers alone."""
    want, why = saved_volume(), "last set by voice"
    if want is None and OUTPUT_VOLUME:
        want, why = int(OUTPUT_VOLUME), "VOICETODO_OUTPUT_VOLUME"
    if want is None:
        return
    now = get_volume()
    if now != want and set_volume(want):
        log("output volume %s%% → %d%% (%s)" % ("?" if now is None else now, want, why))


SAY_LOCK = threading.Lock()


def say(text, lang="ru"):
    if not text:
        return
    with SAY_LOCK:
        _say(text, VOICE_DE if lang == "de" and VOICE_DE else VOICE)


def _say(text, voice):
    """Falls back to the default voice (a voice not installed) and to the default output device."""
    tries = [(voice, AUDIO_OUT), (VOICE, AUDIO_OUT), (VOICE, "")]
    for i, (v, dev) in enumerate(tries):
        if (v, dev) in tries[:i]:
            continue
        r = subprocess.run(["/usr/bin/say", "-v", v] + (["-a", dev] if dev else []) + [text],
                           capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            return
        log("say failed with voice %r%s: %s" % (v, " on %r" % dev if dev else "", (r.stderr or "").strip()[:120]))


# --- remote calls -----------------------------------------------------------------------

def http_json(url, body=None, timeout=60, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    h = {"Content-Type": "application/json", "X-Requested-With": "voicetodo-listener"}
    h.update(headers or {})
    with urlopen(Request(url, data=data, headers=h), timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def docsearch_busy():
    """Fire and forget: tell the document search that the GPU is needed now."""
    if not DOCSEARCH_BUSY_URL:
        return

    def post():
        try:
            http_json(DOCSEARCH_BUSY_URL, body={}, timeout=2)
        except Exception:
            pass
    threading.Thread(target=post, daemon=True).start()


def in_call():
    if not (PAUSE_IN_CALLS and MEETINGS_URL):
        return False
    try:
        return any(c.get("active") for c in http_json(MEETINGS_URL, timeout=3).get("clients") or [])
    except Exception:
        return False


def transcribe(pcm):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm)
    boundary = uuid.uuid4().hex
    body = bytearray()
    for k, v in (("model", "whisper-1"), ("response_format", "json")):
        body += ('--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (boundary, k, v)).encode()
    body += ('--%s\r\nContent-Disposition: form-data; name="file"; filename="command.wav"\r\n'
             'Content-Type: audio/wav\r\n\r\n' % boundary).encode()
    body += buf.getvalue() + ("\r\n--%s--\r\n" % boundary).encode()
    req = Request(STT_URL, data=bytes(body), headers={"Content-Type": "multipart/form-data; boundary=" + boundary})
    with urlopen(req, timeout=60) as r:
        text = json.loads(r.read().decode("utf-8", "replace")).get("text") or ""
    return re.sub(r"\s+", " ", re.sub(r"<unk>", " ", text)).strip()


# --- main loop --------------------------------------------------------------------------

class Level:
    """Peak level per 10 s → run/level ("<epoch> <peak dBFS>"); warns once on digital silence
    (what avfoundation delivers when the microphone permission is missing)."""

    def __init__(self):
        self.peak, self.t, self.zero_since, self.warned = 0, time.time(), None, False

    def feed(self, b):
        a = array.array("h", b)
        pk = max(a) if a else 0
        pk = max(pk, -min(a)) if a else 0
        self.peak = max(self.peak, pk)
        now = time.time()
        if pk == 0:
            self.zero_since = self.zero_since or now
            if not self.warned and now - self.zero_since > 30:
                log("input is digital silence for 30 s — microphone permission or device problem")
                self.warned = True
        else:
            self.zero_since, self.warned = None, False
        if now - self.t >= 10:
            db = 20 * math.log10(self.peak / 32768.0) if self.peak else -120.0
            try:
                with open(os.path.join(RUN, "level"), "w") as f:
                    f.write("%d %.1f\n" % (now, db))
            except OSError:
                pass
            if DEBUG:
                log("level: peak %.1f dBFS" % db)
            self.peak, self.t = 0, now


def new_wakeword():
    mww = MicroWakeWord.from_builtin(Model[WAKEWORD])
    if CUTOFF:
        mww.probability_cutoff = float(CUTOFF)
    return mww, MicroWakeWordFeatures()


def circ_mode(angles, tol=25):
    """The direction most samples agree on (± tol) — unlike the mean it does not land between
    two talkers (the person and the TV)."""
    if not angles:
        return None
    best = max(angles, key=lambda a: sum(1 for b in angles if circ_dist(a, b) <= tol))
    return circ_mean([b for b in angles if circ_dist(best, b) <= tol])


def latest_angle(doa, max_age=0.3):
    """Direction of the newest voiced sample of the array, or None."""
    if doa is None or not doa.hist:
        return None
    ts, a, sp = doa.hist[-1]
    return a if sp and time.time() - ts <= max_age else None


class Voice:
    """Speaker embeddings (3D-Speaker CAM++ via sherpa-onnx, CPU, ~20 ms per check). The
    direction alone cut the user's own words when they walked through the room while talking
    (2026-12-09 20:22: speaker at 50°, then 122°) — so another direction is only a pause when
    the voice there is not the speaker's. Measured on synthetic voices, 0.8-s piece against
    1.5 s of the speaker: threshold 0.25 rejects the same voice ~1 %, keeps another ~11 %."""

    def __init__(self):
        self.ex = None
        if VOICE_SAME <= 0:
            self.why = "off (VOICETODO_VOICE_SAME=0)"
            return
        try:
            import numpy
            import sherpa_onnx
            if not os.path.exists(SPEAKER_MODEL):
                raise OSError("no model at %s" % SPEAKER_MODEL)
            self.np = numpy
            self.ex = sherpa_onnx.SpeakerEmbeddingExtractor(
                sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=SPEAKER_MODEL, num_threads=1))
            self.why = "on (same voice at similarity >= %.2f)" % VOICE_SAME
        except Exception as e:
            self.why = "not available (%s)" % e

    def emb(self, pcm):
        np = self.np
        s = self.ex.create_stream()
        s.accept_waveform(16000, np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768)
        s.input_finished()
        if not self.ex.is_ready(s):
            return None
        e = np.array(self.ex.compute(s), dtype=np.float32)
        n = float(np.linalg.norm(e))
        return e / n if n else None

    def similarity(self, a, b):
        return float(self.np.dot(a, b))


SPK = None          # Voice, set in main()


def record(mic, wait=WAIT_SPEECH_SEC, doa=None, wake_angles=None, speaker=None, follow=False):
    """After the beep: wait for speech, then record until the pause. → PCM bytes or None.

    speaker: a dict carried through one conversation. The wake-word turn fills it (the
    speaker's voice, direction and the places they moved to); a follow-up turn (follow=True,
    no wake word) starts with it, so direction and voice are checked from the first word, and
    is dropped (None) when it was not the speaker — after an answer people often go on talking
    in the room (user, 2026-12-10): the kept speech (>= 0.6 s) is another voice, or another
    voice was heard elsewhere and less than 0.6 s of the speaker's. When the speaker talks
    first and someone joins, only the speaker's part is kept; the service then decides whether
    it was meant for the assistant.

    Seen 2026-12-09 13:36: "что мне сегодня нужно сделать?", then the TV talked on, no pause
    came, the recording ran to MAX_COMMAND_SEC and the TV lines went to the model. Now:
    - the speaker's direction = what most array samples agree on during the wake word (else in
      the first second of the command);
    - voiced audio from the learned TV direction neither starts a command nor keeps it open;
    - voiced audio more than DIR_TOL degrees away is held back and checked against the
      speaker's own voice once 0.8 s of it came (or when the pause would end the command):
      the same voice = the speaker moved, it counts as speech, and a clear match (similarity
      >= VOICE_SAME + 0.1) makes that direction the speaker's too, so it is not re-checked —
      on real embeddings short pieces of the same voice now and then score low (0.43, 0.35,
      then 0.14 for one sentence), and every re-check is another chance to cut the speaker;
      another voice = a pause;
    - without the voice check (no model, too little own speech yet) another direction counts
      as speech, as before — only the learned TV direction is cut.
    Speech left out at the end is trimmed off."""
    vad = MicroVad()
    pcm, started, silence, t0 = bytearray(), False, 0.0, time.time()
    t_start, head, own_end, first = None, 0, 0, []
    own, held, ref = bytearray(), bytearray(), None      # own voiced audio, unchecked other-direction audio
    foreign, foreign_at, held_at, homes = 0.0, None, None, []   # homes: where the speaker moved to
    others, voiced = 0.0, []            # other voices outside the TV sector; offsets of voiced frames
    wake = wake_angles or []
    who = circ_mode(wake) if len(wake) >= 3 else None
    tv = tv_angle()
    spk = SPK if SPK is not None and SPK.ex is not None else None
    speaker = speaker if speaker is not None else {}
    known = speaker.get("emb") if spk is not None else None    # the speaker's voice from an earlier turn
    if known is not None:
        ref = (200 * CHUNK, known)      # never recomputed from this turn's audio
    if speaker.get("who") is not None:
        who = speaker["who"]
    homes += speaker.get("homes") or []

    def speech():
        nonlocal silence, own_end
        silence, own_end = 0.0, len(pcm)

    def check():
        """The held audio: the speaker's voice (True), another (False), can't tell (None)."""
        nonlocal ref
        if ref is None or len(own) >= ref[0] + 50 * CHUNK and ref[0] < 200 * CHUNK:
            ref = (len(own), spk.emb(bytes(own[:200 * CHUNK])))
        e = spk.emb(bytes(held))
        if e is None or ref[1] is None:
            return None
        sim = spk.similarity(ref[1], e)
        adopt = sim >= VOICE_SAME + 0.1 and held_at is not None
        log("voice check: %.1f s from %s° (speaker at %s°): similarity %.2f → %s" % (
            len(held) / (100.0 * CHUNK), "?" if held_at is None else "%d" % held_at,
            "?" if who is None else "%d" % who, sim,
            "another voice" if sim < VOICE_SAME else "same voice, moved there" if adopt else "same voice"))
        if adopt:
            homes.append(held_at)
        return sim >= VOICE_SAME

    def settle():
        """Decide the held audio; True = it was the speaker (keep listening)."""
        nonlocal foreign, foreign_at, others
        verdict = check()
        if verdict is None or verdict:
            speech()
        else:
            foreign += len(held) / (100.0 * CHUNK)
            foreign_at = held_at if foreign_at is None else foreign_at
            if held_at is None or tv is None or circ_dist(held_at, tv) > TV_SECTOR:
                others += len(held) / (100.0 * CHUNK)
        del held[:]
        return verdict is None or verdict

    while True:
        b = mic.read()
        if b is None:
            return None
        pcm += b
        p = vad.process_10ms(b)
        now = time.time()
        if p >= VAD_ON:
            voiced.append((len(pcm) - len(b), len(b)))
            a = latest_angle(doa)
            if started and who is None:
                if now - t_start < 1.0:
                    if a is not None:
                        first.append(a)
                elif len(first) >= 3:
                    who = circ_mode(first)
            in_tv = a is not None and tv is not None and circ_dist(a, tv) <= TV_SECTOR
            off = (a is not None and DIR_TOL > 0 and who is not None and circ_dist(a, who) > DIR_TOL
                   and all(circ_dist(a, h) > DIR_TOL for h in homes))
            can_check = spk is not None and (known is not None or len(own) >= 50 * CHUNK)
            if not started:
                if in_tv:                   # the TV talking after the beep does not start a command
                    foreign += 0.01
                    foreign_at = a if foreign_at is None else foreign_at
                else:
                    started, t_start = True, now
                    if foreign >= 0.3:      # start just before the speaker, not with the TV
                        head = max(0, len(pcm) - 50 * CHUNK)
                    if not off:
                        own += b
                    speech()
            elif (in_tv or off) and can_check:
                if not held:
                    held_at = a
                held += b                   # someone elsewhere? like a pause until the voice says
                silence += 0.01
                if len(held) >= 80 * CHUNK:
                    settle()
            elif in_tv:                     # no voice check: the learned TV direction is a pause
                silence += 0.01
                foreign += 0.01
                foreign_at = a if foreign_at is None else foreign_at
            else:
                if not off and len(own) < 200 * CHUNK:
                    own += b
                speech()
        elif p >= 0 and started:
            silence += 0.01
        el = now - t0
        if not started and el > wait:
            if foreign >= 0.3:
                log("no command: only %.1f s of speech from the TV direction (%d°)" % (foreign, foreign_at))
            return None
        if started and silence >= END_SILENCE_SEC and len(held) >= 30 * CHUNK and el <= MAX_COMMAND_SEC:
            if settle():
                continue                    # it was the speaker after a pause: keep listening
        ended = started and silence >= END_SILENCE_SEC
        if ended or el > MAX_COMMAND_SEC:
            if not started:
                return None
            if foreign >= 0.3:
                log("command: %.1f s of other speech left out (%d°, speaker at %s°%s)" % (
                    foreign, foreign_at, "?" if who is None else "%d" % who,
                    ", TV at %d°" % tv if tv is not None else ""))
            elif not ended:
                log("command: no pause within %d s (speaker at %s°)" % (
                    MAX_COMMAND_SEC, "?" if who is None else "%d" % who))
            tail = min(len(pcm), own_end + 25 * CHUNK) if foreign >= 0.3 else len(pcm)   # + 0.25 s
            v = b"".join(pcm[o:o + n] for o, n in voiced if head <= o < tail)[:300 * CHUNK] if follow else b""
            if follow and others >= 0.3 and len(v) < 60 * CHUNK:
                log("follow-up ignored: %.1f s of another voice in the room, too little of the speaker's" % others)
                return None
            if follow and known is not None:
                e = spk.emb(v) if len(v) >= 60 * CHUNK else None
                if e is not None:
                    sim = spk.similarity(known, e)
                    if sim < VOICE_SAME:
                        log("follow-up ignored: another voice (similarity %.2f, %.1f s of speech)" % (
                            sim, len(v) / (100.0 * CHUNK)))
                        return None
                    log("follow-up: the speaker's voice (similarity %.2f)" % sim)
            if spk is not None and len(own) >= 50 * CHUNK and len(own) > speaker.get("n", 0) and \
                    speaker.get("n", 0) < 150 * CHUNK:
                e = spk.emb(bytes(own[:200 * CHUNK]))      # the reference for the next turns
                if e is not None:
                    speaker["emb"], speaker["n"] = e, len(own)
            speaker["who"], speaker["homes"] = who, homes
            return bytes(pcm[head:tail])


def handle(mic, arr, doa):
    """One wake word → one command, then a conversation without the wake word: after every
    answer FOLLOW_WAIT_SEC for a reply or a follow-up question, at most MAX_FOLLOW turns. Only
    the speaker's own voice counts there (record), and the service drops what is not meant for
    the assistant. Returns after the last answer was spoken."""
    angles = doa.recent(1.5)
    here = circ_mean(angles)
    tv = tv_angle()
    if tv is not None and here is not None and circ_dist(here, tv) <= TV_SECTOR:
        log("wake word ignored: came from the TV direction (%d°, TV %d°)" % (here, tv))
        return
    if in_call():
        log("wake word ignored: a call is being recorded")
        return
    log("wake word (direction %s)" % ("%d°" % here if here is not None else "?"))
    docsearch_busy()
    speaker, asked = {}, False
    for turn in range(MAX_FOLLOW + 1):
        if turn:
            mic.drain()                     # the spoken answer itself is not the reply
            docsearch_busy()
            log(("question asked: listening for the reply" if asked else "answer given: listening for a follow-up")
                + " without the wake word")
        arr.mono(Array.RECORDING)
        beep()
        pcm = record(mic, FOLLOW_WAIT_SEC if turn else WAIT_SPEECH_SEC, doa, angles, speaker, follow=bool(turn))
        if not pcm:
            log(("no reply" if asked else "no follow-up") if turn else "no command followed")
            return
        r = command(pcm, arr, follow=bool(turn))
        if not (r and r.get("expect_reply")):
            return
        asked = r.get("listen") == "question"


def command(pcm, arr, follow=False):
    """Recorded speech → transcript → voicetodo service → spoken answer. → the reply or None.
    follow: heard without the wake word after an answer; the service may drop it silently."""
    if not follow:
        beep(BEEP_END)                  # "got it" — the thinking pause is no longer silent
    arr.led(Array.LED_THINK)
    try:
        text = transcribe(pcm)
    except Exception as e:
        log("stt failed: %s" % e)
        say("Не расслышала.")
        return None
    if not text:
        log("empty transcript")
        return None
    log("heard: %s" % text)
    # Document and web questions take a while: say so instead of leaving a long silence.
    waiting = threading.Timer(4.0, lambda: say("Секунду."))
    waiting.daemon = True
    waiting.start()
    body = {"text": text, "source": "wohnzimmer"}
    if follow:
        body["follow"] = True
    vol = get_volume()
    if vol is not None:
        body["volume"] = vol              # lets the service answer "громче" / "какая громкость"
    try:
        r = http_json(API + "/api/command", body, timeout=120)
    except HTTPError as e:
        try:
            r = json.loads(e.read().decode("utf-8"))
        except Exception:
            r = {"speech": "Что-то пошло не так."}
    except (URLError, OSError) as e:
        log("voicetodo service not reachable: %s" % e)
        r = {"speech": "Список дел сейчас недоступен."}
    waiting.cancel()
    new = r.get("volume") if r.get("intent") == "volume" else None
    if isinstance(new, int) and 0 <= new <= 100:
        if new != vol:
            set_volume(new)               # before the answer: it is spoken at the new volume
        save_volume(new)
        log("volume %s%% → %d%% (saved)" % ("?" if vol is None else vol, new))
    speech = r.get("speech") or ""
    log("answer (%s%s): %s" % (r.get("intent"), ", waits for a reply" if r.get("expect_reply") else "", speech))
    if speech:
        arr.led(Array.LED_SPEAK)
        say(speech, r.get("lang") or "ru")
    return r


def main():
    os.makedirs(RUN, exist_ok=True)
    if WAKEWORD not in Model.__members__:
        log("unknown VOICETODO_WAKEWORD %r — choose one of %s" % (WAKEWORD, ", ".join(m.lower() for m in Model.__members__)))
        status("error", "unknown wake word")
        time.sleep(3600)
        return
    ensure_output_volume()
    arr = Array()
    doa = Doa(arr)
    doa.start()
    global SPK
    SPK = Voice()
    arr.led(Array.LED_TRACE)
    log("started: wake word %s, device %r, voice %r on %r, TV sector ±%d°%s, voice check %s"
        % (WAKEWORD.lower(), DEVICE, VOICE, AUDIO_OUT, TV_SECTOR,
           ", TV at %d°" % tv_angle() if tv_angle() is not None else ", TV direction not learned yet", SPK.why))
    while True:
        perm = ""
        try:
            perm = open(os.path.join(RUN, "mic_access")).read().strip()
        except OSError:
            pass
        if perm != "granted":
            status("no-permission", perm or "unknown")
            time.sleep(5)
            continue
        idx = device_index()
        if idx is None:
            status("no-mic", DEVICE)
            time.sleep(5)
            continue
        mic = Mic(idx)
        mic.start()
        mww, feats = new_wakeword()
        status("listening", WAKEWORD.lower())
        log("listening on audio device %s" % idx)
        quiet_until = 0.0
        level = Level()
        try:
            while True:
                if os.path.exists(os.path.join(RUN, "calibrate_tv")):
                    os.remove(os.path.join(RUN, "calibrate_tv"))
                    calibrate(arr, doa)
                    status("listening", WAKEWORD.lower())
                    mic.drain()
                    mww, feats = new_wakeword()
                b = mic.read(timeout=5.0)
                if b is None:
                    log("audio stream ended (unplugged?)")
                    break
                level.feed(b)
                hit = False
                for f in feats.process_streaming(b):
                    if mww.process_streaming(f):
                        hit = True
                if hit and time.time() >= quiet_until:
                    handle(mic, arr, doa)
                    arr.led(Array.LED_TRACE)
                    mic.drain()                       # what was said meanwhile is not a wake word
                    mww, feats = new_wakeword()
                    quiet_until = time.time() + 1.0
                    status("listening", WAKEWORD.lower())
        except queue.Empty:
            if arr.reset():
                log("no audio for 5 s — USB reset of the microphone, restarting the input")
                time.sleep(3)
            else:
                log("no audio for 5 s — restarting the input")
        except Exception as e:
            log("error: %s" % e)
            status("error", str(e)[:80])
            time.sleep(3)
        finally:
            mic.stop()


if __name__ == "__main__":
    main()
