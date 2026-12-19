#!/usr/bin/env python3
"""Document search over paperless-ngx (com.local.docsearch, LaunchDaemon as TARGET_USER, stdlib only).

An own search index over the family's paperless-ngx archive, kept in step with paperless
automatically, answering by meaning instead of by literal words:

- Change detection (paperless is only READ): a poll every DOCSEARCH_POLL_SEC for documents
  whose `modified` moved, a reconcile every 10 minutes over the whole document list without
  text (catches what does not bump `modified`: bulk edits, renamed correspondents/tags/fields,
  deletions, restores from the trash) and a weekly deep check of every text's hash.
- Index: SQLite (WAL, ONE writer thread) with the documents, their passages (~1200 chars),
  an embedding cache keyed by model + text (unchanged text is never embedded twice; a new
  ALIAS_EMBED re-embeds everything by itself), FTS5 word index (BM25) and FTS5 trigram index
  (compound words: "matratz" finds "Matratzenschoner"). Vectors live in one float32 matrix
  in memory; similarity = Accelerate's cblas_sgemv through ctypes (10k x 1024 in ~5 ms).
- Enrichment, only inside DOCSEARCH_WORK_HOURS (default 9-19, the user wants quiet nights):
  main-fast writes a card per document (German + Russian summary, generic terms for product
  names, amounts, dates) and then a context sentence per passage ("contextual retrieval").
  One call at a time, paused while a meeting is recorded or right after a voice/user query.
- Search: optional query analysis (German keywords, soft filters) -> dense (question + German
  rewrite) + BM25 + trigram -> reciprocal rank fusion -> cross-encoder rerank -> documents.
- HTTP on DOCSEARCH_PORT: / (search page), /api/* and /mcp (MCP streamable HTTP, JSON
  responses) — all behind `Authorization: Bearer DOCSEARCH_TOKEN`; /health without token
  (numbers only); /api/busy from localhost only.

`docsearch.py --eval-make [N]` writes frozen test questions, `--eval` measures recall/MRR of
the search variants (see INTEGRATIONS.md). macOS' /usr/bin/python3 is 3.9: keep every source
line with Cyrillic short (a >~1 KB line breaks the interpreter's start).
"""
import array
import ctypes
import datetime
import hashlib
import heapq
import hmac
import json
import math
import os
import queue
import random
import re
import socket
import sqlite3
import sys
import threading
import time
import traceback
from collections import deque
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

PORT = int(os.environ.get("DOCSEARCH_PORT") or 8767)
DATA = os.environ.get("DOCSEARCH_DATA_DIR") or "/Users/Shared/docsearch"
TOKEN = os.environ.get("DOCSEARCH_TOKEN") or ""
PL_URL = (os.environ.get("DOCSEARCH_PAPERLESS_URL") or "").rstrip("/")
PL_TOKEN = os.environ.get("DOCSEARCH_PAPERLESS_TOKEN") or ""
GATEWAY = (os.environ.get("DOCSEARCH_GATEWAY") or "http://127.0.0.1:11434").rstrip("/")
AI_MODEL = os.environ.get("DOCSEARCH_AI_MODEL") or "main-fast"
EMBED_ID = os.environ.get("DOCSEARCH_EMBED_ID") or "embed"     # ALIAS_EMBED: part of the cache key
WORK_HOURS = os.environ.get("DOCSEARCH_WORK_HOURS") or "9-19"
ENRICH = os.environ.get("DOCSEARCH_ENRICH", "1") == "1"
EXCLUDE = {t.strip() for t in (os.environ.get("DOCSEARCH_EXCLUDE_TAGS") or "ocr:superseded").split(",") if t.strip()}
WAIT_TAGS = {t.strip() for t in (os.environ.get("DOCSEARCH_WAIT_TAGS") or "").split(",") if t.strip()}
MEETINGS_URL = os.environ.get("DOCSEARCH_MEETINGS_URL") or ""
POLL_SEC = int(os.environ.get("DOCSEARCH_POLL_SEC") or 60)
RECONCILE_SEC = 600
DEEP_DAYS = 7
NIGHT_DOCS_PER_HOUR = 20          # outside the work window: at most this many (re)indexed docs/hour
SETTLE_SEC = 900                  # enrich only documents unchanged for this long
BUSY_SEC = 120                    # quiet time for the GPU after a query / wake word
API_VERSION = 9                   # paperless REST API version (same as voicetodo)

CHUNK_TARGET = 1200
CHUNK_OVERLAP = 200
DOC_MAX_CHARS = 2000000
PREFIX_CHARS = 6000               # document text shown to the enrichment model
RERANK_CHARS = 1500
POOL = int(os.environ.get("DOCSEARCH_POOL") or 30)
# low_confidence = "probably nothing in the archive". Calibrated 2026-12-09 on 104 frozen + 8
# no-answer questions: bge-reranker scores do not separate right from wrong top hits (right RU
# answers scored 0.0014-0.97, a no-answer question 0.016); only the very bottom is reliable.
MIN_SCORE = float(os.environ.get("DOCSEARCH_MIN_SCORE") or 0.0005)
CHUNKER_V, CARD_V, CTX_V = 1, 1, 1
SCHEMA_V = 1

DB = os.path.join(DATA, "index.db")
EVAL_DIR = os.path.join(DATA, "eval")
FIELDS_META = "id,modified,title,correspondent,document_type,tags,created,custom_fields,notes,archive_serial_number"
FIELDS_FULL = FIELDS_META + ",content"


class Transient(Exception):
    """paperless or the gateway not reachable right now — try again later."""


def log(msg):
    sys.stdout.write("%s [docsearch] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


def sha(s):
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


STATS = {"started": time.time(), "last_poll": None, "last_reconcile": None, "last_deep": None,
         "last_change": None, "pending": 0, "error": None, "enrich": None, "build": None}
_last_err = {"msg": None, "ts": 0.0}


def note_error(msg):
    """One log line per distinct error and at most every 10 minutes (paperless/DNS hiccups)."""
    STATS["error"] = {"ts": time.time(), "msg": msg}
    if msg != _last_err["msg"] or time.time() - _last_err["ts"] > 600:
        log(msg)
        _last_err.update(msg=msg, ts=time.time())


# --- work window / GPU courtesy ----------------------------------------------------------

def _hours():
    m = re.match(r"^\s*(\d{1,2})\s*-\s*(\d{1,2})\s*$", WORK_HOURS)
    return (int(m.group(1)), int(m.group(2))) if m else (9, 19)


def in_window(now=None):
    a, b = _hours()
    h = (now or datetime.datetime.now()).hour
    return a <= h < b if a <= b else (h >= a or h < b)


_busy = {"until": 0.0, "meet_ts": 0.0, "meet": False}


def mark_busy(sec=BUSY_SEC):
    _busy["until"] = max(_busy["until"], time.time() + sec)


def meeting_active():
    """A meeting being recorded (room session or a capture app) — enrichment pauses then.
    Same idea as voicetodo-listener.in_call(); cached for 15 s."""
    if not MEETINGS_URL:
        return False
    if time.time() - _busy["meet_ts"] < 15:
        return _busy["meet"]
    busy = False
    try:
        with urlopen(Request(MEETINGS_URL), timeout=3) as r:
            st = json.loads(r.read().decode("utf-8"))
        busy = bool(st.get("session")) or any(c.get("active") for c in st.get("clients") or [])
    except Exception:
        busy = False
    _busy.update(meet_ts=time.time(), meet=busy)
    return busy


def busy_reason():
    if time.time() < _busy["until"]:
        return "search or wake word"
    if meeting_active():
        return "meeting being recorded"
    return ""


def gpu_free():
    return not busy_reason()


_budget = deque()


def budget_ok():
    """Outside the work window only a trickle of (re)indexing — new documents at night stay
    findable, the initial build and bulk changes wait for the morning."""
    if in_window():
        return True
    while _budget and time.time() - _budget[0] > 3600:
        _budget.popleft()
    if len(_budget) >= NIGHT_DOCS_PER_HOUR:
        return False
    _budget.append(time.time())
    return True


# --- HTTP helpers --------------------------------------------------------------------------

def pl_get(path, timeout=60):
    if path.startswith("http"):
        path = path[path.index("/api/"):]
    req = Request(PL_URL + path, headers={"Authorization": "Token " + PL_TOKEN,
                                          "Accept": "application/json; version=%d" % API_VERSION})
    try:
        with urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        if e.code >= 500 or e.code == 429:
            raise Transient("paperless %s: HTTP %s" % (path.split("?")[0], e.code))
        raise RuntimeError("paperless %s: HTTP %s" % (path.split("?")[0], e.code))
    except (URLError, socket.timeout, ConnectionError) as e:
        raise Transient("paperless unreachable (%s)" % getattr(e, "reason", e))


def pl_pages(path):
    """All results of a paginated list, following `next` to the last page."""
    nxt = path
    while nxt:
        d = pl_get(nxt)
        for x in d.get("results") or []:
            yield x
        nxt = d.get("next")


def gw_post(path, body, timeout=300):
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
        raise Transient("gateway unreachable (%s)" % getattr(e, "reason", e))


def unit_bytes(v):
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return array.array("f", [x / n for x in v]).tobytes()


def embed_texts(texts):
    out = []
    for k in range(0, len(texts), 16):
        d = gw_post("/v1/embeddings", {"model": "embed", "input": texts[k:k + 16]})
        for item in sorted(d.get("data") or [], key=lambda x: x.get("index", 0)):
            out.append(unit_bytes(item["embedding"]))
    if len(out) != len(texts):
        raise ValueError("embed returned %d vectors for %d texts" % (len(out), len(texts)))
    return out


def rerank(query, docs):
    """→ [(index, score)] best first."""
    d = gw_post("/v1/rerank", {"model": "rerank", "query": query, "documents": docs,
                               "top_n": len(docs), "return_documents": False}, timeout=120)
    return [(r["index"], float(r.get("relevance_score") or 0.0)) for r in d.get("results") or []]


def parse_json_reply(raw):
    """JSON object from an LLM reply; repairs the usual small slips (same as meetings)."""
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())
    a, b = t.find("{"), t.rfind("}")
    if a < 0 or b < a:
        raise ValueError("LLM reply without JSON: %r" % raw[:200])
    s = t[a:b + 1]
    try:
        return json.loads(s)
    except ValueError as e:
        first = e
    s = re.sub(r",\s*([}\]])", r"\1", s)
    s = re.sub(r"\}\s*\]\s*,\s*\{", "}, {", s)
    s = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)', r'\1"\2"\3', s)
    try:
        return json.loads(s, strict=False)
    except ValueError:
        pass
    try:
        return json.loads(_requote_lists(s), strict=False)
    except ValueError:
        raise ValueError("%s — reply: %r" % (first, raw[:200]))


def _requote_lists(s):
    """["a", b, c"] → ["a", "b", "c"]: gemma sometimes drops the quotes around Cyrillic list
    items. Last resort only — it would split an item that contains a comma."""
    def fix(m):
        out = []
        for part in m.group(1).split(","):
            p = part.strip()
            if not p:
                continue
            if re.fullmatch(r"-?\d+(?:\.\d+)?|true|false|null", p):
                out.append(p)
            else:
                out.append(json.dumps(p.strip('"').strip(), ensure_ascii=False))
        return "[" + ", ".join(out) + "]"
    return re.sub(r"\[([^\[\]{}]*)\]", fix, s)


def llm(messages, max_tokens, timeout=300, tag="AI", temperature=0.2):
    """One JSON call to main-fast; one retry on invalid JSON (bad reply + correction appended,
    so the prompt prefix — and with it oMLX's KV/SSD cache — stays the same)."""
    for attempt in (1, 2):
        body = {"model": AI_MODEL, "messages": messages, "max_tokens": max_tokens,
                "temperature": temperature, "response_format": {"type": "json_object"}}
        d = gw_post("/v1/chat/completions", body, timeout=timeout)
        choice = (d.get("choices") or [{}])[0]
        raw = ((choice.get("message") or {}).get("content") or "").strip()
        u = d.get("usage") or {}
        if tag:
            log("%s: prompt %s tokens (cached %s), reply %s" % (
                tag, u.get("prompt_tokens"), (u.get("prompt_tokens_details") or {}).get("cached_tokens"),
                u.get("completion_tokens")))
        try:
            if choice.get("finish_reason") == "length":
                raise ValueError("reply cut off at max_tokens=%d" % max_tokens)
            return parse_json_reply(raw)
        except ValueError as e:
            if attempt == 2:
                raise
            log("%s: %s — retrying once" % (tag, e))
            messages = messages + [{"role": "assistant", "content": raw},
                                   {"role": "user", "content": "That was not valid JSON. Answer again with the complete JSON object only."}]
            max_tokens = int(max_tokens * 1.5)


# --- vectors (Accelerate cblas_sgemv through ctypes) ---------------------------------------

def _load_sgemv():
    try:
        lib = ctypes.CDLL("/System/Library/Frameworks/Accelerate.framework/Accelerate")
        f = lib.cblas_sgemv
        P, I = ctypes.c_void_p, ctypes.c_int
        f.argtypes = [I, I, I, I, ctypes.c_float, P, I, P, I, ctypes.c_float, P, I]
        f.restype = None
        return f
    except (OSError, AttributeError):
        return None


SGEMV = _load_sgemv()


class VecIndex:
    """All passage vectors in ONE contiguous float32 matrix. The lock covers append AND the
    multiply: ctypes releases the GIL during cblas_sgemv, and an append may reallocate the
    array under it. Removed rows are only masked; compacted when >10 % are dead."""

    def __init__(self):
        self.lock = threading.Lock()
        self.dim = 0
        self.mat = array.array("f")
        self.cids, self.docs, self.row = [], [], {}
        self.dead = 0

    def __len__(self):
        return len(self.row)

    def add(self, items):
        with self.lock:
            for cid, did, blob in items:
                v = array.array("f")
                v.frombytes(blob)
                if not self.dim:
                    self.dim = len(v)
                if len(v) != self.dim:
                    continue
                self._kill(cid)
                self.row[cid] = len(self.cids)
                self.cids.append(cid)
                self.docs.append(did)
                self.mat.extend(v)

    def remove(self, cids):
        with self.lock:
            for c in cids:
                self._kill(c)
            if self.dead > 500 and self.dead > len(self.cids) // 10:
                self._compact()

    def _kill(self, cid):
        r = self.row.pop(cid, None)
        if r is not None:
            self.cids[r] = 0
            self.dead += 1

    def _compact(self):
        d, mat, cids, docs, row = self.dim, array.array("f"), [], [], {}
        for r, c in enumerate(self.cids):
            if c:
                row[c] = len(cids)
                cids.append(c)
                docs.append(self.docs[r])
                mat.extend(self.mat[r * d:(r + 1) * d])
        self.mat, self.cids, self.docs, self.row, self.dead = mat, cids, docs, row, 0

    def search(self, qblob, n, allowed=None):
        q = array.array("f")
        q.frombytes(qblob)
        with self.lock:
            N, d = len(self.cids), self.dim
            if not N or len(q) != d:
                return []
            y = array.array("f", bytes(4 * N))
            if SGEMV:
                SGEMV(101, 111, N, d, 1.0, self.mat.buffer_info()[0], d, q.buffer_info()[0], 1, 0.0,
                      y.buffer_info()[0], 1)
            else:   # not macOS (tests): plain Python
                m = self.mat
                for r in range(N):
                    y[r] = sum(a * b for a, b in zip(m[r * d:(r + 1) * d], q))
            cids, docs = self.cids, self.docs
        rows = (r for r in range(N) if cids[r] and (allowed is None or docs[r] in allowed))
        return [(cids[r], y[r]) for r in heapq.nlargest(n, rows, key=y.__getitem__)]


VEC = VecIndex()


# --- database (one writer thread) ----------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS docs(
  id INTEGER PRIMARY KEY, modified TEXT, changed REAL, rec TEXT, content TEXT,
  content_hash TEXT, meta_hash TEXT, chunker INTEGER, model TEXT,
  card TEXT, card_hash TEXT, ctx_v INTEGER DEFAULT 0, nchunks INTEGER DEFAULT 0, wait INTEGER DEFAULT 0,
  title TEXT, created TEXT, corr TEXT, dtype TEXT, tagstr TEXT, amount TEXT);
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY AUTOINCREMENT, doc_id INTEGER, ord INTEGER, kind TEXT,
  start INTEGER, end INTEGER, text TEXT, text_hash TEXT, ctx TEXT, ckey TEXT, ekey TEXT);
CREATE INDEX IF NOT EXISTS chunks_doc ON chunks(doc_id);
CREATE TABLE IF NOT EXISTS ctx(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS emb(k TEXT PRIMARY KEY, v BLOB);
CREATE VIRTUAL TABLE IF NOT EXISTS fts_words USING fts5(body, tokenize='unicode61 remove_diacritics 2');
CREATE VIRTUAL TABLE IF NOT EXISTS fts_tri USING fts5(body, tokenize='trigram');
"""


def connect():
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    return c


@contextmanager
def ro():
    """A short-lived reading connection (WAL: readers never block the writer)."""
    c = connect()
    try:
        yield c
    finally:
        c.close()


class Writer(threading.Thread):
    """The ONLY thread that writes to the database: detection, indexing, enrichment and the
    page's "reconcile now" all hand it a function and wait for the result."""

    def __init__(self):
        threading.Thread.__init__(self, name="writer", daemon=True)
        self.q = queue.Queue()

    def run(self):
        conn = connect()
        conn.execute("PRAGMA synchronous=NORMAL")
        while True:
            fn, box = self.q.get()
            try:
                box["r"] = fn(conn)
                conn.commit()
            except Exception as e:
                conn.rollback()
                box["e"] = e
            finally:
                box["ev"].set()

    def call(self, fn):
        box = {"ev": threading.Event()}
        self.q.put((fn, box))
        box["ev"].wait()
        if "e" in box:
            raise box["e"]
        return box.get("r")


WRITER = Writer()


def meta_get(k, default=None):
    with ro() as c:
        r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r[0] if r else default


def meta_set(k, v):
    WRITER.call(lambda c: c.execute("INSERT OR REPLACE INTO meta(k, v) VALUES(?, ?)", (k, str(v))))


def db_init():
    c = sqlite3.connect(DB, timeout=30)
    c.execute("PRAGMA journal_mode=WAL")
    c.executescript(SCHEMA)
    c.execute("INSERT OR IGNORE INTO meta(k, v) VALUES('schema', ?)", (str(SCHEMA_V),))
    c.commit()
    c.close()
    os.chmod(DB, 0o600)


def load_vectors():
    with ro() as c:
        rows = c.execute("SELECT c.id, c.doc_id, e.v FROM chunks c JOIN emb e ON e.k = c.ekey").fetchall()
    VEC.add([(r[0], r[1], r[2]) for r in rows])
    log("vectors loaded: %d passages (%s)" % (len(VEC), "Accelerate" if SGEMV else "plain Python"))


# --- paperless records -------------------------------------------------------------------

_names = {"ts": 0.0, "correspondents": {}, "document_types": {}, "tags": {}, "fields": {}}


def load_names(force=False):
    if not force and time.time() - _names["ts"] < 60:
        return _names
    out = {}
    for kind in ("correspondents", "document_types", "tags"):
        out[kind] = {x["id"]: x["name"] for x in pl_pages("/api/%s/?page_size=500&fields=id,name" % kind)}
    fields = {}
    for x in pl_pages("/api/custom_fields/?page_size=500"):
        opts = ((x.get("extra_data") or {}).get("select_options")) or []
        omap = {}
        for i, o in enumerate(opts):
            if isinstance(o, dict):
                omap[str(o.get("id"))] = o.get("label") or ""
            else:
                omap[str(i)] = str(o)
        fields[x["id"]] = {"name": x.get("name") or str(x["id"]), "type": x.get("data_type"), "options": omap}
    out["fields"] = fields
    out["ts"] = time.time()
    _names.update(out)
    return _names


def names_for(xs):
    """Names, reloaded when a document refers to an id we do not know yet (new tag …)."""
    n = load_names()
    for x in xs:
        if (x.get("correspondent") and x["correspondent"] not in n["correspondents"]) \
                or (x.get("document_type") and x["document_type"] not in n["document_types"]) \
                or any(t not in n["tags"] for t in x.get("tags") or []) \
                or any(f.get("field") not in n["fields"] for f in x.get("custom_fields") or []):
            return load_names(force=True)
    return n


def field_value(v, meta):
    if v is None or v == "" or v == [] or meta.get("type") == "documentlink":
        return ""
    t = meta.get("type")
    if t == "select":
        return str(meta.get("options", {}).get(str(v), v))
    if t == "monetary":
        m = re.match(r"^([A-Z]{3})?(-?\d+(?:\.\d+)?)$", str(v))
        if m:
            return ("%s %s" % (m.group(2), m.group(1) or "")).strip()
    if t == "boolean":
        return "ja" if v else "nein"
    return " ".join(str(v).split())[:2000]


def doc_record(x, names):
    tags = sorted(names["tags"].get(t, str(t)) for t in x.get("tags") or [])
    fields = []
    for f in x.get("custom_fields") or []:
        fm = names["fields"].get(f.get("field")) or {}
        v = field_value(f.get("value"), fm)
        if v:
            fields.append([fm.get("name") or str(f.get("field")), v, fm.get("type") or ""])
    fields.sort()
    notes = []
    for n in x.get("notes") or []:
        t = " ".join(str(n.get("note") if isinstance(n, dict) else n or "").split())
        if t:
            notes.append(t[:2000])
    rec = {"id": x["id"], "modified": x.get("modified") or "", "title": x.get("title") or "",
           "created": (x.get("created") or "")[:10],
           "corr": names["correspondents"].get(x.get("correspondent"), "") if x.get("correspondent") else "",
           "dtype": names["document_types"].get(x.get("document_type"), "") if x.get("document_type") else "",
           "tags": tags, "fields": fields, "notes": notes, "asn": x.get("archive_serial_number")}
    rec["meta_hash"] = sha(json.dumps([rec[k] for k in ("title", "created", "corr", "dtype", "tags", "fields",
                                                        "notes", "asn")], ensure_ascii=False))
    return rec


def excluded(rec):
    return bool(EXCLUDE & set(rec["tags"]))


def amount_of(rec):
    return ", ".join(v for _n, v, t in rec["fields"] if t == "monetary")


def summary_field(rec):
    for name, v, _t in rec["fields"]:
        if name.lower() in ("summary", "zusammenfassung", "beschreibung", "description"):
            return v
    return ""


def doc_url(did):
    return "%s/documents/%d/details" % (PL_URL, did)


# --- passages ------------------------------------------------------------------------------

def norm_text(s):
    s = (s or "").replace("\r\n", "\n").replace("\r", "\n").replace("\f", "\n\n")
    s = re.sub(r"[ \t ]+", " ", s)
    s = re.sub(r" *\n *", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _pieces(text, a, b, size):
    """Span a..b cut into pieces ≤ size: at sentence ends, else at a space, else hard."""
    out = []
    while b - a > size:
        seg, cut = text[a:a + size], -1
        for m in re.finditer(r"[.!?;:](?=\s)", seg):
            cut = m.end()
        if cut < size * 0.4:
            sp = seg.rfind(" ")
            cut = sp if sp > size * 0.4 else size
        out.append((a, a + cut))
        a += cut
        while a < b and text[a] == " ":
            a += 1
    if b > a:
        out.append((a, b))
    return out


def split_chunks(text):
    """Passages of ~CHUNK_TARGET chars: whole lines (invoice lines stay intact), a paragraph
    break preferred as the end, ~CHUNK_OVERLAP chars of whole lines repeated. → [(start, end)]"""
    if not text.strip():
        return []
    if len(text) <= CHUNK_TARGET * 4 // 3:
        return [(0, len(text))]
    units = []
    for m in re.finditer(r"[^\n]*\n|[^\n]+$", text):
        a, b = m.span()
        units.extend(_pieces(text, a, b, CHUNK_TARGET) if b - a > CHUNK_TARGET else [(a, b)])
    out, i, n = [], 0, len(units)
    while i < n:
        start, j = units[i][0], i
        while j + 1 < n and units[j + 1][1] - start <= CHUNK_TARGET:
            j += 1
        if j + 1 < n:   # prefer to end at a blank line in the last 40 %
            for k in range(j, i, -1):
                if not text[units[k][0]:units[k][1]].strip() and units[k][1] - start >= CHUNK_TARGET * 0.6:
                    j = k
                    break
        end = units[j][1]
        if text[start:end].strip():
            out.append((start, end))
        if j + 1 >= n:
            break
        nxt = j + 1
        while nxt - 1 > i and end - units[nxt - 1][0] <= CHUNK_OVERLAP:
            nxt -= 1
        i = max(nxt, i + 1)
    return out


def header(rec):
    parts = [rec["title"] or "(ohne Titel)"] + [p for p in (rec["dtype"], rec["corr"], rec["created"]) if p]
    amt = amount_of(rec)
    return "Dokument: " + " · ".join(parts) + (" · Betrag: " + amt if amt else "")


def card_text(rec, card):
    lines = [header(rec)]
    if rec["tags"]:
        lines.append("Tags: " + ", ".join(rec["tags"]))
    for name, v, _t in rec["fields"]:
        lines.append("%s: %s" % (name, v[:600]))
    for n in rec["notes"]:
        lines.append("Notiz: " + n[:600])
    if card:
        if card.get("summary_de"):
            lines.append("Zusammenfassung: " + card["summary_de"])
        if card.get("summary_ru"):
            lines.append("Kurz (RU): " + card["summary_ru"])
        if card.get("kind"):
            lines.append("Art: " + card["kind"])
        if card.get("keywords"):
            lines.append("Stichwörter: " + ", ".join(card["keywords"]))
        if card.get("items"):
            lines.append("Positionen: " + "; ".join(card["items"]))
        if card.get("amounts"):
            lines.append("Beträge: " + "; ".join("%s (%s)" % (a.get("value"), a.get("what")) for a in card["amounts"]))
        if card.get("dates"):
            lines.append("Daten: " + "; ".join("%s (%s)" % (a.get("date"), a.get("what")) for a in card["dates"]))
    return "\n".join(lines)[:6000]


def embed_text(rec, kind, text, ctx):
    if kind == "card":
        return text
    k = ctx or summary_field(rec)[:300]
    return header(rec) + "\n" + ("Kontext: " + k + "\n" if k else "") + text


def ekey(etext):
    return sha(EMBED_ID + "\n" + etext)


def ckey(did, text_hash):
    return sha("%d:%s:%d" % (did, text_hash, CTX_V))


def card_hash_for(content_hash):
    return "%s:%d" % (content_hash, CARD_V)


# --- indexing ------------------------------------------------------------------------------

DOC_LOCK = threading.Lock()     # one document (re)index at a time (detector vs enricher)


def read_doc(did, with_content=False):
    cols = "*" if with_content else ("id, modified, changed, rec, content_hash, meta_hash, chunker, model, card, "
                                     "card_hash, ctx_v, nchunks, wait")
    with ro() as c:
        r = c.execute("SELECT %s FROM docs WHERE id=?" % cols, (did,)).fetchone()
    return dict(r) if r else None


def index_record(rec, content, force=False, why=""):
    """(Re)build one document's passages, embeddings and FTS rows. → True when it changed."""
    did = rec["id"]
    rec["content_hash"] = sha(content)
    with DOC_LOCK:
        old = read_doc(did)
        if old and not force and old["content_hash"] == rec["content_hash"] and old["meta_hash"] == rec["meta_hash"] \
                and old["chunker"] == CHUNKER_V and old["model"] == EMBED_ID:
            if old["modified"] != rec["modified"]:
                WRITER.call(lambda c: c.execute("UPDATE docs SET modified=? WHERE id=?", (rec["modified"], did)))
            return False
        card = None
        if old and old["card"] and old["card_hash"] == card_hash_for(rec["content_hash"]):
            card = json.loads(old["card"])
        spans = split_chunks(content)
        with ro() as c:
            ctxs = {}
            for a, b in spans:
                k = ckey(did, sha(content[a:b]))
                r = c.execute("SELECT v FROM ctx WHERE k=?", (k,)).fetchone()
                if r:
                    ctxs[k] = r[0]
        rows = [{"ord": -1, "kind": "card", "start": 0, "end": 0, "text": card_text(rec, card), "ctx": None, "ckey": None}]
        for i, (a, b) in enumerate(spans):
            t = content[a:b]
            k = ckey(did, sha(t))
            rows.append({"ord": i, "kind": "text", "start": a, "end": b, "text": t, "ctx": ctxs.get(k), "ckey": k})
        for r in rows:
            r["text_hash"] = sha(r["text"])
            r["etext"] = embed_text(rec, r["kind"], r["text"], r["ctx"])
            r["ekey"] = ekey(r["etext"])
        with ro() as c:
            have = set()
            keys = list({r["ekey"] for r in rows})
            for k in range(0, len(keys), 500):
                part = keys[k:k + 500]
                have.update(x[0] for x in c.execute("SELECT k FROM emb WHERE k IN (%s)" % ",".join("?" * len(part)), part))
        missing = [r for r in rows if r["ekey"] not in have]
        uniq = {}
        for r in missing:
            uniq.setdefault(r["ekey"], r["etext"])
        vecs = dict(zip(uniq.keys(), embed_texts(list(uniq.values())))) if uniq else {}
        changed = time.time() if (not old or old["content_hash"] != rec["content_hash"]
                                  or old["meta_hash"] != rec["meta_hash"]) \
            else (old["changed"] if old["changed"] is not None else time.time())
        nt = len(spans)
        ctx_v = (old["ctx_v"] if old and old["content_hash"] == rec["content_hash"] else 0) or 0
        wait = 1 if WAIT_TAGS & set(rec["tags"]) else 0
        public = {k: rec[k] for k in ("id", "title", "created", "corr", "dtype", "tags", "fields", "notes", "asn")}

        def apply(c):
            old_ids = [x[0] for x in c.execute("SELECT id FROM chunks WHERE doc_id=?", (did,))]
            for cid in old_ids:
                c.execute("DELETE FROM fts_words WHERE rowid=?", (cid,))
                c.execute("DELETE FROM fts_tri WHERE rowid=?", (cid,))
            c.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
            for k, blob in vecs.items():
                c.execute("INSERT OR REPLACE INTO emb(k, v) VALUES(?, ?)", (k, blob))
            c.execute("""INSERT OR REPLACE INTO docs(id, modified, changed, rec, content, content_hash, meta_hash,
                         chunker, model, card, card_hash, ctx_v, nchunks, wait, title, created, corr, dtype, tagstr, amount)
                         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (did, rec["modified"], changed, json.dumps(public, ensure_ascii=False), content,
                       rec["content_hash"], rec["meta_hash"], CHUNKER_V, EMBED_ID,
                       # an empty card ({}: no text, no fields) is a finished card too
                       json.dumps(card, ensure_ascii=False) if card is not None else None,
                       card_hash_for(rec["content_hash"]) if card is not None else None, ctx_v, nt, wait,
                       rec["title"], rec["created"], rec["corr"], rec["dtype"],
                       "|" + "|".join(rec["tags"]) + "|", amount_of(rec)))
            new = []
            for r in rows:
                cur = c.execute("""INSERT INTO chunks(doc_id, ord, kind, start, end, text, text_hash, ctx, ckey, ekey)
                                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                                (did, r["ord"], r["kind"], r["start"], r["end"], r["text"], r["text_hash"],
                                 r["ctx"], r["ckey"], r["ekey"]))
                cid = cur.lastrowid
                c.execute("INSERT INTO fts_words(rowid, body) VALUES(?, ?)", (cid, r["etext"]))
                c.execute("INSERT INTO fts_tri(rowid, body) VALUES(?, ?)", (cid, r["text"]))
                blob = vecs.get(r["ekey"])
                if blob is None:
                    blob = c.execute("SELECT v FROM emb WHERE k=?", (r["ekey"],)).fetchone()[0]
                new.append((cid, did, blob))
            return old_ids, new

        old_ids, new = WRITER.call(apply)
        VEC.remove(old_ids)
        VEC.add(new)
    STATS["last_change"] = {"ts": time.time(), "doc": did, "why": why}
    if why:
        log("indexed %d (%s): %d passages, %d embedded" % (did, why, nt, len(vecs)))
    return True


def remove_doc(did, why):
    with DOC_LOCK:
        def apply(c):
            ids = [x[0] for x in c.execute("SELECT id FROM chunks WHERE doc_id=?", (did,))]
            for cid in ids:
                c.execute("DELETE FROM fts_words WHERE rowid=?", (cid,))
                c.execute("DELETE FROM fts_tri WHERE rowid=?", (cid,))
            c.execute("DELETE FROM chunks WHERE doc_id=?", (did,))
            n = c.execute("DELETE FROM docs WHERE id=?", (did,)).rowcount
            return ids, n
        ids, n = WRITER.call(apply)
        VEC.remove(ids)
    if n:
        STATS["last_change"] = {"ts": time.time(), "doc": did, "why": why}
        log("removed %d (%s)" % (did, why))


def rebuild_doc(did, why):
    """Re-embed from the stored text + metadata (card/context/model/chunker change)."""
    d = read_doc(did, with_content=True)
    if not d:
        return False
    rec = json.loads(d["rec"])
    rec["modified"], rec["meta_hash"] = d["modified"], d["meta_hash"]
    return index_record(rec, d["content"] or "", force=True, why=why)


def index_from_paperless(x, names, why):
    rec = doc_record(x, names)
    if excluded(rec):
        remove_doc(rec["id"], "excluded tag")
        return
    index_record(rec, norm_text(x.get("content"))[:DOC_MAX_CHARS], why=why)


def parse_ts(s):
    s = (s or "").strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"   # Python 3.9's fromisoformat does not know "Z"
    return datetime.datetime.fromisoformat(s)


def local_docs():
    with ro() as c:
        return {r[0]: dict(r) for r in c.execute(
            "SELECT id, modified, meta_hash, content_hash, chunker, model FROM docs")}


def fetch_full(ids):
    out = []
    for k in range(0, len(ids), 50):
        part = ids[k:k + 50]
        out.extend(pl_pages("/api/documents/?" + urlencode({"id__in": ",".join(map(str, part)), "page_size": 100,
                                                            "fields": FIELDS_FULL})))
    return out


def poll():
    wm = meta_get("watermark")
    if not wm:
        return          # the first reconcile sets it
    since = (parse_ts(wm) - datetime.timedelta(minutes=5)).isoformat()
    xs = list(pl_pages("/api/documents/?" + urlencode({"modified__gt": since, "ordering": "modified,id",
                                                       "page_size": 100, "fields": FIELDS_FULL})))
    STATS["last_poll"] = time.time()
    if not xs:
        return
    names = names_for(xs)
    local = local_docs()
    for x in xs:
        l = local.get(x["id"])
        if l and l["modified"] == x.get("modified") and l["model"] == EMBED_ID:
            continue
        if not budget_ok():
            break       # the reconcile in the work window picks the rest up
        index_from_paperless(x, names, "changed" if l else "new")
    newest = max(xs, key=lambda x: parse_ts(x.get("modified") or wm)).get("modified")
    if newest and parse_ts(newest) > parse_ts(wm):
        meta_set("watermark", newest)


def reconcile(deep=False):
    """The whole document list (without text) against the index: new, changed (modified,
    metadata incl. renamed names), deleted/trashed/excluded and restored documents."""
    t0 = time.time()
    names = load_names(force=True)
    xs = list(pl_pages("/api/documents/?" + urlencode({"page_size": 100 if deep else 250, "ordering": "id",
                                                       "fields": FIELDS_FULL if deep else FIELDS_META})))
    local = local_docs()
    seen = set()
    todo = []      # (priority, id, x, needs_content, why)
    for x in xs:
        rec = doc_record(x, names)
        did = rec["id"]
        if excluded(rec):
            if did in local:
                remove_doc(did, "excluded tag")
            continue
        seen.add(did)
        l = local.get(did)
        if not l:
            todo.append((1, -did, x, True, "new"))
        elif l["modified"] != rec["modified"]:
            todo.append((0, -did, x, True, "modified"))
        elif deep and sha(norm_text(x.get("content"))[:DOC_MAX_CHARS]) != l["content_hash"]:
            todo.append((0, -did, x, True, "text differs"))
        elif l["meta_hash"] != rec["meta_hash"]:
            todo.append((0, -did, x, False, "metadata"))
        elif l["chunker"] != CHUNKER_V or l["model"] != EMBED_ID:
            todo.append((2, -did, x, False, "rebuild"))
    for did in set(local) - seen:
        remove_doc(did, "gone from paperless")
    todo.sort(key=lambda t: (t[0], t[1]))
    STATS["pending"] = len(todo)
    # Watermark first: what this run cannot finish (night budget, errors) is found again by
    # the next reconcile, which compares every document's `modified` anyway.
    if xs:
        newest = max(xs, key=lambda x: parse_ts(x.get("modified") or "1970-01-01T00:00:00+00:00")).get("modified")
        wm = meta_get("watermark")
        if newest and (not wm or parse_ts(newest) > parse_ts(wm)):
            meta_set("watermark", newest)
    bulk = len(todo) > NIGHT_DOCS_PER_HOUR
    if bulk:
        log("reconcile: %d documents to (re)index%s" % (len(todo), "" if in_window() else
                                                        " — outside the work window only %d/h" % NIGHT_DOCS_PER_HOUR))
        STATS["build"] = {"total": len(todo), "done": 0, "started": time.time()}
    done = 0
    for k in range(0, len(todo), 25):
        batch = todo[k:k + 25]
        need = [t[2]["id"] for t in batch if t[3] and "content" not in t[2]]
        full = {x["id"]: x for x in fetch_full(need)} if need else {}
        for _p, _d, x, needs_content, why in batch:
            if bulk:
                waited = 0
                while not gpu_free() and waited < 900:
                    time.sleep(15)
                    waited += 15
            if not budget_ok():
                STATS["pending"] = len(todo) - done
                return
            if needs_content:
                x = full.get(x["id"], x) if "content" not in x else x
                if "content" not in x:
                    continue    # deleted meanwhile
                index_from_paperless(x, names, why if not bulk else "")
            else:
                d = read_doc(x["id"], with_content=True)
                rec = doc_record(x, names)
                index_record(rec, d["content"] or "", force=(why == "rebuild"), why=why if not bulk else "")
            done += 1
            STATS["pending"] = len(todo) - done
            if bulk:
                STATS["build"]["done"] = done
                if done % 100 == 0:
                    log("reconcile: %d/%d" % (done, len(todo)))
    if deep:
        def clean(c):
            a = c.execute("DELETE FROM emb WHERE k NOT IN (SELECT ekey FROM chunks)").rowcount
            b = c.execute("DELETE FROM ctx WHERE k NOT IN (SELECT ckey FROM chunks WHERE ckey IS NOT NULL)").rowcount
            return a, b
        a, b = WRITER.call(clean)
        meta_set("last_deep", time.time())
        STATS["last_deep"] = time.time()
        log("deep check: %d documents, %d stale embeddings and %d contexts removed" % (len(xs), a, b))
    STATS["last_reconcile"] = time.time()
    if todo or deep:
        log("reconcile: %d documents in paperless, %d (re)indexed in %.0f s" % (len(seen), done, time.time() - t0))
    if bulk:
        STATS["build"] = None


RECONCILE_NOW = threading.Event()


def detector():
    last_rec = 0.0
    while True:
        try:
            if not PL_URL or not PL_TOKEN:
                note_error("no paperless URL/token (PAPERLESS_OCR_URL / PAPERLESS_OCR_TOKEN)")
            elif RECONCILE_NOW.is_set() or time.time() - last_rec >= RECONCILE_SEC or not meta_get("watermark"):
                RECONCILE_NOW.clear()
                deep = in_window() and time.time() - float(meta_get("last_deep") or 0) > DEEP_DAYS * 86400 \
                    and len(VEC) > 0
                reconcile(deep=deep)
                last_rec = time.time()
                STATS["error"] = None
            else:
                poll()
        except Transient as e:
            note_error(str(e))
        except Exception as e:
            note_error("detector: %s" % e)
            traceback.print_exc()
        RECONCILE_NOW.wait(POLL_SEC)


# --- enrichment (work window only) ---------------------------------------------------------

ENRICH_SYSTEM = """You index a family's document archive (paperless-ngx: letters, invoices, contracts, insurance, medical and tax papers; mostly German, some Russian) for a search engine. The user message holds ONE document (metadata and the beginning of its text) and at its end ONE task. Reply with ONE JSON object only. Use only what the document says.

TASK: CARD
Reply {"summary_de": "...", "summary_ru": "...", "keywords": ["..."], "kind": "...", "amounts": [{"value": "...", "what": "..."}], "dates": [{"date": "YYYY-MM-DD", "what": "..."}], "items": ["..."]}
- summary_de: 2-3 German sentences: what the document is, who sent it to whom, what it is about, the key facts (amounts, periods, deadlines, contract or customer numbers).
- summary_ru: the same in 1-2 Russian sentences.
- keywords: 8-20 search words a family member might use, in German AND Russian: the generic term for every product, brand or model name (e.g. a bed product name -> Matratze, Bett, and the Russian word), the kind of document, the subject, the shop or company, places. Words, not sentences.
- kind: one or two German words (Rechnung, Angebot, Gutschrift, Vertrag, Bescheid, Brief, Arztbrief, Kontoauszug, Versicherungsschein, Handbuch, ...).
- amounts: the important money amounts and what they are for (total, monthly fee, refund), at most 6. dates: important dates (issued, due, valid until, appointment), at most 6. items: products or services listed, at most 10, each with its generic term. Empty lists when there is nothing.

TASK: CONTEXT
The task also contains one passage of this document. Reply {"context": "..."}: 1-2 German sentences that place the passage in the document for a search engine: which document (kind, sender, date), what this passage is about, its key facts; explain product or model names with their generic term. Do not copy the passage."""


def doc_block(did, rec, content, card=None):
    """Stable per document: identical for the card call and every context call, so oMLX's
    prefix cache keeps the document; the card summary (context stage only) comes last."""
    fields = "; ".join("%s: %s" % (n, v[:300]) for n, v, _t in rec["fields"])
    lines = ["Document %d" % did, "Title: %s" % rec["title"],
             "Type: %s | Sender: %s | Date: %s" % (rec["dtype"] or "-", rec["corr"] or "-", rec["created"] or "-")]
    if rec["tags"]:
        lines.append("Tags: " + ", ".join(rec["tags"]))
    if fields:
        lines.append("Fields: " + fields)
    shown = content[:PREFIX_CHARS]
    lines.append("Text (%d characters%s):" % (len(content), "" if len(content) <= PREFIX_CHARS else ", beginning shown"))
    lines.append(shown)
    out = "\n".join(lines)
    if card and len(content) > PREFIX_CHARS and card.get("summary_de"):
        out += "\n\nSummary of the whole document: " + card["summary_de"]
    return out


def _strs(v, n, size):
    if not isinstance(v, list):
        return []
    return [" ".join(str(x).split())[:size] for x in v if isinstance(x, (str, int, float)) and str(x).strip()][:n]


def clean_card(r):
    if not isinstance(r, dict):
        return {}
    pairs = lambda v, a, b: [{a: " ".join(str(x.get(a) or "").split())[:60], b: " ".join(str(x.get(b) or "").split())[:120]}
                             for x in (v if isinstance(v, list) else []) if isinstance(x, dict) and x.get(a)][:6]
    # gemma sometimes packs all keywords into ONE string ("a, b, c") — split it, or the 60-char cap cuts it
    kws, seen = [], set()
    for x in (r.get("keywords") if isinstance(r.get("keywords"), list) else []):
        if isinstance(x, (str, int, float)):
            for p in re.split(r"[,;]", str(x)):
                k = " ".join(p.split()).lower()
                if k and k not in seen:
                    seen.add(k)
                    kws.append(p)
    return {"summary_de": " ".join(str(r.get("summary_de") or "").split())[:800],
            "summary_ru": " ".join(str(r.get("summary_ru") or "").split())[:600],
            "keywords": _strs(kws, 24, 60), "kind": " ".join(str(r.get("kind") or "").split())[:60],
            "amounts": pairs(r.get("amounts"), "value", "what"), "dates": pairs(r.get("dates"), "date", "what"),
            "items": _strs(r.get("items"), 10, 120)}


_fails = {}


def next_job():
    """Documents paperless changed in the last two days first and completely (card, then
    contexts — a new scan is what gets asked about), then the backlog: all cards, then all
    contexts, small to large."""
    ready = time.time() - SETTLE_SEC
    recent = (datetime.date.today() - datetime.timedelta(days=2)).isoformat()
    skip = [k for k, n in _fails.items() if n >= 2] or [0]
    q = ",".join("?" * len(skip))
    current = "(card_hash = content_hash || ':%d')" % CARD_V
    with ro() as c:
        r = c.execute("""SELECT id, %s FROM docs WHERE modified >= ? AND changed < ? AND wait = 0 AND id NOT IN (%s)
                         AND (card_hash IS NULL OR NOT %s OR (nchunks > 1 AND ctx_v != ?))
                         ORDER BY length(content), id LIMIT 1""" % (current, q, current),
                      [recent, ready] + skip + [CTX_V]).fetchone()
        if r:
            return ("ctx" if r[1] else "card"), r[0]
        r = c.execute("""SELECT id FROM docs WHERE (card_hash IS NULL OR NOT %s)
                         AND changed < ? AND wait = 0 AND id NOT IN (%s) ORDER BY length(content), id LIMIT 1"""
                      % (current, q), [ready] + skip).fetchone()
        if r:
            return "card", r[0]
        r = c.execute("""SELECT id FROM docs WHERE %s AND nchunks > 1 AND ctx_v != ?
                         AND changed < ? AND wait = 0 AND id NOT IN (%s) ORDER BY length(content), id LIMIT 1"""
                      % (current, q), [CTX_V, ready] + skip).fetchone()
        if r:
            return "ctx", r[0]
    return None


def make_card(did):
    d = read_doc(did, with_content=True)
    rec, content = json.loads(d["rec"]), d["content"] or ""
    if len(content.strip()) < 30 and not rec["fields"]:
        card = {}
    else:
        msgs = [{"role": "system", "content": ENRICH_SYSTEM},
                {"role": "user", "content": doc_block(did, rec, content) + "\n\nTASK: CARD"}]
        card = clean_card(llm(msgs, 900, tag="card %d" % did))
    h = card_hash_for(d["content_hash"])
    WRITER.call(lambda c: c.execute("UPDATE docs SET card=?, card_hash=? WHERE id=? AND content_hash=?",
                                    (json.dumps(card, ensure_ascii=False), h, did, d["content_hash"])))
    rebuild_doc(did, "")


CONTEXT_TAIL = ('\n\nNow do TASK: CONTEXT for this passage, not a card. '
                'Reply only {"context": "..."} with 1-2 German sentences.')


def context_messages(prefix, passage):
    """Seen live: with the task only BEFORE the passage gemma wrote a whole card instead and hit
    max_tokens — the reminder after the passage fixes it. The prefix stays first for the cache."""
    return [{"role": "system", "content": ENRICH_SYSTEM},
            {"role": "user", "content": prefix + "\n\nTASK: CONTEXT\nPassage:\n" + passage + CONTEXT_TAIL}]


CTX_MAX_TOKENS = 160   # 1-2 sentences are 40-110 tokens; a longer reply is a runaway anyway


def _salvage_context(raw):
    """The "context" string of a cut-off reply, trimmed to whole sentences (None if too little)."""
    m = re.search(r'"context"\s*:\s*"((?:[^"\\]|\\.)*)', raw or "")
    if not m:
        return None
    s = m.group(1)
    try:
        s = json.loads('"%s"' % s.rstrip("\\"))
    except ValueError:
        pass
    parts = re.split(r"(?<=[.!?])\s+", " ".join(s.split()))
    whole = [p for p in parts[:2] if p.endswith((".", "!", "?"))]
    out = " ".join(whole)
    return out if len(out) >= 40 else None


def context_for(prefix, passage):
    """One passage -> (context, how). Never raises on a bad reply. Seen live 2026-12-09 on letter
    footers (signature, board, address): gemma answered with a keyword LIST and ran to max_tokens,
    which failed the whole document twice — and kept the contexts of its other passages unused.
    Now: a cut-off "context" is trimmed to whole sentences, else one warmer retry, else "" (the
    passage then embeds with the summary field like before enrichment)."""
    for temp in (0.2, 0.7):
        body = {"model": AI_MODEL, "messages": context_messages(prefix, passage), "max_tokens": CTX_MAX_TOKENS,
                "temperature": temp, "response_format": {"type": "json_object"}}
        d = gw_post("/v1/chat/completions", body, timeout=120)
        choice = (d.get("choices") or [{}])[0]
        raw = ((choice.get("message") or {}).get("content") or "").strip()
        if choice.get("finish_reason") != "length":
            try:
                res = parse_json_reply(raw)
                ctx = " ".join(str(res.get("context") or "").split()) if isinstance(res, dict) else ""
                if ctx:
                    return ctx[:500], "ok"
            except ValueError:
                pass
        ctx = _salvage_context(raw)
        if ctx:
            return ctx[:500], "trimmed"
    return "", "empty"


def make_contexts(did):
    d = read_doc(did, with_content=True)
    rec, content = json.loads(d["rec"]), d["content"] or ""
    card = json.loads(d["card"]) if d["card"] else {}
    with ro() as c:
        rows = [dict(r) for r in c.execute("SELECT ckey, text FROM chunks WHERE doc_id=? AND kind='text' ORDER BY ord", (did,))]
        have = {r[0] for r in c.execute("SELECT k FROM ctx WHERE k IN (%s)" % ",".join("?" * len(rows)),
                                        [r["ckey"] for r in rows])} if rows else set()
    prefix = doc_block(did, rec, content, card)
    todo = [r for r in rows if r["ckey"] not in have]
    odd = {}
    for r in todo:
        if not (in_window() and gpu_free()):
            return False
        ctx, how = context_for(prefix, r["text"])
        if how != "ok":
            odd[how] = odd.get(how, 0) + 1
        WRITER.call(lambda c, k=r["ckey"], v=ctx: c.execute("INSERT OR REPLACE INTO ctx(k, v) VALUES(?, ?)", (k, v)))
    if todo:
        rebuild_doc(did, "")
    WRITER.call(lambda c: c.execute("UPDATE docs SET ctx_v=? WHERE id=? AND content_hash=?", (CTX_V, did, d["content_hash"])))
    log("contexts %d: %d passages%s" % (did, len(todo), "".join(" (%d %s)" % (n, k) for k, n in sorted(odd.items()))))
    return True


def enricher():
    was_open, paused_for = None, ""
    while True:
        try:
            open_ = ENRICH and in_window()
            if open_ != was_open:
                if was_open is not None:
                    log("enrichment %s (work hours %s)" % ("starts" if open_ else "stops", WORK_HOURS))
                was_open = open_
            if not open_:
                STATS["enrich"] = None
                time.sleep(60)
                continue
            why = busy_reason()
            if why != paused_for:
                log("enrichment paused: %s" % why if why else "enrichment resumes")
                paused_for = why
            if why:
                STATS["enrich"] = {"state": "paused", "why": why}
                time.sleep(15)
                continue
            job = next_job()
            if not job:
                STATS["enrich"] = {"state": "idle"}
                time.sleep(120)
                continue
            kind, did = job
            STATS["enrich"] = {"state": kind, "doc": did, "ts": time.time()}
            try:
                if kind == "card":
                    make_card(did)
                else:
                    make_contexts(did)
                _fails.pop(did, None)
            except Transient:
                raise
            except Exception as e:
                _fails[did] = _fails.get(did, 0) + 1
                log("enrich %s %d failed (%d): %s" % (kind, did, _fails[did], e))
        except Transient as e:
            note_error("enrich: %s" % e)
            time.sleep(60)
        except Exception as e:
            log("enricher: %s" % e)
            traceback.print_exc()
            time.sleep(60)


# --- search --------------------------------------------------------------------------------

ANALYZE_SYSTEM = """You turn a question about a family's document archive (paperless-ngx: German letters, invoices, contracts, insurance and tax papers, some Russian documents) into search terms. The question may be Russian, German or mixed.

Reply with ONE JSON object: {"de": "...", "keywords": ["..."], "date_from": "", "date_to": "", "correspondent": "", "document_type": ""}
- de: the question as a short German search phrase.
- keywords: 4-12 German words a matching document would contain: the German nouns of the question, synonyms, the generic term and typical specific terms (Matratze, Bett, Lattenrost; Reifen, Winterreifen, Felgen, Reifenwechsel), compound parts, a shop or brand name if the question names one. For a Russian matter add the Russian words too. No stop words, no operators, no wildcards.
- date_from / date_to: YYYY-MM-DD only when the question names a time ("2025", "last summer"), counted from the date given as today; else "".
- correspondent, document_type: only when the question names a sender or a kind of document explicitly; else ""."""

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
STOP = set("""der die das und oder ein eine einen einem einer zu zum zur von vom mit für fur auf aus bei im in
ist sind war wie was wer wann wo wieviel viel hat haben habe wir uns unser unsere ich du the and for how much
was ist""".split())


def analyze(question):
    msgs = [{"role": "system", "content": ANALYZE_SYSTEM},
            {"role": "user", "content": "Question: %s\nToday: %s" % (question, datetime.date.today().isoformat())}]
    try:
        r = llm(msgs, 300, timeout=8, tag="")
    except Exception as e:
        log("query analysis skipped: %s" % e)
        return {}
    if not isinstance(r, dict):
        return {}
    out = {"de": " ".join(str(r.get("de") or "").split())[:300], "keywords": _strs(r.get("keywords"), 16, 60)}
    for k in ("date_from", "date_to"):
        if DATE_RE.match(str(r.get(k) or "")):
            out[k] = r[k]
    for k in ("correspondent", "document_type"):
        if str(r.get(k) or "").strip():
            out[k] = str(r[k]).strip()[:80]
    return out


def terms_of(texts):
    out = []
    for t in texts:
        for w in re.findall(r"\w+", (t or "").lower()):
            if len(w) >= 3 and w not in STOP and not w.isdigit():
                out.append(w)
    return list(dict.fromkeys(out))


def fts_match(conn, table, terms, n, allowed):
    """BM25 / trigram hits → [(chunk id, doc id)]; every term quoted, joined with OR."""
    terms = [t.replace('"', "") for t in terms if len(t) >= 3]
    if not terms:
        return []
    q = " OR ".join('"%s"' % t for t in terms[:30])
    try:
        rows = conn.execute("SELECT f.rowid, c.doc_id FROM %s f JOIN chunks c ON c.id = f.rowid WHERE %s MATCH ? "
                            "ORDER BY f.rank LIMIT ?" % (table, table), (q, n * (4 if allowed is not None else 1))).fetchall()
    except sqlite3.OperationalError as e:
        log("fts %s: %s" % (table, e))
        return []
    return [(r[0], r[1]) for r in rows if allowed is None or r[1] in allowed][:n]


def allowed_docs(conn, f):
    """Hard filters (explicit arguments only) → set of doc ids, or None for no filter.
    Compared in Python: SQLite's lower() only knows ASCII (Cyrillic senders)."""
    f = {k: v for k, v in (f or {}).items() if v}
    if not f:
        return None
    out = set()
    for r in conn.execute("SELECT id, created, corr, dtype, tagstr FROM docs"):
        if f.get("date_from") and (r["created"] or "") < f["date_from"]:
            continue
        if f.get("date_to") and (r["created"] or "9999") > f["date_to"]:
            continue
        if f.get("correspondent") and f["correspondent"].lower() not in (r["corr"] or "").lower():
            continue
        if f.get("document_type") and f["document_type"].lower() not in (r["dtype"] or "").lower():
            continue
        if f.get("tag") and f["tag"].lower() not in (r["tagstr"] or "").lower():
            continue
        out.add(r["id"])
    return out


def clean_filters(f):
    f = f or {}
    out = {}
    for k in ("date_from", "date_to"):
        if DATE_RE.match(str(f.get(k) or "")):
            out[k] = f[k]
    for k in ("correspondent", "document_type", "tag"):
        v = " ".join(str(f.get(k) or "").split())[:80]
        if v:
            out[k] = v
    return out


def search(query, keywords=None, limit=8, filters=None, fast=False, pool=None, mode="rerank", analysis=None,
           per_doc=3, kw_dense=False, debug=False):
    """mode: rerank (default) | hybrid | dense | bm25 — the last three for --eval. per_doc caps the
    passages of one document in the rerank pool; kw_dense adds the keywords as a third dense query;
    debug returns the pool's document ids (--eval tuning)."""
    t0 = time.time()
    mark_busy()
    query = " ".join(str(query or "").split())[:1000]
    if not query:
        raise ValueError("empty query")
    limit = max(1, min(int(limit or 8), 20))
    filters = clean_filters(filters)
    kws = [" ".join(str(k).split())[:60] for k in (keywords or []) if str(k).strip()][:20]
    if analysis is None:
        analysis = {} if (kws or fast) else analyze(query)
    kws = kws or analysis.get("keywords") or []
    with ro() as c:
        allowed = allowed_docs(c, filters)
        lists = []
        if mode in ("rerank", "hybrid", "dense"):
            qs = [query] + ([analysis["de"]] if analysis.get("de") and analysis["de"].lower() != query.lower() else [])
            if kw_dense and kws:
                qs.append(", ".join(kws[:12]))
            for qv in embed_texts(qs):
                lists.append([cid for cid, _s in VEC.search(qv, 100, allowed)])
        if mode in ("rerank", "hybrid", "bm25"):
            lists.append([cid for cid, _d in fts_match(c, "fts_words", terms_of([query] + kws), 100, allowed)])
            lists.append([cid for cid, _d in fts_match(c, "fts_tri", terms_of(kws), 50, allowed)])
        fused = {}
        for lst in lists:
            for rank, cid in enumerate(lst):
                fused[cid] = fused.get(cid, 0.0) + 1.0 / (60 + rank + 1)
        if not fused:
            return {"hits": [], "low_confidence": True, "took_ms": int((time.time() - t0) * 1000), "keywords": kws}
        ids = list(fused)
        rows = {}
        for k in range(0, len(ids), 500):
            part = ids[k:k + 500]
            for r in c.execute("""SELECT c.id, c.doc_id, c.kind, c.text, c.ctx, d.title, d.created, d.corr, d.dtype,
                                  d.amount, d.tagstr FROM chunks c JOIN docs d ON d.id = c.doc_id
                                  WHERE c.id IN (%s)""" % ",".join("?" * len(part)), part):
                rows[r["id"]] = dict(r)
    hint = {k: analysis.get(k) for k in ("date_from", "date_to", "correspondent", "document_type") if analysis.get(k)}
    if hint:   # soft: one extra "vote" for passages of documents that fit the hints
        for cid, r in rows.items():
            if (not hint.get("date_from") or (r["created"] or "") >= hint["date_from"]) \
                    and (not hint.get("date_to") or (r["created"] or "9999") <= hint["date_to"]) \
                    and (not hint.get("correspondent") or hint["correspondent"].lower() in (r["corr"] or "").lower()) \
                    and (not hint.get("document_type") or hint["document_type"].lower() in (r["dtype"] or "").lower()):
                fused[cid] = fused.get(cid, 0) + 1.0 / 61
    order = sorted((cid for cid in fused if cid in rows), key=lambda cid: -fused[cid])
    n_doc, cand = {}, []
    size = pool or POOL
    for cid in order:
        did = rows[cid]["doc_id"]
        if n_doc.get(did, 0) >= per_doc:
            continue
        n_doc[did] = n_doc.get(did, 0) + 1
        cand.append(cid)
        if len(cand) >= (size if mode == "rerank" else limit * 3):
            break
    scored = [(cid, fused[cid]) for cid in cand]
    reranked = False
    if mode == "rerank" and cand:
        texts = []
        for cid in cand:
            r = rows[cid]
            head = " · ".join(p for p in (r["title"], r["dtype"], r["corr"], r["created"]) if p)
            texts.append((head + "\n" + (r["ctx"] + "\n" if r["ctx"] else "") + r["text"])[:RERANK_CHARS])
        try:
            scored = [(cand[i], s) for i, s in rerank(query, texts)]
            reranked = True
        except (Transient, ValueError) as e:
            log("rerank skipped: %s" % e)
    hits, by_doc = [], {}
    for cid, s in sorted(scored, key=lambda t: -t[1]):
        r = rows[cid]
        h = by_doc.get(r["doc_id"])
        if h is None:
            if len(hits) >= limit:
                continue
            h = {"doc_id": r["doc_id"], "title": r["title"], "date": r["created"], "correspondent": r["corr"],
                 "type": r["dtype"], "amount": r["amount"] or None,
                 "tags": [t for t in (r["tagstr"] or "").split("|") if t], "url": doc_url(r["doc_id"]),
                 "score": round(s, 4), "passages": []}
            by_doc[r["doc_id"]] = h
            hits.append(h)
        if len(h["passages"]) < 2:
            h["passages"].append({"kind": r["kind"], "text": r["text"][:1200], "context": r["ctx"]})
    top = hits[0]["score"] if hits else 0
    out = {"hits": hits, "low_confidence": (not hits) or (reranked and top < MIN_SCORE),
           "keywords": kws, "took_ms": int((time.time() - t0) * 1000)}
    if debug:
        out["pool"] = list(dict.fromkeys(rows[cid]["doc_id"] for cid in cand))
    return out


ASK_SYSTEM = """You answer questions about a family's own documents (paperless-ngx archive: letters, invoices, contracts; mostly German, some Russian). Use ONLY the numbered passages given; never use outside knowledge for facts and never guess.

Reply with ONE JSON object: {"answer": "...", "found": true, "refs": [numbers of the passages you used]}
- Answer in the language of the question (a Russian question gets a Russian answer), in one to five short sentences, and cite passages inline like [2].
- Several values (prices, dates): give the range or the total and say what they are.
- If the passages answer only part of it (an offer or a credit note instead of an invoice, a price without a date), say what they do show and what kind of document it is.
- Ignore passages that only match a word by accident.
- If nothing answers the question: found false, and say so in one sentence."""


def ask(question, keywords=None, filters=None):
    res = search(question, keywords=keywords, limit=6, filters=filters)
    blocks, refs = [], []
    for h in res["hits"]:
        for p in h["passages"]:
            refs.append(h)
            blocks.append("[%d] %s (document %d)\n%s%s" % (
                len(refs), " · ".join(x for x in (h["title"], h["type"], h["correspondent"], h["date"],
                                                   ("Betrag " + h["amount"]) if h["amount"] else "") if x),
                h["doc_id"], ("Kontext: " + p["context"] + "\n") if p["context"] else "", p["text"]))
    if not blocks:
        return {"answer": "", "found": False, "sources": [], "took_ms": res["took_ms"]}
    msgs = [{"role": "system", "content": ASK_SYSTEM},
            {"role": "user", "content": "Passages:\n\n%s\n\nQuestion: %s" % ("\n\n".join(blocks), question)}]
    r = llm(msgs, 700, timeout=120, tag="ask")
    used = [i for i in (r.get("refs") or []) if isinstance(i, int) and 1 <= i <= len(refs)]
    srcs, seen = [], set()
    for i in used or range(1, len(refs) + 1):
        h = refs[i - 1]
        if h["doc_id"] not in seen:
            seen.add(h["doc_id"])
            srcs.append({"n": i, "doc_id": h["doc_id"], "title": h["title"], "date": h["date"], "url": h["url"]})
    return {"answer": str(r.get("answer") or "").strip(), "found": bool(r.get("found")) and bool(used),
            "sources": srcs, "hits": res["hits"], "took_ms": res["took_ms"]}


def get_document(did, offset=0, max_chars=8000):
    d = read_doc(int(did), with_content=True)
    if not d:
        raise ValueError("unknown document %s (not in the index)" % did)
    rec, content = json.loads(d["rec"]), d["content"] or ""
    offset = max(0, int(offset or 0))
    max_chars = max(500, min(int(max_chars or 8000), 30000))
    card = json.loads(d["card"]) if d["card"] else {}
    part = content[offset:offset + max_chars]
    return {"doc_id": rec["id"], "title": rec["title"], "date": rec["created"], "correspondent": rec["corr"],
            "type": rec["dtype"], "tags": rec["tags"], "fields": {n: v for n, v, _t in rec["fields"]},
            "notes": rec["notes"], "summary": card.get("summary_de") or summary_field(rec) or None,
            "url": doc_url(rec["id"]), "chars": len(content), "offset": offset, "text": part,
            "next_offset": offset + len(part) if offset + len(part) < len(content) else None}


def list_documents(filters=None, limit=50):
    filters = clean_filters(filters)
    limit = max(1, min(int(limit or 50), 200))
    with ro() as c:
        allowed = allowed_docs(c, filters)
        rows = c.execute("SELECT id, title, created, corr, dtype, amount, tagstr FROM docs ORDER BY created DESC, id DESC").fetchall()
    out = [{"doc_id": r["id"], "title": r["title"], "date": r["created"], "correspondent": r["corr"],
            "type": r["dtype"], "amount": r["amount"] or None, "tags": [t for t in (r["tagstr"] or "").split("|") if t],
            "url": doc_url(r["id"])} for r in rows if allowed is None or r["id"] in allowed]
    return {"total": len(out), "documents": out[:limit]}


def list_facets():
    corr, types, tags = {}, {}, {}
    with ro() as c:
        for r in c.execute("SELECT corr, dtype, tagstr FROM docs"):
            if r["corr"]:
                corr[r["corr"]] = corr.get(r["corr"], 0) + 1
            if r["dtype"]:
                types[r["dtype"]] = types.get(r["dtype"], 0) + 1
            for t in (r["tagstr"] or "").split("|"):
                if t:
                    tags[t] = tags.get(t, 0) + 1
    srt = lambda d: [{"name": k, "count": v} for k, v in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {"correspondents": srt(corr), "document_types": srt(types), "tags": srt(tags)}


def status():
    with ro() as c:
        docs = c.execute("SELECT count(*) FROM docs").fetchone()[0]
        chunks = c.execute("SELECT count(*) FROM chunks WHERE kind='text'").fetchone()[0]
        cards = c.execute("SELECT count(*) FROM docs WHERE card_hash = content_hash || ':%d'" % CARD_V).fetchone()[0]
        ctx = c.execute("SELECT count(*) FROM docs WHERE card_hash = content_hash || ':%d' AND (nchunks <= 1 OR ctx_v = ?)"
                        % CARD_V, (CTX_V,)).fetchone()[0]
    return {"docs": docs, "passages": chunks, "cards_done": cards, "contexts_done": ctx, "vectors": len(VEC),
            "window": in_window(), "work_hours": WORK_HOURS, "enrich_on": ENRICH, "gpu_busy": not gpu_free(),
            "pending": STATS["pending"], "build": STATS["build"], "enrich": STATS["enrich"],
            "last_poll": STATS["last_poll"], "last_reconcile": STATS["last_reconcile"],
            "last_change": STATS["last_change"], "error": STATS["error"], "embed_model": EMBED_ID,
            "paperless": PL_URL}


# --- MCP -----------------------------------------------------------------------------------

_RO = {"readOnlyHint": True, "openWorldHint": False}
_FILTER_PROPS = {
    "date_from": {"type": "string", "description": "only documents dated on/after YYYY-MM-DD"},
    "date_to": {"type": "string", "description": "only documents dated on/before YYYY-MM-DD"},
    "correspondent": {"type": "string", "description": "sender (or part of the name), see list_facets"},
    "document_type": {"type": "string", "description": "document type (or part of it), see list_facets"},
    "tag": {"type": "string", "description": "tag (or part of it), see list_facets"},
}
MCP_TOOLS = [
    {"name": "search_documents",
     "description": "Search the family's paperless-ngx document archive (letters, invoices, contracts, insurance, "
                    "tax, medical; mostly German, some Russian) by meaning and keywords. Returns the best matching "
                    "documents with title, date, sender, type, amount, a link and the relevant passages. Questions "
                    "may be in any language; German keywords (synonyms, generic terms) improve the results.",
     "inputSchema": {"type": "object", "properties": dict({
         "query": {"type": "string", "description": "what you are looking for, in natural language"},
         "keywords": {"type": "array", "items": {"type": "string"},
                      "description": "optional German search words: synonyms, generic terms, compound parts"},
         "limit": {"type": "integer", "description": "max documents (default 8, max 20)"}}, **_FILTER_PROPS),
         "required": ["query"]},
     "annotations": _RO},
    {"name": "get_document",
     "description": "One document from the archive: metadata, summary and its full text in pages "
                    "(offset / next_offset).",
     "inputSchema": {"type": "object", "properties": {
         "doc_id": {"type": "integer"},
         "offset": {"type": "integer", "description": "character offset (default 0)"},
         "max_chars": {"type": "integer", "description": "characters per page (default 8000, max 30000)"}},
         "required": ["doc_id"]},
     "annotations": _RO},
    {"name": "list_documents",
     "description": "List documents by metadata only (no text search), newest first, with amount and link — e.g. "
                    "all invoices of one sender in a year.",
     "inputSchema": {"type": "object", "properties": dict({
         "limit": {"type": "integer", "description": "max documents (default 50, max 200)"}}, **_FILTER_PROPS)},
     "annotations": _RO},
    {"name": "list_facets",
     "description": "Senders (correspondents), document types and tags of the archive with their counts.",
     "inputSchema": {"type": "object", "properties": {}},
     "annotations": _RO},
]


def mcp_call(name, a):
    if name == "search_documents":
        return search(a.get("query"), keywords=a.get("keywords") if isinstance(a.get("keywords"), list) else None,
                      limit=a.get("limit") or 8, filters=a)
    if name == "get_document":
        return get_document(a.get("doc_id"), a.get("offset") or 0, a.get("max_chars") or 8000)
    if name == "list_documents":
        return list_documents(a, a.get("limit") or 50)
    if name == "list_facets":
        return list_facets()
    raise KeyError(name)


def mcp_handle(msg):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "docsearch", "version": "1.0"},
                   "instructions": "The family's paperless-ngx archive (mostly German documents, some Russian). "
                                   "Search with search_documents (German keywords help), read more with "
                                   "get_document, list by sender/type/date with list_documents. Name your sources "
                                   "with their link."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": MCP_TOOLS})
    if method == "tools/call":
        name, args = params.get("name"), params.get("arguments") or {}
        log("MCP %s %s" % (name, ",".join(sorted(args))))
        try:
            data = mcp_call(name, args if isinstance(args, dict) else {})
        except KeyError:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "unknown tool %s" % name}}
        except (ValueError, TypeError, Transient) as e:
            return ok({"content": [{"type": "text", "text": str(e)}], "isError": True})
        return ok({"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=1)}],
                   "isError": False})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "method not found: %s" % method}}


# --- HTTP ----------------------------------------------------------------------------------

UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docsearch-ui.html")


class Handler(BaseHTTPRequestHandler):
    server_version = "docsearch/1.0"

    def log_message(self, fmt, *args):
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

    def authed(self):
        if not TOKEN:
            self.send(503, {"error": "DOCSEARCH_TOKEN is not set (sudo bash setup.sh --apply)"})
            return False
        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth.encode("utf-8"), ("Bearer " + TOKEN).encode("utf-8")):
            self.send(401, {"error": "Authorization: Bearer <DOCSEARCH_TOKEN> required"}, extra={"WWW-Authenticate": "Bearer"})
            return False
        return True

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2000000:
            raise ValueError("request too large")
        raw = self.rfile.read(n) if n else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def run(self, fn):
        try:
            self.send(200, fn())
        except (ValueError, TypeError) as e:
            self.send(400, {"error": str(e)})
        except Transient as e:
            self.send(503, {"error": str(e)})
        except Exception as e:
            log("API error: %s" % e)
            traceback.print_exc()
            self.send(500, {"error": str(e)})

    def do_GET(self):
        u = urlparse(self.path)
        p, q = u.path.rstrip("/") or "/", parse_qs(u.query)
        if p == "/":
            try:
                with open(UI, "rb") as f:
                    return self.send(200, f.read(), "text/html; charset=utf-8")
            except OSError:
                return self.send(404, {"error": "docsearch-ui.html missing"})
        if p == "/health":
            keep = ("docs", "passages", "cards_done", "contexts_done", "vectors", "window", "pending")
            return self.run(lambda: dict([(k, v) for k, v in status().items() if k in keep],
                                         ok=STATS["error"] is None))
        if p == "/mcp":
            return self.send(405, {"error": "POST only (MCP streamable HTTP, JSON responses)"}, extra={"Allow": "POST"})
        if not p.startswith("/api/"):
            return self.send(404, {"error": "unknown path"})
        if not self.authed():
            return
        if p == "/api/status":
            return self.run(status)
        if p == "/api/document":
            return self.run(lambda: get_document((q.get("id") or ["0"])[0], (q.get("offset") or ["0"])[0],
                                                 (q.get("max_chars") or ["8000"])[0]))
        if p == "/api/facets":
            return self.run(list_facets)
        self.send(404, {"error": "unknown path"})

    def do_POST(self):
        p = urlparse(self.path).path.rstrip("/")
        if p == "/api/busy":
            if self.client_address[0] not in ("127.0.0.1", "::1"):
                return self.send(403, {"error": "localhost only"})
            mark_busy()
            return self.send(200, {"ok": True})
        if not self.authed():
            return
        if p == "/mcp":
            try:
                msg = self.body()
            except ValueError:
                return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            if isinstance(msg, list):
                out = [r for r in (mcp_handle(m) for m in msg if isinstance(m, dict)) if r]
            elif isinstance(msg, dict):
                out = mcp_handle(msg)
            else:
                return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}})
            if not out:
                return self.send(202, b"")
            return self.send(200, out)
        try:
            b = self.body()
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        if p == "/api/search":
            def do_search():
                r = search(b.get("query"), keywords=b.get("keywords"), limit=b.get("limit") or 8,
                           filters=b.get("filters"), fast=bool(b.get("fast")), pool=b.get("pool"))
                log("api search: %d hits in %d ms" % (len(r["hits"]), r["took_ms"]))   # no question text
                return r
            return self.run(do_search)
        if p == "/api/ask":
            def do_ask():
                r = ask(b.get("question") or b.get("query"), keywords=b.get("keywords"), filters=b.get("filters"))
                log("api ask: %s in %d ms" % ("answered" if r.get("found") else "nothing found", r["took_ms"]))
                return r
            return self.run(do_ask)
        if p == "/api/list":
            return self.run(lambda: list_documents(b.get("filters"), b.get("limit") or 50))
        if p == "/api/reconcile":
            RECONCILE_NOW.set()
            return self.send(200, {"ok": True})
        self.send(404, {"error": "unknown path"})


# --- evaluation (CLI) ----------------------------------------------------------------------

EVALQ_SYSTEM = """You write test questions for the search engine of a family's document archive. You get ONE document. Write two questions a family member would ask that THIS document answers: one in Russian, one in German. Use everyday words and paraphrase: do NOT copy product names, model names, company names, people's names, numbers or rare words from the document (ask "what did the new mattress cost", not "HÖVÅG 90x200"). Reply {"ru": "...", "de": "..."}."""


def eval_make(n=50):
    os.makedirs(EVAL_DIR, exist_ok=True)
    path = os.path.join(EVAL_DIR, "questions.jsonl")
    if os.path.exists(path) and "--force" not in sys.argv:
        print("%s exists — frozen on purpose (--force to overwrite)" % path)
        return
    with ro() as c:
        ids = [r[0] for r in c.execute("SELECT id FROM docs WHERE length(content) >= 300 ORDER BY id")]
    random.Random(7).shuffle(ids)
    out = []
    for did in ids[:n]:
        d = read_doc(did, with_content=True)
        rec = json.loads(d["rec"])
        msgs = [{"role": "system", "content": EVALQ_SYSTEM},
                {"role": "user", "content": doc_block(did, rec, (d["content"] or "")[:3000])}]
        try:
            r = llm(msgs, 200, tag="")
        except Exception as e:
            print("doc %d: %s" % (did, e))
            continue
        for lang in ("ru", "de"):
            q = " ".join(str(r.get(lang) or "").split())
            if q:
                out.append({"q": q, "lang": lang, "doc": did, "gen": True})
        print("doc %d: %s | %s" % (did, r.get("ru"), r.get("de")))
    with open(path, "w", encoding="utf-8") as f:
        for x in out:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    print("%d questions → %s (add real ones to real.jsonl: {\"q\": …, \"doc\": id})" % (len(out), path))


def paperless_baseline(kws, query):
    q = " OR ".join(kws[:6]) if kws else query
    d = pl_get("/api/documents/?" + urlencode({"query": q, "page_size": 10, "fields": "id"}))
    return [x["id"] for x in d.get("results") or []]


def pause_daemon():
    """--eval runs as its own process: ask the running daemon to pause its enrichment."""
    try:
        urlopen(Request("http://127.0.0.1:%d/api/busy" % PORT, data=b"{}", method="POST"), timeout=3).read()
    except Exception:
        pass


EVAL_DEFAULT = ["paperless", "bm25", "dense", "hybrid", "rerank20", "rerank30", "rerank40"]
EVAL_TUNE = ["rerank30", "rerank30-cap2", "rerank30-cap1", "rerank30-kw", "rerank40-cap2", "rerank40-cap1"]


def _variant(v):
    """"rerank30-cap2-kw" -> search kwargs; plain names: paperless | bm25 | dense | hybrid."""
    if not v.startswith("rerank"):
        return {"mode": v}
    m = re.match(r"rerank(\d+)((?:-cap\d+|-kw)*)$", v)
    if not m:
        raise ValueError("unknown variant %r" % v)
    cap = re.search(r"-cap(\d+)", m.group(2))
    return {"mode": "rerank", "pool": int(m.group(1)), "per_doc": int(cap.group(1)) if cap else 3,
            "kw_dense": "-kw" in m.group(2)}


def _frozen_analysis(qs, fresh=False):
    """The query analysis is an LLM call and varies run to run; freezing it per question makes two
    runs comparable (only the retrieval changes). Failed analyses are not stored."""
    path = os.path.join(EVAL_DIR, "analysis.json")
    cache = {}
    if os.path.exists(path) and not fresh:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
    new = 0
    for x in qs:
        if not cache.get(x["q"]):
            pause_daemon()
            a = analyze(x["q"])
            if a:
                cache[x["q"]] = a
                new += 1
    if new:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False)
    print("query analysis: %d frozen, %d new, %d failed" % (len(qs) - new, new, sum(not cache.get(x["q"]) for x in qs)))
    return cache


def _siblings():
    """doc -> documents of the same kind from the same sender (another REWE receipt, another year's
    bill): a generic generated question is answered by them too — counted separately as "R@5~"."""
    groups, of = {}, {}
    with ro() as c:
        for did, corr, dtype in c.execute("SELECT id, corr, dtype FROM docs"):
            if corr and dtype and corr.lower() not in ("unknown", "unbekannt"):
                groups.setdefault((corr, dtype), set()).add(did)
                of[did] = (corr, dtype)
    return lambda did: groups.get(of.get(did), {did}) | {did}


def eval_run(args=()):
    qs = []
    for name in ("questions.jsonl", "real.jsonl"):
        p = os.path.join(EVAL_DIR, name)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                qs.extend(json.loads(l) for l in f if l.strip())
    if not qs:
        print("no questions — run --eval-make first")
        return
    args = [a for a in args if not a.startswith("--")]
    variants = EVAL_TUNE if args[:1] == ["tune"] else (args[0].split(",") if args else EVAL_DEFAULT)
    specs = {v: _variant(v) for v in variants}
    frozen = _frozen_analysis(qs, fresh="--fresh-analysis" in sys.argv)
    sib = _siblings()
    stat = {v: {"r1": 0, "r5": 0, "r1s": 0, "r5s": 0, "mrr": 0.0, "ms": 0, "n": 0, "pool": 0} for v in variants}
    per = {v: {"ru": [0, 0], "de": [0, 0]} for v in variants}
    misses = []
    real = []   # (question, doc, {variant: rank}) for the hand-written questions
    base = "rerank30" if "rerank30" in variants else variants[-1]
    for i, x in enumerate(qs):
        pause_daemon()   # else the running daemon keeps enriching and competes for the GPU
        a = frozen.get(x["q"]) or {}
        ok = sib(x["doc"])
        if x.get("real"):
            real.append((x["q"], x["doc"], {}))
        for v in variants:
            t0 = time.time()
            pool = []
            try:
                if v == "paperless":
                    docs = paperless_baseline(a.get("keywords") or [], x["q"])
                else:
                    r = search(x["q"], limit=10, analysis=a, debug=True, **specs[v])
                    docs, pool = [h["doc_id"] for h in r["hits"]], r.get("pool") or []
            except Exception as e:
                print("%s: %s" % (v, e))
                docs = []
            s = stat[v]
            s["n"] += 1
            s["ms"] += int((time.time() - t0) * 1000)
            s["pool"] += x["doc"] in pool
            rank = docs.index(x["doc"]) + 1 if x["doc"] in docs else 0
            s["r1"] += rank == 1
            s["r1s"] += bool(docs) and docs[0] in ok
            s["r5s"] += any(d in ok for d in docs[:5])
            if 1 <= rank <= 5:
                s["r5"] += 1
                per[v][x.get("lang", "de")][0] += 1
            per[v][x.get("lang", "de")][1] += 1
            if rank:
                s["mrr"] += 1.0 / rank
            if x.get("real"):
                real[-1][2][v] = rank
            if v == base and not any(d in ok for d in docs[:5]):
                misses.append((x["q"], x["doc"], docs[:5]))
        if i % 20 == 19:
            print("  %d/%d questions" % (i + 1, len(qs)), flush=True)
    with ro() as c:
        stage = {"cards": c.execute("SELECT count(*) FROM docs WHERE card_hash IS NOT NULL").fetchone()[0],
                 "contexts": c.execute("SELECT count(*) FROM docs WHERE ctx_v = ? AND nchunks > 1", (CTX_V,)).fetchone()[0],
                 "docs": c.execute("SELECT count(*) FROM docs").fetchone()[0]}
    print("\n%d questions · %s · analysis frozen" % (len(qs), stage))
    print("R@5~ / R@1~ also count a document of the same kind from the same sender; pool = right doc reached the rerank")
    print("%-15s %6s %6s %6s %7s %7s %7s %6s %6s %6s" % ("variant", "R@1", "R@5", "MRR", "R@5 ru", "R@5 de", "R@1~",
                                                       "R@5~", "pool", "ms"))
    res = {"ts": time.strftime("%Y-%m-%d %H:%M"), "stage": stage, "n": len(qs), "frozen": True, "variants": {}}
    for v in variants:
        s, n = stat[v], max(1, stat[v]["n"])
        ru, de = per[v]["ru"], per[v]["de"]
        row = {"r1": round(s["r1"] / n, 3), "r5": round(s["r5"] / n, 3), "mrr": round(s["mrr"] / n, 3),
               "r5_ru": round(ru[0] / max(1, ru[1]), 3), "r5_de": round(de[0] / max(1, de[1]), 3),
               "r1s": round(s["r1s"] / n, 3), "r5s": round(s["r5s"] / n, 3),
               "pool": round(s["pool"] / n, 3) if v != "paperless" else None, "ms": s["ms"] // n}
        res["variants"][v] = row
        print("%-15s %6.3f %6.3f %6.3f %7.3f %7.3f %7.3f %6.3f %6s %6d" % (
            v, row["r1"], row["r5"], row["mrr"], row["r5_ru"], row["r5_de"], row["r1s"], row["r5s"],
            "-" if row["pool"] is None else "%.3f" % row["pool"], row["ms"]))
    with open(os.path.join(EVAL_DIR, "results.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps(res, ensure_ascii=False) + "\n")
    if real:
        print("\nreal questions, rank of the right document (0 = not in the top 10):")
        print("  %-6s %s" % ("doc", " ".join("%-14s" % v for v in variants)))
        for q, d, ranks in real:
            print("  %-6d %s %s" % (d, " ".join("%-14d" % ranks.get(v, 0) for v in variants), q))
    if misses:
        print("\nmisses (%s: neither the document nor a sibling in the top 5):" % base)
        for q, d, got in misses[:30]:
            print("  doc %d: %s → %s" % (d, q, got))


# --- main ----------------------------------------------------------------------------------

def main():
    os.makedirs(DATA, exist_ok=True)
    try:
        os.chmod(DATA, 0o700)
    except OSError:
        pass
    db_init()
    if "--eval-make" in sys.argv or "--eval" in sys.argv:
        WRITER.start()
        load_vectors()
        if "--eval-make" in sys.argv:
            i = sys.argv.index("--eval-make")
            n = int(sys.argv[i + 1]) if len(sys.argv) > i + 1 and sys.argv[i + 1].isdigit() else 50
            return eval_make(n)
        return eval_run(sys.argv[sys.argv.index("--eval") + 1:])
    log("starting: paperless %s, model %s/%s, work hours %s, port %d" % (PL_URL or "-", AI_MODEL, EMBED_ID,
                                                                          WORK_HOURS, PORT))
    WRITER.start()
    load_vectors()
    threading.Thread(target=detector, name="detector", daemon=True).start()
    threading.Thread(target=enricher, name="enricher", daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
