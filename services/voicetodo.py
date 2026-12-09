#!/usr/bin/env python3
"""Voice to-do service (com.local.voicetodo, LaunchDaemon as TARGET_USER, stdlib only).

Keeps ONE shared Apple Reminders list (VOICETODO_LIST, default "Дела") sorted by
urgency and effort:

- Spoken/typed commands arrive over a small LAN API (Home Assistant scripts, the
  living-room listener): add tasks, "what first?", mark done, undo.
- Entries made directly in Reminders (Siri on the Watch/iPhone, typing, other family
  members of the shared list) are picked up and assessed afterwards ("post-processing"):
  every open entry the service has not seen yet gets a clean title, a priority, a "⚡"
  for quick tasks and an assessment line in its notes. Entries it already processed are
  never touched again, so manual changes in the app (e.g. the priority) always win.

Apple Reminders are only reachable through EventKit from a GUI session of the account
signed in to iCloud, so all list access goes through the VoiceTodo.app bridge
(LaunchAgent com.local.voicetodo.bridge, 127.0.0.1:VOICETODO_BRIDGE_PORT). The
assessment is one JSON call to the local gateway (main-fast).
"""
import datetime
import difflib
import json
import os
import re
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import Request, urlopen

PORT = int(os.environ.get("VOICETODO_PORT") or 8766)
BRIDGE = "http://127.0.0.1:%s" % (os.environ.get("VOICETODO_BRIDGE_PORT") or "18766")
LIST = os.environ.get("VOICETODO_LIST") or "Дела"
DATA = os.environ.get("VOICETODO_DATA_DIR") or "/Users/Shared/voicetodo"
AI_URL = os.environ.get("VOICETODO_AI_URL") or "http://127.0.0.1:11434/v1/chat/completions"
AI_MODEL = os.environ.get("VOICETODO_AI_MODEL") or "main-fast"
NUMBERING = os.environ.get("VOICETODO_NUMBERING", "0") == "1"
ASSIGNEE_TAG = os.environ.get("VOICETODO_ASSIGNEE_TAG", "1") == "1"
QUICK_MIN = int(os.environ.get("VOICETODO_QUICK_MIN") or 15)
# Calendars read for "what is planned": comma list of names; empty = all except subscribed
# ones (holiday calendars). "-" = no calendar at all.
CALENDARS = (os.environ.get("VOICETODO_CALENDARS") or "").strip()
# Document questions: paperless-ngx full-text search (read only), URL/token from the wrapper.
PAPERLESS_URL = (os.environ.get("VOICETODO_PAPERLESS_URL") or "").rstrip("/")
PAPERLESS_TOKEN = os.environ.get("VOICETODO_PAPERLESS_TOKEN") or ""
# The own document index (com.local.docsearch, INSTALL_DOCSEARCH): searched first; the
# paperless full-text search stays the fallback when it is off, unreachable or finds nothing.
DOCSEARCH = os.environ.get("VOICETODO_DOCSEARCH", "0") == "1"
DOCSEARCH_URL = "http://127.0.0.1:%s" % (os.environ.get("VOICETODO_DOCSEARCH_PORT") or "8767")
DOCSEARCH_TOKEN = os.environ.get("VOICETODO_DOCSEARCH_TOKEN") or ""
DOC_MAX = 6          # documents per answer
DOC_CHARS = 2500     # characters per document into the prompt (excerpts around the hits)
SCAN_SEC = 60          # full scan at least this often, besides the bridge's change counter
UNDO_MIN = 15          # "undo" only reaches entries added within this many minutes

STATE_FILE = os.path.join(DATA, "state.json")
LOCK = threading.Lock()          # guards STATE and create/record sequences
STATE = {"processed": {}, "recent": []}

# EventKit priorities: 1 = high, 5 = medium, 9 = low, 0 = none
PRIO = {1: 1, 2: 5, 3: 9}
NOTE_URG = {1: "высокая", 2: "средняя", 3: "низкая"}
NOTE_RE = re.compile(r"^(Срочность:|Исходно:)")


class Transient(Exception):
    """Bridge or gateway not reachable right now — try again later."""


def log(msg):
    sys.stdout.write("%s [voicetodo] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    sys.stdout.flush()


# --- state -----------------------------------------------------------------------------

def load_state():
    global STATE
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            s = json.load(f)
        STATE = {"processed": s.get("processed") or {}, "recent": s.get("recent") or []}
    except FileNotFoundError:
        pass
    except Exception as e:
        log("state.json unreadable (%s) — starting empty" % e)


def save_state():
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(STATE, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def mark_processed(item_id, title, how):
    STATE["processed"][item_id] = {"ts": int(time.time()), "title": title, "how": how}


# --- bridge (EventKit) -----------------------------------------------------------------

def bridge(path, body=None, timeout=40):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = Request(BRIDGE + path, data=data, method="POST" if body is not None else "GET",
                  headers={"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        try:
            msg = json.loads(e.read().decode("utf-8")).get("error")
        except Exception:
            msg = ""
        if e.code == 503:
            raise Transient("bridge: %s" % msg)
        raise RuntimeError("bridge %s %s: HTTP %s %s" % ("POST" if body is not None else "GET", path, e.code, msg))
    except (URLError, socket.timeout, ConnectionError) as e:
        raise Transient("bridge not reachable (%s)" % getattr(e, "reason", e))


def open_items():
    return bridge("/reminders?list=" + quote(LIST))["items"]


def events(day_from, day_to):
    """Calendar events of the days day_from…day_to (inclusive) or None without permission."""
    if CALENDARS == "-":
        return None
    names = CALENDARS
    if not names:
        h = bridge("/health", timeout=10)
        if h.get("calendar_access") != "granted":
            return None
        names = ",".join(c["title"] for c in h.get("calendars") or [] if c.get("type") != "subscription")
        if not names:
            return []
    try:
        return bridge("/events?from=%s&to=%s&calendars=%s" % (day_from, day_to, quote(names)))["events"]
    except Transient:
        return None


# --- LLM -------------------------------------------------------------------------------

SYSTEM = """You keep a family's shared to-do list (Apple Reminders). People speak Russian, German or both mixed in one sentence. Speech recognition often writes German words in Cyrillic letters ("рейфенвексель" = "Reifenwechsel", "термин" = "Termin", "штойерэрклерунг" = "Steuererklärung") and sometimes mishears words.

Reply with ONE JSON object only:
{"intent": "add|update|next|agenda|docs|list|done|undo|none", "lang": "ru|de", "tasks": [{"title": "...", "urgency": 1, "minutes": 10, "due": null, "time": null, "assignee": null, "why": "..."}], "update": [], "done": [], "from": null, "to": null, "queries": [], "question": null}

intent:
- add: the input names one or more things to do, remember or buy. Every separate task is one entry in "tasks".
- next: asks what to do first / next / what is most important / what to do now or today, without naming another period.
- agenda: asks what is planned or what is going on for a day or period ("что у нас на выходных", "что на следующей неделе", "какие планы на завтра", "was steht am Wochenende an", "was haben wir nächste Woche"). "from" and "to" = first and last day, "YYYY-MM-DD"; use the Weekend / This week / Next week lines below.
- docs: a question whose answer is in the family's own papers — invoices, receipts, contracts, insurance, letters, warranties, manuals ("сколько стоил матрас", "когда мы покупали колёса для машины", "wann läuft der Handyvertrag aus", "какой номер договора страховки"). "question" = the question in full words; "queries" = one to three full-text searches for the document archive. The documents are mostly German, some Russian: write German keywords (also when asked in Russian), synonyms joined with OR, no dates. German packs words into compounds ("Luftmatratze", "Winterreifen"), so put * on both sides of a key word ("*matratz*", "*reifen*"); add likely shops or brands ("ikea", "jysk") when obvious.
- list: asks what is on the list or how many tasks there are.
- update: changes or adds a detail of a task that is ALREADY on the open list (a time, a day, the urgency, the wording, who does it) — "задача … будет в два часа", "перенеси … на завтра", "das mit dem Arzt ist dringend". "update" = [{"n": number of that open task, "title": null, "due": null, "time": null, "urgency": null, "assignee": null}] with only the changed fields filled. A time without a day: due stays null (the task keeps its day). Never use add for a task that is already on the list.
- done: says a task is finished. "done" = the numbers of the matching open tasks.
- undo: asks to cancel or delete what was just added ("отмени", "удали последнее", "rückgängig", "lösch das wieder").
- none: anything else — TV or background talk, unclear fragments, questions that are not about the list. Never invent a task.
Speech recognition sometimes puts a stray English word in front ("Oh", "The", "So") — ignore it.

Task fields:
- title: a short task in the input's own language and wording, without filler ("нужно", "надо", "не забыть", "bitte", "muss"), without the date/time and without who must do it. German words in Latin script with correct German spelling (also when they were recognised in Cyrillic), Russian words in Cyrillic. Never translate. First letter capital. Write it out in full words so it reads well aloud: no abbreviations (only names such as ADAC or IKEA stay), no symbols, small numbers as words ("две банки", "zwei Dosen").
- urgency: 1 = urgent (today or tomorrow, a deadline, health, safety, money penalty, someone is waiting), 2 = this week / normal, 3 = some day / nice to have.
- minutes: a realistic effort estimate in minutes.
- due / time: only when the input names a day or a time ("сегодня", "завтра", "в пятницу", "morgen", "um 9"). Take the date from the "Next days" calendar given below (never count weekdays yourself), format "YYYY-MM-DD" and "HH:MM". Hours 1 to 6 without "утра", "ночи" or "morgens" mean the afternoon ("в два часа тридцать" = "14:30"). A period ("на следующей неделе", "до конца месяца", "bis Ende der Woche") means its last day. Otherwise null.
- assignee: only when the input says another named person should do it ("Аня должна…", "für Papa", "пусть Миша…"), as that name in the nominative. Otherwise null.
- why: at most 8 Russian words: why this urgency and effort.
lang: the language of most words of the input ("ru" or "de").

Examples (current date 2026-03-02, Monday):
Input: "Сегодня нужно взять термин на рейфенвексель"
{"intent": "add", "lang": "ru", "tasks": [{"title": "Взять Termin на Reifenwechsel", "urgency": 1, "minutes": 5, "due": "2026-03-02", "time": null, "assignee": null, "why": "срок сегодня, один звонок"}], "done": []}
Input: "купить молоко и Аня должна до пятницы забрать посылку"
{"intent": "add", "lang": "ru", "tasks": [{"title": "Купить молоко", "urgency": 2, "minutes": 15, "due": null, "time": null, "assignee": null, "why": "обычная покупка"}, {"title": "Забрать посылку", "urgency": 2, "minutes": 20, "due": "2026-03-06", "time": null, "assignee": "Аня", "why": "срок пятница, короткий выход"}], "done": []}
Input: "Steuererklärung irgendwann fertig machen"
{"intent": "add", "lang": "de", "tasks": [{"title": "Steuererklärung fertig machen", "urgency": 3, "minutes": 180, "due": null, "time": null, "assignee": null, "why": "без срока, большая работа"}], "done": []}
Input: "что мне сделать сначала?"
{"intent": "next", "lang": "ru", "tasks": [], "done": []}
Input: "что у нас на выходных?" (Weekend: 2026-03-07 to 2026-03-08)
{"intent": "agenda", "lang": "ru", "tasks": [], "done": [], "from": "2026-03-07", "to": "2026-03-08"}
Input (open tasks: 1. Купить молоко 2. Забрать посылку): "молоко купила"
{"intent": "done", "lang": "ru", "tasks": [], "update": [], "done": [1]}
Input (open tasks: 1. Купить молоко 2. Забрать посылку (due 2026-03-06)): "посылку забрать в пятницу в три часа, это срочно"
{"intent": "update", "lang": "ru", "tasks": [], "update": [{"n": 2, "title": null, "due": "2026-03-06", "time": "15:00", "urgency": 1, "assignee": null}], "done": []}
Input: "сколько стоил матрас?"
{"intent": "docs", "lang": "ru", "tasks": [], "done": [], "question": "Сколько стоил матрас?", "queries": ["*matratz*", "*bett* OR lattenrost* OR ikea OR jysk"]}
Input: "когда мы покупали колёса для машины и за сколько?"
{"intent": "docs", "lang": "ru", "tasks": [], "done": [], "question": "Когда мы покупали колёса для машины и сколько они стоили?", "queries": ["*reifen* OR kompletträder OR *felge*", "reifenwechsel OR radwechsel OR reifenhotel"]}
Input: "…и тогда он сказал, что всё будет хорошо"
{"intent": "none", "lang": "ru", "tasks": [], "done": []}"""

WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


def parse_json_reply(raw):
    """JSON object from an LLM reply; repairs the usual small slips (code fences, trailing
    commas, unquoted keys) — same repairs as meetings-server.py."""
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
    s = re.sub(r'([{,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)', r'\1"\2"\3', s)
    try:
        return json.loads(s, strict=False)
    except ValueError:
        raise ValueError("%s — reply: %r" % (first, raw[:200]))


def llm(user, max_tokens=700, system=None):
    messages = [{"role": "system", "content": system or SYSTEM}, {"role": "user", "content": user}]
    for attempt in (1, 2):
        body = {"model": AI_MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": 0.2,
                "response_format": {"type": "json_object"}}
        req = Request(AI_URL, data=json.dumps(body).encode("utf-8"),
                      headers={"Content-Type": "application/json", "Authorization": "Bearer sk-local"})
        try:
            with urlopen(req, timeout=120) as r:
                d = json.loads(r.read().decode("utf-8", "replace"))
        except HTTPError as e:
            msg = e.read()[:300].decode("utf-8", "replace")
            if e.code >= 500 or e.code == 429:
                raise Transient("LLM HTTP %s %s" % (e.code, msg))
            raise RuntimeError("LLM HTTP %s: %s" % (e.code, msg))
        except (URLError, socket.timeout, ConnectionError) as e:
            raise Transient("LLM not reachable (%s)" % getattr(e, "reason", e))
        raw = (((d.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        try:
            return parse_json_reply(raw)
        except ValueError as e:
            if attempt == 2:
                raise
            log("LLM: %s — retrying once" % e)
            messages = messages + [{"role": "assistant", "content": raw},
                                   {"role": "user", "content": "That was not valid JSON. Answer again with the JSON object only."}]


def now_line():
    """Today plus a ready-made calendar of the next two weeks — the model miscounts
    weekdays otherwise ("до пятницы" on a Wednesday came out as Saturday)."""
    n = datetime.datetime.now()
    days = ["%s %s" % (WEEKDAYS[d.weekday()][:3], d.strftime("%Y-%m-%d"))
            for d in (n.date() + datetime.timedelta(days=i) for i in range(1, 15))]
    today = n.date()
    sat = today + datetime.timedelta(days=(5 - today.weekday()) % 7)
    if today.weekday() == 6:
        sat = today - datetime.timedelta(days=1)
    mon = today + datetime.timedelta(days=7 - today.weekday())
    return ("Current date: %s (%s), time %s.\nNext days: %s.\nLast day of this month: %s.\n"
            "Weekend: %s to %s. This week: %s to %s. Next week: %s to %s."
            % (n.strftime("%Y-%m-%d"), WEEKDAYS[n.weekday()], n.strftime("%H:%M"), ", ".join(days),
               ((n.replace(day=28) + datetime.timedelta(days=4)).replace(day=1) - datetime.timedelta(days=1)).strftime("%Y-%m-%d"),
               max(sat, today), sat + datetime.timedelta(days=1), today, mon - datetime.timedelta(days=1),
               mon, mon + datetime.timedelta(days=6)))


def ask(text, items, mode):
    """mode 'command' (anything spoken) | 'add' (caller says: this is a task) |
    'assess' (an entry typed or dictated straight into Reminders)."""
    lines = [now_line(), "", "Open tasks:"]
    lines += ["%d. %s%s" % (i + 1, base_title(it["title"]), due_hint(it)) for i, it in enumerate(items)] or ["(none)"]
    if mode == "assess":
        lines += ["", "This text was typed or dictated straight into the list: intent is add, exactly one task, "
                      "keep its meaning (only clean up wording and spelling)."]
    elif mode == "add":
        lines += ["", "The caller already knows this is something to put on the list: intent is add."]
    lines += ["", "Input: " + text.strip()]
    r = llm("\n".join(lines))
    if not isinstance(r, dict):
        raise ValueError("LLM reply is not an object")
    r["tasks"] = [norm_task(t) for t in (r.get("tasks") or []) if isinstance(t, dict) and (t.get("title") or "").strip()]
    r["update"] = [u for u in (r.get("update") or []) if isinstance(u, dict)]
    if mode in ("assess", "add"):
        r["intent"] = "add"
    if r.get("lang") not in ("ru", "de"):
        r["lang"] = "ru"
    return r


def due_hint(it):
    d = it.get("due") or {}
    if not d.get("date"):
        return ""
    return " (due %s%s)" % (d["date"], " " + d["time"] if d.get("time") else "")


def norm_task(t):
    def as_int(v, lo, hi, dflt):
        try:
            return max(lo, min(hi, int(round(float(v)))))
        except (TypeError, ValueError):
            return dflt
    due = t.get("due") if isinstance(t.get("due"), str) and re.match(r"^\d{4}-\d{2}-\d{2}$", t.get("due") or "") else None
    tm = t.get("time") if isinstance(t.get("time"), str) and re.match(r"^\d{1,2}:\d{2}$", t.get("time") or "") else None
    who = (t.get("assignee") or "").strip() if isinstance(t.get("assignee"), str) else ""
    return {"title": (t.get("title") or "").strip().rstrip("."),
            "urgency": as_int(t.get("urgency"), 1, 3, 2),
            "minutes": as_int(t.get("minutes"), 1, 6000, 30),
            "due": due, "time": tm if due else None,
            "assignee": who or None,
            "why": (t.get("why") or "").strip() if isinstance(t.get("why"), str) else ""}


# --- list entries ----------------------------------------------------------------------

def base_title(title):
    """Title without the service's own marks: '07 ', '⚡ ' and ' → Name'."""
    t = re.sub(r"^\s*\d{2}\s+(?=\S)", "", title or "")
    t = re.sub(r"^\s*⚡\s*", "", t)
    t = re.sub(r"\s+→\s+[^→]+$", "", t)
    return t.strip()


def make_title(task):
    t = task["title"]
    if task["minutes"] <= QUICK_MIN:
        t = "⚡ " + t
    if ASSIGNEE_TAG and task.get("assignee"):
        t += " → " + task["assignee"]
    return t


def make_notes(task, old_notes="", original=None):
    line = "Срочность: %s · ~%s" % (NOTE_URG[task["urgency"]], fmt_minutes_short(task["minutes"]))
    if task["why"]:
        line += " · " + task["why"]
    keep = [l for l in (old_notes or "").splitlines() if l.strip() and not NOTE_RE.match(l.strip())]
    out = [line]
    if original:
        out.append("Исходно: " + original)
    return "\n".join(out + keep)


def fmt_minutes_short(m):
    if m < 60:
        return "%d мин" % m
    h = m / 60.0
    return ("%d ч" % round(h)) if h >= 3 else ("%.1f ч" % h).replace(".0 ", " ").replace(".", ",")


def due_obj(task):
    if not task["due"]:
        return None
    o = {"date": task["due"]}
    if task["time"]:
        h, m = task["time"].split(":")
        o["time"] = "%02d:%02d" % (int(h), int(m))
    return o


def rewritten(orig, new):
    """True when the title changed beyond spelling — then the original goes into the notes."""
    a, b = orig.lower().split(), new.lower().split()
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() < 0.5


def sort_key(it):
    p = it.get("priority") or 0
    rank = {1: 0, 5: 1, 9: 2}.get(p, 1 if 2 <= p <= 8 else 3)
    quick = 0 if "⚡" in (it.get("title") or "") else 1
    due = (it.get("due") or {}).get("date") or "9999-99-99"
    return (rank, due, quick, it.get("created") or "")


def sorted_items(items):
    return sorted(items, key=sort_key)


def renumber():
    """Optional strict order (VOICETODO_NUMBERING=1): 'NN ' in front of every open title."""
    if not NUMBERING:
        return
    for i, it in enumerate(sorted_items(open_items())):
        want = "%02d %s" % (i + 1, re.sub(r"^\s*\d{2}\s+(?=\S)", "", it["title"]))
        if want != it["title"]:
            bridge("/reminders/update", {"id": it["id"], "title": want})


# --- actions ---------------------------------------------------------------------------

def add_tasks(tasks, source):
    created = []
    for task in tasks:
        body = {"list": LIST, "title": make_title(task), "notes": make_notes(task),
                "priority": PRIO[task["urgency"]]}
        d = due_obj(task)
        if d:
            body["due"] = d
        with LOCK:
            it = bridge("/reminders/create", body)
            mark_processed(it["id"], it["title"], "added via " + source)
            STATE["recent"].append({"id": it["id"], "ts": int(time.time()), "title": task["title"]})
            STATE["recent"] = STATE["recent"][-20:]
            save_state()
        created.append(task)
        log("added (%s): %s [urgency %d, %d min%s]" % (source, it["title"], task["urgency"], task["minutes"],
                                                       ", due " + task["due"] if task["due"] else ""))
    renumber()
    return created


def assess_entry(it):
    """Post-processing of an entry made straight in Reminders (Siri, typing, family)."""
    orig = base_title(it["title"])
    r = ask(orig, [], "assess")
    if not r["tasks"]:
        raise ValueError("no task in the LLM reply")
    task = r["tasks"][0]
    upd = {"id": it["id"], "title": make_title(task),
           "notes": make_notes(task, it.get("notes"), orig if rewritten(orig, task["title"]) else None)}
    if (it.get("priority") or 0) == 0:
        upd["priority"] = PRIO[task["urgency"]]
    if not it.get("due") and due_obj(task):
        upd["due"] = due_obj(task)
    with LOCK:
        bridge("/reminders/update", upd)
        mark_processed(it["id"], upd["title"], "assessed")
        save_state()
    log("assessed: %r -> %r [urgency %d, %d min]" % (it["title"], upd["title"], task["urgency"], task["minutes"]))


def scan():
    items = open_items()
    todo = []
    with LOCK:
        for it in items:
            if it["id"] not in STATE["processed"] and (it.get("title") or "").strip():
                todo.append(it)
    changed = False
    for it in todo:
        with LOCK:
            if it["id"] in STATE["processed"]:
                continue
        try:
            assess_entry(it)
            changed = True
        except Transient:
            raise
        except Exception as e:
            log("could not assess %r: %s — leaving it as it is" % (it.get("title"), e))
            with LOCK:
                mark_processed(it["id"], it.get("title") or "", "failed: %s" % str(e)[:120])
                save_state()
    # forget entries that are gone (done/deleted) for a month
    with LOCK:
        ids = {it["id"] for it in items}
        cutoff = time.time() - 30 * 86400
        before = len(STATE["processed"])
        STATE["processed"] = {k: v for k, v in STATE["processed"].items() if k in ids or v.get("ts", 0) > cutoff}
        if len(STATE["processed"]) != before:
            save_state()
    if changed:
        renumber()


def scanner():
    last_seq, last_full, last_msg = None, 0.0, ""

    def once(msg):   # the same problem is logged once, not every 30 s
        nonlocal last_msg
        if msg != last_msg:
            log(msg)
            last_msg = msg

    while True:
        try:
            h = bridge("/health", timeout=10)
            if h.get("access") != "granted":
                once("waiting for the Reminders permission (%s) — click Allow on the Mac screen" % h.get("access"))
                time.sleep(10)
                continue
            seq = h.get("seq")
            if seq != last_seq or time.time() - last_full >= SCAN_SEC:
                last_seq, last_full = seq, time.time()
                scan()
                last_msg = ""
        except Transient as e:
            once("scan postponed: %s" % e)
            time.sleep(20)
        except RuntimeError as e:   # e.g. the list does not exist (yet)
            once("scan error: %s" % e)
            time.sleep(30)
        except Exception as e:
            log("scan error: %s" % e)
            traceback.print_exc()
            time.sleep(30)
        time.sleep(3)


# --- spoken answers ---------------------------------------------------------------------

def ru_plural(n, one, few, many):
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


# Spoken answers use whole words only: `say` reads digits, symbols and abbreviations badly.
RU_ONES = ["ноль", "один", "два", "три", "четыре", "пять", "шесть", "семь", "восемь", "девять", "десять",
           "одиннадцать", "двенадцать", "тринадцать", "четырнадцать", "пятнадцать", "шестнадцать",
           "семнадцать", "восемнадцать", "девятнадцать"]
RU_TENS = ["", "", "двадцать", "тридцать", "сорок", "пятьдесят", "шестьдесят", "семьдесят", "восемьдесят", "девяносто"]
RU_HUNDREDS = ["", "сто", "двести", "триста", "четыреста", "пятьсот", "шестьсот", "семьсот", "восемьсот", "девятьсот"]
DE_ONES = ["null", "eins", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht", "neun", "zehn", "elf", "zwölf",
           "dreizehn", "vierzehn", "fünfzehn", "sechzehn", "siebzehn", "achtzehn", "neunzehn"]
DE_TENS = ["", "", "zwanzig", "dreißig", "vierzig", "fünfzig", "sechzig", "siebzig", "achtzig", "neunzig"]


def ru_num(n, gender="m", acc=False):
    """0…9999 in words, nominative (acc=True: accusative — 'одну' for feminine)."""
    if n >= 10000 or n < 0:
        return str(n)
    words = []
    if n >= 1000:
        t = n // 1000
        words.append(ru_num(t, "f") + " " + ru_plural(t, "тысяча", "тысячи", "тысяч"))
        n %= 1000
        if not n:
            return " ".join(words)
    if n >= 100:
        words.append(RU_HUNDREDS[n // 100])
        n %= 100
        if not n:
            return " ".join(words)
    if n >= 20:
        words.append(RU_TENS[n // 10])
        n %= 10
        if not n:
            return " ".join(words)
    w = RU_ONES[n]
    if gender == "f" and n in (1, 2):
        w = ("одну" if acc else "одна") if n == 1 else "две"
    elif gender == "n" and n == 1:
        w = "одно"
    words.append(w)
    return " ".join(words) if words != ["ноль"] or not words else "ноль"


def de_num(n, before_noun=False):
    """0…9999 in words; before_noun: 'eine' instead of 'eins'."""
    if n >= 10000 or n < 0:
        return str(n)
    if n == 1:
        return "eine" if before_noun else "eins"
    out = ""
    if n >= 1000:
        out += ("ein" if n // 1000 == 1 else de_num(n // 1000)) + "tausend"
        n %= 1000
        if not n:
            return out
    if n >= 100:
        out += ("ein" if n // 100 == 1 else de_num(n // 100)) + "hundert"
        n %= 100
        if not n:
            return out
    if n < 20:
        return out + ("eins" if n == 1 else DE_ONES[n])
    o, t = n % 10, n // 10
    return out + (("ein" if o == 1 else DE_ONES[o]) + "und" if o else "") + DE_TENS[t]


def count_words(n, lang, ru_forms, de_forms, acc=False):
    """'две задачи' / 'zwei Aufgaben' (ru_forms one/few/many, feminine noun; de_forms singular/plural)."""
    if lang == "de":
        return "%s %s" % (de_num(n, True), de_forms[0] if n == 1 else de_forms[1])
    return "%s %s" % (ru_num(n, "f", acc), ru_plural(n, *ru_forms))


def about_minutes(m, lang):
    if lang == "de":
        if m < 60:
            return "etwa " + count_words(m, "de", None, ("Minute", "Minuten"))
        if 75 <= m < 105:
            return "etwa anderthalb Stunden"
        h = int(m / 60.0 + 0.5)
        return "etwa " + count_words(h, "de", None, ("Stunde", "Stunden"))
    if m < 60:
        return "примерно " + count_words(m, "ru", ("минуту", "минуты", "минут"), None, acc=True)
    if 75 <= m < 105:
        return "примерно полтора часа"
    h = int(m / 60.0 + 0.5)
    if h == 1:
        return "примерно час"
    return "примерно %s %s" % (ru_num(h), ru_plural(h, "час", "часа", "часов"))


RU_WEEKDAY_ACC = ["в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу", "в воскресенье"]
DE_WEEKDAY = ["am Montag", "am Dienstag", "am Mittwoch", "am Donnerstag", "am Freitag", "am Samstag", "am Sonntag"]
RU_MONTH_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
                "ноября", "декабря"]
DE_MONTH = ["Januar", "Februar", "März", "April", "Mai", "Juni", "Juli", "August", "September", "Oktober",
            "November", "Dezember"]
RU_ORD_GEN = ["", "первого", "второго", "третьего", "четвёртого", "пятого", "шестого", "седьмого", "восьмого",
              "девятого", "десятого", "одиннадцатого", "двенадцатого", "тринадцатого", "четырнадцатого",
              "пятнадцатого", "шестнадцатого", "семнадцатого", "восемнадцатого", "девятнадцатого", "двадцатого",
              "двадцать первого", "двадцать второго", "двадцать третьего", "двадцать четвёртого",
              "двадцать пятого", "двадцать шестого", "двадцать седьмого", "двадцать восьмого",
              "двадцать девятого", "тридцатого", "тридцать первого"]


def cap1(t):
    return t[:1].upper() + t[1:]


def de_ordinal_dat(n):
    w = {1: "ersten", 3: "dritten", 7: "siebten", 8: "achten"}.get(n)
    if w:
        return w
    return de_num(n) + ("sten" if n >= 20 else "ten")


def when_words(date, tm, lang, weekday_days=7):
    """'сегодня в четырнадцать тридцать' / 'morgen um neun Uhr' — whole words for say."""
    try:
        d = datetime.date(*[int(x) for x in date.split("-")])
    except (ValueError, TypeError, AttributeError):
        return ""
    delta = (d - datetime.date.today()).days
    if lang == "de":
        day = {0: "heute", 1: "morgen", 2: "übermorgen"}.get(delta) or (
            DE_WEEKDAY[d.weekday()] if 0 < delta < weekday_days else "am %s %s" % (de_ordinal_dat(d.day), DE_MONTH[d.month - 1]))
    else:
        day = {0: "сегодня", 1: "завтра", 2: "послезавтра"}.get(delta) or (
            RU_WEEKDAY_ACC[d.weekday()] if 0 < delta < weekday_days else "%s %s" % (RU_ORD_GEN[d.day], RU_MONTH_GEN[d.month - 1]))
    return day if not tm else "%s %s" % (day, time_words(tm, lang))


def time_words(tm, lang):
    h, mi = [int(x) for x in tm.split(":")]
    if lang == "de":
        return "um %s Uhr%s" % (de_num(h), " " + de_num(mi) if mi else "")
    if mi:
        return "в %s %s" % (ru_num(h), ("ноль " + ru_num(mi, "f")) if mi < 10 else ru_num(mi, "f"))
    return "в %s %s" % (ru_num(h), ru_plural(h, "час", "часа", "часов"))


def event_words(e, lang):
    title = (e.get("title") or "").strip() or ("Termin" if lang == "de" else "событие")
    if e.get("all_day"):
        return title
    return "%s %s" % (time_words(e["start"][11:16], lang), title)


MAX_SPOKEN = 8   # items read out per answer; the rest is only counted


def say_events_today(evs, lang):
    if not evs:
        return ""
    words = [event_words(e, lang) for e in evs[:4]]
    more = len(evs) - len(words)
    if lang == "de":
        return "Heute im Kalender: %s.%s" % ("; ".join(words), " Und %s weitere." % de_num(more) if more else "")
    return "Сегодня в календаре: %s.%s" % ("; ".join(words), " И ещё %s." % ru_num(more) if more else "")


def say_agenda(day_from, day_to, items, lang):
    """Calendar events plus tasks due in the period, day by day."""
    try:
        d0 = datetime.date.fromisoformat(day_from)
        d1 = datetime.date.fromisoformat(day_to or day_from)
    except (TypeError, ValueError):
        d0 = d1 = datetime.date.today()
    if d1 < d0:
        d0, d1 = d1, d0
    d1 = min(d1, d0 + datetime.timedelta(days=31))
    evs = events(d0.isoformat(), d1.isoformat())
    due = [it for it in items if d0.isoformat() <= ((it.get("due") or {}).get("date") or "") <= d1.isoformat()]
    by_day = {}
    for e in evs or []:
        # multi-day events count on every day of the period they touch; only the first is read
        key = "00:00" if e.get("all_day") else e["start"][11:16]
        by_day.setdefault(max(e["start"][:10], d0.isoformat()), []).append((key, event_words(e, lang)))
    for it in due:
        d = it["due"]
        t = base_title(it["title"])
        by_day.setdefault(d["date"], []).append(
            (d.get("time") or "99:99", ("%s %s" % (time_words(d["time"], lang), t)) if d.get("time") else t))
    parts, told = [], 0
    for day in sorted(by_day):
        if told >= MAX_SPOKEN:
            break
        things = [w for _k, w in sorted(by_day[day], key=lambda x: x[0])][:MAX_SPOKEN - told]
        told += len(things)
        parts.append("%s: %s." % (cap1(when_words(day, None, lang, 14)), "; ".join(things)))
    total = sum(len(v) for v in by_day.values())
    if not parts:
        if evs is None:
            out = ("Zu dieser Zeit habe ich keine Aufgaben mit Termin, und den Kalender darf ich noch nicht lesen."
                   if lang == "de" else "На это время задач со сроком нет, а календарь мне пока не доступен.")
        else:
            out = ("Für diese Zeit ist nichts geplant." if lang == "de" else "На это время ничего не запланировано.")
        return {"intent": "agenda", "lang": lang, "speech": out, "events": evs or [], "items": public(due)}
    out = " ".join(parts)
    if total > told:
        out += (" Und %s weitere." % de_num(total - told)) if lang == "de" else (" И ещё %s." % ru_num(total - told))
    if evs is None:
        out += (" Den Kalender darf ich noch nicht lesen." if lang == "de" else " Календарь мне пока не доступен.")
    return {"intent": "agenda", "lang": lang, "speech": out, "events": evs or [], "items": public(due)}


def spoken(text, lang):
    """Last pass before `say`: no marks, no digits, no ~ or → — whole words only."""
    if not text:
        return text
    t = text.replace("⚡", " ")
    t = re.sub(r"\s*→\s*", ", ", t)        # the name stays in its own form — no case ending to guess
    t = t.replace("~", "примерно " if lang != "de" else "etwa ")

    def clock(m):
        h, mi = int(m.group(1)), int(m.group(2))
        if lang == "de":
            return "%s Uhr%s" % (de_num(h), "" if mi == 0 else " " + de_num(mi))
        return "%s %s" % (ru_num(h), "ноль-ноль" if mi == 0 else ru_num(mi, "f"))

    t = re.sub(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", clock, t)

    def money(m):
        euros = int(m.group(1).replace(".", "").replace(" ", ""))
        cents = int(m.group(2) or 0)
        if lang == "de":
            out = "%s Euro" % de_num(euros)
            return out + (" %s Cent" % de_num(cents) if cents else "")
        out = "%s %s" % (ru_num(euros), ru_plural(euros, "евро", "евро", "евро"))
        return out + (" %s %s" % (ru_num(cents), ru_plural(cents, "цент", "цента", "центов")) if cents else "")

    t = re.sub(r"(\d{1,3}(?:[. ]\d{3})*|\d+)(?:,(\d{2}))?\s*(?:€|EUR\b|евро\b|Euro\b)", money, t)
    t = re.sub(r"\b\d{1,4}\b", lambda m: de_num(int(m.group(0))) if lang == "de" else ru_num(int(m.group(0))), t)
    return re.sub(r"\s{2,}", " ", t).strip()


def say_added(tasks, lang):
    if not tasks:
        return "Не поняла, что записать." if lang == "ru" else "Ich habe keine Aufgabe verstanden."
    if len(tasks) == 1:
        # Urgency is only spoken when it is high; the person gets its own sentence, so the
        # name stays in the nominative (no case ending to guess).
        t = tasks[0]
        if lang == "de":
            out = ("Dringende Aufgabe notiert: %s." if t["urgency"] == 1 else "Notiert: %s.") % t["title"]
            if t.get("due"):
                out += " %s." % cap1(when_words(t["due"], t.get("time"), "de"))
            out += " Das dauert %s." % about_minutes(t["minutes"], "de")
            if ASSIGNEE_TAG and t.get("assignee"):
                out += " Zuständig: %s." % t["assignee"]
            return out
        out = ("Записала срочную задачу: %s." if t["urgency"] == 1 else "Записала: %s.") % t["title"]
        if t.get("due"):
            out += " %s." % cap1(when_words(t["due"], t.get("time"), "ru"))
        out += " Это %s." % about_minutes(t["minutes"], "ru")
        if ASSIGNEE_TAG and t.get("assignee"):
            out += " Сделает %s." % t["assignee"]
        return out
    names = "; ".join(t["title"] for t in tasks)
    if lang == "de":
        return "%s notiert: %s." % (count_words(len(tasks), "de", None, ("Aufgabe", "Aufgaben")), names)
    return "Записала %s: %s." % (count_words(len(tasks), "ru", ("задачу", "задачи", "задач"), None, acc=True), names)


def say_next(items, lang, n=3):
    items = sorted_items(items)[:n]
    if not items:
        return "Список пуст." if lang == "ru" else "Die Liste ist leer."
    names = [base_title(it["title"]) for it in items]
    if lang == "de":
        return "Zuerst: " + names[0] + "." + ("" if len(names) < 2 else " Danach: " + ", dann ".join(names[1:]) + ".")
    return "Сначала: " + names[0] + "." + ("" if len(names) < 2 else " Потом: " + ", затем ".join(names[1:]) + ".")


def say_list(items, lang):
    n = len(items)
    if not n:
        return say_next(items, lang)
    if lang == "de":
        head = "Auf der Liste %s %s." % ("steht" if n == 1 else "stehen", count_words(n, "de", None, ("Aufgabe", "Aufgaben")))
    else:
        head = "В списке %s." % count_words(n, "ru", ("задача", "задачи", "задач"), None)
    return head + " " + say_next(items, lang, 5)


def do_command(text, source, mode="command"):
    r = _do_command(text, source, mode)
    r.setdefault("lang", LAST_LANG[0])
    return r


LAST_LANG = ["ru"]


def _do_command(text, source, mode):
    items = sorted_items(open_items())
    r = ask(text, items, mode)
    intent, lang = r.get("intent"), r["lang"]
    LAST_LANG[0] = lang
    if intent == "add":
        tasks = add_tasks(r["tasks"], source)
        return {"intent": "add", "speech": say_added(tasks, lang), "tasks": tasks}
    if intent == "update":
        return update_tasks(r["update"], items, lang, source)
    if intent == "next":
        today = datetime.date.today().isoformat()
        evs = [e for e in (events(today, today) or [])
               if e["all_day"] or e["end"] > datetime.datetime.now().strftime("%Y-%m-%d %H:%M")]
        head = say_events_today(evs, lang)
        return {"intent": "next", "speech": (head + " " if head else "") + say_next(items, lang),
                "items": public(items[:3]), "events": evs}
    if intent == "agenda":
        return say_agenda(r.get("from"), r.get("to"), items, lang)
    if intent == "docs":
        return answer_from_documents(r.get("question") or text, r.get("queries") or [], lang)
    if intent == "list":
        return {"intent": "list", "speech": say_list(items, lang), "items": public(items)}
    if intent == "done":
        hit = []
        for n in r.get("done") or []:
            try:
                it = items[int(n) - 1]
            except (ValueError, TypeError, IndexError):
                continue
            bridge("/reminders/update", {"id": it["id"], "completed": True})
            hit.append(base_title(it["title"]))
            log("done (%s): %s" % (source, it["title"]))
        if not hit:
            return {"intent": "done", "speech": "Не нашла такую задачу." if lang == "ru" else "Diese Aufgabe habe ich nicht gefunden."}
        renumber()
        return {"intent": "done", "speech": ("Отметила как сделано: " if lang == "ru" else "Erledigt: ") + ", ".join(hit) + "."}
    if intent == "undo":
        return do_undo(lang)
    return {"intent": "none", "speech": ""}


def update_tasks(updates, items, lang, source):
    """Change existing entries: day/time (moves the alert), urgency, wording, assignee."""
    said = []
    for u in updates:
        try:
            it = items[int(u.get("n")) - 1]
        except (ValueError, TypeError, IndexError):
            continue
        old = it.get("title") or ""
        m = re.search(r"\s+→\s+([^→]+)$", old)
        who = (u.get("assignee") or "").strip() if isinstance(u.get("assignee"), str) else ""
        who = who or (m.group(1).strip() if m else "")
        title = (u.get("title") or "").strip().rstrip(".") if isinstance(u.get("title"), str) else ""
        title = title or base_title(old)
        new_title = ("⚡ " if "⚡" in old else "") + title + (" → " + who if ASSIGNEE_TAG and who else "")
        body = {"id": it["id"]}
        if new_title != old:
            body["title"] = new_title
        due = u.get("due") if isinstance(u.get("due"), str) and re.match(r"^\d{4}-\d{2}-\d{2}$", u.get("due") or "") else None
        tm = u.get("time") if isinstance(u.get("time"), str) and re.match(r"^\d{1,2}:\d{2}$", u.get("time") or "") else None
        old_due = it.get("due") or {}
        if due or tm:
            date = due or old_due.get("date") or datetime.date.today().isoformat()
            if tm:
                h, mi = tm.split(":")
                tm = "%02d:%02d" % (int(h), int(mi))
            else:
                tm = old_due.get("time") if not due or due == old_due.get("date") else None
            body["due"] = {"date": date}
            if tm:
                body["due"]["time"] = tm
        urg = u.get("urgency")
        if urg in (1, 2, 3) and PRIO[urg] == it.get("priority"):
            urg = None                      # the model repeated the current urgency — nothing to say
        if urg in (1, 2, 3):
            body["priority"] = PRIO[urg]
            notes = it.get("notes") or ""
            if NOTE_RE.match(notes.strip()):
                body["notes"] = re.sub(r"^Срочность: [^·\n]*", "Срочность: %s " % NOTE_URG[urg], notes.strip(), count=1)
        if len(body) == 1:
            continue
        with LOCK:
            bridge("/reminders/update", body)
            mark_processed(it["id"], body.get("title", old), "updated via " + source)
        log("updated (%s): %s %s" % (source, old, {k: v for k, v in body.items() if k != "id"}))
        parts = [title + "."]
        if "due" in body:
            parts.append(cap1(when_words(body["due"]["date"], body["due"].get("time"), lang)) + ".")
        if urg in (1, 2, 3):
            parts.append({"ru": {1: "Теперь это срочно.", 2: "Теперь это обычная задача.", 3: "Теперь это не срочно."},
                          "de": {1: "Jetzt dringend.", 2: "Jetzt normal.", 3: "Jetzt nicht dringend."}}[lang][urg])
        if who and u.get("assignee"):
            parts.append(("Сделает %s." if lang == "ru" else "Zuständig: %s.") % who)
        said.append(" ".join(parts))
    if not said:
        return {"intent": "update", "lang": lang,
                "speech": "Не нашла такую задачу." if lang == "ru" else "Diese Aufgabe habe ich nicht gefunden."}
    renumber()
    return {"intent": "update", "lang": lang, "speech": ("Изменила: " if lang == "ru" else "Geändert: ") + " ".join(said)}


# --- documents (paperless-ngx) -----------------------------------------------------------

DOCS_SYSTEM = """You answer a family member's spoken question from the family's own scanned documents (paperless-ngx archive). Use ONLY the document excerpts given. Never guess and never use outside knowledge for facts.

Reply with ONE JSON object: {"answer": "...", "found": true, "docs": [ids of the documents you used]}

answer: in the language given (ru or de), one to three short sentences, at most about 40 words, that a speech synthesizer reads aloud.
Several prices or items: give the range or the total, not each one ("от ста двадцати двух до ста тридцати шести евро за штуку").
Write EVERY number, amount, date, unit and abbreviation out in full words with correct grammar (Russian: "шестьсот сорок девять евро девяносто центов", "в марте две тысячи двадцать пятого года"; German: "sechshundertneunundvierzig Euro", "im März zweitausendfünfundzwanzig").
No digits, no symbols, no lists.
Name the shop or sender and the date when it helps. If several documents fit, answer from the most likely one and say briefly that there are more. If the documents answer only part of it (an offer or a credit note instead of an invoice, a price without a date), still give what they say and name the kind of document ("по предложению автосервиса … стоили бы …"). Ignore documents that only match a word by accident (general terms and conditions, manuals) unless they are the answer. If nothing answers the question: found false and say in one sentence that you did not find it in the documents."""

_names = {"ts": 0.0, "correspondents": {}, "document_types": {}}


def paperless(path, timeout=30):
    req = Request(PAPERLESS_URL + path, headers={"Authorization": "Token " + PAPERLESS_TOKEN,
                                                 "Accept": "application/json; version=9"})
    try:
        with urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except HTTPError as e:
        raise RuntimeError("paperless %s: HTTP %s" % (path.split("?")[0], e.code))
    except (URLError, socket.timeout, ConnectionError) as e:
        raise Transient("paperless not reachable (%s)" % getattr(e, "reason", e))


def paperless_names():
    """id → name of correspondents and document types, cached for an hour."""
    if time.time() - _names["ts"] > 3600:
        for kind in ("correspondents", "document_types"):
            d = paperless("/api/%s/?page_size=100000&fields=id,name" % kind)
            _names[kind] = {x["id"]: x["name"] for x in d.get("results") or []}
        _names["ts"] = time.time()
    return _names


def query_terms(queries):
    """Plain search words (lower case, without operators; a trailing * = prefix)."""
    out = []
    for q in queries:
        for w in re.findall(r"[\w*]+", q.lower()):
            if w in ("or", "and", "not") or len(w.strip("*")) < 3:
                continue
            out.append(w)
    return out


def excerpt(content, terms, limit=DOC_CHARS):
    """The document's head plus windows around the search hits — whole when short."""
    content = re.sub(r"[ \t]+", " ", content or "")
    if len(content) <= limit:
        return content
    low = content.lower()
    spans = [(0, 600)]
    for w in terms:
        pat = re.escape(w.rstrip("*")) + (r"\w*" if w.endswith("*") else r"\b")
        for m in list(re.finditer(r"\b" + pat, low))[:6]:
            spans.append((max(0, m.start() - 450), m.end() + 450))
    spans.sort()
    merged = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    out, used = [], 0
    for a, b in merged:
        piece = content[a:b]
        if used + len(piece) > limit:
            piece = piece[:max(0, limit - used)]
        if piece:
            out.append(piece)
            used += len(piece)
        if used >= limit:
            break
    return " … ".join(out)


def search_documents(queries):
    found = {}
    for q in queries[:3]:
        q = (q or "").strip()
        if not q:
            continue
        d = paperless("/api/documents/?" + urlencode({"query": q, "page_size": DOC_MAX,
                                                       "fields": "id,title,created,correspondent,document_type,content"}))
        for x in d.get("results") or []:
            score = (x.get("__search_hit__") or {}).get("score") or 0
            if x["id"] not in found or score > found[x["id"]][0]:
                found[x["id"]] = (score, x)
    return [x for _s, x in sorted(found.values(), key=lambda v: -v[0])][:DOC_MAX]


def index_documents(question, queries):
    """The own document index (docsearch: meaning + keywords, reranked). Returns
    [{id, title, url, block}], or None when the index is not reachable."""
    kws = []
    for w in query_terms(queries):
        w = w.strip("*")
        if len(w) >= 3 and w not in kws:
            kws.append(w)
    body = json.dumps({"query": question, "keywords": kws[:12], "limit": DOC_MAX}).encode("utf-8")
    req = Request(DOCSEARCH_URL + "/api/search", data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + DOCSEARCH_TOKEN})
    try:
        with urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8"))
    except (URLError, socket.timeout, ConnectionError, ValueError) as e:
        log("docs: own index unavailable (%s), using the paperless full-text search" % getattr(e, "reason", e))
        return None
    out = []
    for h in d.get("hits") or []:
        head = "Date: %s | From: %s | Type: %s" % ((h.get("date") or "")[:10], h.get("correspondent") or "-",
                                                   h.get("type") or "-")
        if h.get("amount"):
            head += " | Amount: %s" % h["amount"]
        text = "\n...\n".join((p.get("text") or "") for p in h.get("passages") or [])
        out.append({"id": h["doc_id"], "title": h.get("title") or "", "url": h.get("url"),
                    "block": "[Document %d] %s\n%s\n%s" % (h["doc_id"], h.get("title") or "", head, text)})
    log("docs: index %r -> %s (low confidence: %s, %s ms)" % (kws, [x["id"] for x in out],
                                                              d.get("low_confidence"), d.get("took_ms")))
    return out


def fulltext_documents(queries):
    """paperless' own full-text search (the fallback): [{id, title, url, block}]."""
    found = search_documents(queries)
    log("docs: full text %r -> %s" % (queries, [d["id"] for d in found]))
    if not found:
        return []
    names, terms = paperless_names(), query_terms(queries)
    return [{"id": d["id"], "title": d.get("title") or "", "url": "%s/documents/%d/details" % (PAPERLESS_URL, d["id"]),
             "block": "[Document %d] %s\nDate: %s | From: %s | Type: %s\n%s" % (
                 d["id"], d.get("title") or "", (d.get("created") or "")[:10],
                 names["correspondents"].get(d.get("correspondent"), "-"),
                 names["document_types"].get(d.get("document_type"), "-"),
                 excerpt(d.get("content"), terms))}
            for d in found]


def answer_from_documents(question, queries, lang):
    if not (PAPERLESS_URL and PAPERLESS_TOKEN):
        return {"intent": "docs", "lang": lang, "speech": "Документы мне не доступны." if lang == "ru"
                else "Auf die Dokumente habe ich keinen Zugriff."}
    queries = [q for q in queries if isinstance(q, str) and q.strip()] or [question]
    docs = index_documents(question, queries) if (DOCSEARCH and DOCSEARCH_TOKEN) else None
    if not docs:   # index off, unreachable or without a hit
        docs = fulltext_documents(queries)
    if not docs:
        return {"intent": "docs", "lang": lang, "docs": [],
                "speech": "В документах ничего не нашла." if lang == "ru" else "In den Dokumenten habe ich nichts gefunden."}
    user = "%s\nLanguage: %s\nQuestion: %s\n\n%s" % (now_line().split("\n")[0], lang, question,
                                                    "\n\n".join(d["block"] for d in docs))
    r = llm(user, max_tokens=400, system=DOCS_SYSTEM)
    answer = (r.get("answer") or "").strip() if isinstance(r, dict) else ""
    if not answer:
        answer = "В документах ничего не нашла." if lang == "ru" else "In den Dokumenten habe ich nichts gefunden."
    used = [i for i in (r.get("docs") or []) if isinstance(i, int)] if isinstance(r, dict) else []
    log("docs answer (%s): %s" % (used, answer[:200]))
    return {"intent": "docs", "lang": lang, "speech": answer,
            "docs": [{"id": d["id"], "title": d["title"], "url": d["url"]} for d in docs if not used or d["id"] in used]}


def do_undo(lang="ru"):
    with LOCK:
        recent = [r for r in STATE["recent"] if time.time() - r["ts"] < UNDO_MIN * 60]
        last = recent[-1] if recent else None
        if last:
            STATE["recent"].remove(last)
            save_state()
    if not last:
        return {"intent": "undo", "lang": lang, "speech": "Нечего отменять." if lang == "ru" else "Es gibt nichts rückgängig zu machen."}
    try:
        bridge("/reminders/delete", {"id": last["id"]})
    except RuntimeError as e:
        log("undo: %s" % e)
    log("undo: removed %r" % last["title"])
    renumber()
    return {"intent": "undo", "lang": lang, "speech": ("Удалила: " if lang == "ru" else "Gelöscht: ") + base_title(last["title"]) + "."}


def public(items):
    return [{"title": it["title"], "priority": it.get("priority"), "due": it.get("due"),
             "notes": it.get("notes")} for it in items]


# --- HTTP API --------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "voicetodo/1"

    def log_message(self, fmt, *args):
        pass

    def reply(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            d = json.loads(self.rfile.read(n).decode("utf-8"))
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}

    def run(self, fn):
        try:
            r = fn()
            if isinstance(r, dict) and r.get("speech"):
                r["speech"] = spoken(r["speech"], r.get("lang") or "ru")
            self.reply(200, r)
        except Transient as e:
            log("API: %s" % e)
            self.reply(503, {"error": str(e), "speech": "Список сейчас недоступен, попробуй позже."})
        except Exception as e:
            log("API error: %s" % e)
            traceback.print_exc()
            self.reply(500, {"error": str(e), "speech": "Что-то пошло не так."})

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/health":
            return self.run(health)
        if path == "/api/next":
            return self.run(lambda: {"speech": say_next(open_items(), "ru"), "items": public(sorted_items(open_items())[:3])})
        if path == "/api/list":
            return self.run(lambda: (lambda items: {"speech": say_list(items, "ru"), "items": public(items)})(sorted_items(open_items())))
        self.reply(404, {"error": "unknown path"})

    def do_POST(self):
        # Same CSRF guard as the meeting recorder: a browser on another site cannot set this header.
        if not self.headers.get("X-Requested-With"):
            return self.reply(403, {"error": "missing X-Requested-With header"})
        path, b = urlparse(self.path).path, self.body()
        text, source = (b.get("text") or "").strip(), (b.get("source") or "api")[:40]
        if path in ("/api/command", "/api/add", "/api/done"):
            if not text:
                return self.reply(400, {"error": "empty text", "speech": "Не расслышала."})
            log("%s (%s): %s" % (path, source, text[:200]))
            mode = {"/api/command": "command", "/api/add": "add", "/api/done": "command"}[path]
            return self.run(lambda: do_command(text, source, mode))
        if path == "/api/undo":
            return self.run(do_undo)
        if path == "/api/scan":
            return self.run(lambda: (scan(), {"ok": True})[1])
        if path == "/api/calibrate-tv":
            # The listener (child of VoiceTodo.app) polls for this file and then samples the
            # direction of arrival for 60 s while the TV plays.
            run = os.path.join(DATA, "run")
            os.makedirs(run, exist_ok=True)
            open(os.path.join(run, "calibrate_tv"), "w").close()
            log("TV calibration requested (%s)" % source)
            return self.reply(200, {"ok": True, "speech": "Включи телевизор на минуту, я запомню, откуда он говорит."})
        self.reply(404, {"error": "unknown path"})


def health():
    h = bridge("/health", timeout=10)
    lists = [l["title"] for l in h.get("lists") or []]
    with LOCK:
        n = len(STATE["processed"])
    return {"ok": h.get("access") == "granted" and LIST in lists, "access": h.get("access"), "list": LIST,
            "list_found": LIST in lists, "lists": lists, "processed": n, "numbering": NUMBERING,
            "listener": listener_status()}


def listener_status():
    """Wake-word listener state from run/ (written by voicetodo-listener.py / VoiceTodo.app)."""
    run = os.path.join(DATA, "run")

    def read(name):
        try:
            with open(os.path.join(run, name)) as f:
                return f.read().strip()
        except OSError:
            return None

    out = {"mic_access": read("mic_access")}
    line = read("listener")
    if line:
        parts = line.split(" ", 2)
        try:
            out["age_s"] = int(time.time() - float(parts[0]))
        except ValueError:
            pass
        out["state"] = parts[1] if len(parts) > 1 else None
        out["detail"] = parts[2] if len(parts) > 2 else ""
    lv = read("level")
    if lv:
        try:
            t, db = lv.split()
            out["level_dbfs"], out["level_age_s"] = float(db), int(time.time() - float(t))
        except ValueError:
            pass
    tv = read("tv.json")
    if tv:
        try:
            out["tv"] = json.loads(tv)
        except ValueError:
            pass
    out["calibrating"] = os.path.exists(os.path.join(run, "calibrate_tv"))
    return out


def main():
    os.makedirs(DATA, exist_ok=True)
    load_state()
    log("starting: list %r, bridge %s, model %s, port %d" % (LIST, BRIDGE, AI_MODEL, PORT))
    threading.Thread(target=scanner, name="scanner", daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
