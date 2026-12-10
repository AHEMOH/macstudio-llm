#!/usr/bin/env python3
"""Voice to-do service (com.local.voicetodo, LaunchDaemon as TARGET_USER, stdlib only).

Keeps ONE shared Apple Reminders list (VOICETODO_LIST, default "Дела") sorted by
urgency and effort:

- Spoken/typed commands arrive over a small LAN API (Home Assistant scripts, the
  living-room listener): add tasks, "what first?", mark done, delete (always asked back),
  bring back, undo. Each place (source) has a conversation of the last 5 minutes, so
  follow-ups like "нет, лучше в три часа" refer to what was just said or done.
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
# General questions: "main" (thinking) knows facts more reliably but takes ~4-6 s longer.
CHAT_MODEL = os.environ.get("VOICETODO_CHAT_MODEL") or AI_MODEL
NUMBERING = os.environ.get("VOICETODO_NUMBERING", "0") == "1"
ASSIGNEE_TAG = os.environ.get("VOICETODO_ASSIGNEE_TAG", "1") == "1"
QUICK_MIN = int(os.environ.get("VOICETODO_QUICK_MIN") or 15)
# Calendars read for "what is planned": comma list of names; empty = all except subscribed
# ones (holiday calendars). "-" = no calendar at all.
CALENDARS = (os.environ.get("VOICETODO_CALENDARS") or "").strip()
# Document questions are answered from the own document index (com.local.docsearch,
# INSTALL_DOCSEARCH) only; VOICETODO_PAPERLESS=0 switches them off.
DOCS_ON = os.environ.get("VOICETODO_PAPERLESS", "1") == "1"
DOCSEARCH = os.environ.get("VOICETODO_DOCSEARCH", "0") == "1"
DOCSEARCH_URL = "http://127.0.0.1:%s" % (os.environ.get("VOICETODO_DOCSEARCH_PORT") or "8767")
DOCSEARCH_TOKEN = os.environ.get("VOICETODO_DOCSEARCH_TOKEN") or ""
DOC_MAX = 6          # documents per answer
# General questions: the local model first; only when current facts are needed one short query
# goes to the own SearXNG (empty = no web search). Home questions read Home Assistant states
# (entities listed in DATA/ha-entities.txt) — never a service call except weather.get_forecasts.
SEARCH_URL = (os.environ.get("VOICETODO_SEARCH_URL") or "").strip().rstrip("/")
HA_URL = (os.environ.get("VOICETODO_HA_URL") or "").strip().rstrip("/")
HA_TOKEN = (os.environ.get("VOICETODO_HA_TOKEN") or "").strip()
SCAN_SEC = 60          # full scan at least this often, besides the bridge's change counter
UNDO_MIN = 15          # "undo" only reaches entries added within this many minutes
CONV_SEC = 300         # conversation memory per place: follow-ups within 5 minutes
CONFIRM_SEC = 120      # a "delete …?" question must be answered within this time
TRASH_DAYS = 7         # what was deleted or marked done by voice can be brought back this long

STATE_FILE = os.path.join(DATA, "state.json")
LOCK = threading.Lock()          # guards STATE and create/record sequences
STATE = {"processed": {}, "recent": [], "trash": []}
CONV = {}                        # source -> {"turns": [...], "pending": {...} | None}
CMD_LOCK = threading.Lock()      # one command at a time (conversation state, list changes)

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
        STATE = {"processed": s.get("processed") or {}, "recent": s.get("recent") or [],
                 "trash": s.get("trash") or []}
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
{"intent": "add|update|next|agenda|docs|list|done|delete|undo|restore|yes|no|ask|volume|home|chat|none", "lang": "ru|de", "tasks": [{"title": "...", "urgency": 1, "minutes": 10, "due": null, "time": null, "assignee": null, "why": "..."}], "update": [], "done": [], "delete": [], "restore": [], "from": null, "to": null, "keywords": [], "question": null, "reply": null, "volume": null}

intent:
- add: the input names one or more things to do, remember or buy. Every separate task is one entry in "tasks".
- next: asks what to do first / next / what is most important / what to do now or today, without naming another period.
- agenda: asks what is planned or what is going on for a day or period ("что у нас на выходных", "что на следующей неделе", "какие планы на завтра", "was steht am Wochenende an", "was haben wir nächste Woche"). "from" and "to" = first and last day, "YYYY-MM-DD"; use the Weekend / This week / Next week lines below.
- docs: a question whose answer is in the family's own papers — invoices, receipts, contracts, insurance, letters, warranties, manuals ("сколько стоил матрас", "когда мы покупали колёса для машины", "wann läuft der Handyvertrag aus", "какой номер договора страховки"). "question" = the question in full words (with what the conversation says it is about); "keywords" = three to eight search words for the archive. The documents are mostly German: German words also when asked in Russian — the thing itself, synonyms, the generic term, likely shops or brands ("Matratze", "Bett", "Lattenrost", "IKEA"), no dates.
- list: asks what is on the list or how many tasks there are.
- update: changes or adds a detail of a task that is ALREADY on the open list (a time, a day, the urgency, the wording, who does it) — "задача … будет в два часа", "перенеси … на завтра", "das mit dem Arzt ist dringend".
  Also a correction of what the assistant just did ("нет, всё-таки попозже, на три часа" right after a task was added = update that task). "update" = [{"n": number of that open task, "title": null, "due": null, "time": null, "urgency": null, "assignee": null}] with only the changed fields filled. A time without a day: due stays null (the task keeps its day). Never use add for a task that is already on the list.
- done: says a task is finished. "done" = the numbers of the matching open tasks.
- delete: asks to delete or remove a task from the list without it being done ("удали напоминание про молоко", "убери хлеб из списка", "lösch den Arzttermin"). "delete" = the numbers of the matching open tasks; the app asks for confirmation itself.
- undo: asks to take back what the assistant just did ("отмени", "отмени это", "удали последнее", "rückgängig", "das war falsch") without naming a task.
- restore: asks to bring back a task that was deleted or marked done by mistake ("верни напоминание про молоко", "молоко ещё не куплено", "hol das zurück"). "restore" = numbers of the "Recently deleted or marked done" list.
- yes / no: the answer to the assistant's open question ("да", "давай", "нет", "не надо", "ja", "nein"), also when it repeats the request ("да, удали его" = yes).
- ask: the input is about the list, but which task or what is meant stays unclear also with the conversation (e.g. "удали напоминание" and several fit). "reply" = one short question back in the input's language.
- volume: asks to make the assistant's speaker louder or quieter, to set or to tell its volume ("сделай громче", "потише", "громкость на семьдесят", "Lautstärke auf fünfzig", "какая сейчас громкость").
  "volume" = {"set": 0-100} for a number ("на полную" = 100), {"step": 1} louder, {"step": -1} quieter (2 or -2 for "намного", "viel"), {} to tell the current volume.
- home: a question about the family's home, car, energy or weather now or soon — the car's battery, range, locks or charging, the house battery, the solar panels, power from the grid, the dishwasher or dryer, a lamp or blind, the weather or the forecast. "question" = the question in full words.
  Examples: "сколько заряда у машины", "закрыта ли машина", "какая завтра погода", "когда закончит посудомойка", "wie viel liefert die Solaranlage".
- chat: any other question or request addressed to the assistant — general knowledge, advice, explanations, calculations, conversions, recipes, news, opening hours, prices in shops, small talk with the assistant, and things it cannot do (timers, music, calls). "question" = the question in full words, completed from the conversation ("а почему?" right after an answer = why exactly that).
- none: TV or background talk, unclear fragments, people talking to each other, anything not addressed to the assistant. Never invent a task.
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
Input (open tasks: 1. Купить молоко 2. Забрать посылку): "удали напоминание про молоко"
{"intent": "delete", "lang": "ru", "tasks": [], "done": [], "delete": [1]}
Input (conversation: the assistant just added "Купить молоко"; open tasks: 1. Купить молоко): "нет, всё-таки попозже, на три часа дня"
{"intent": "update", "lang": "ru", "tasks": [], "update": [{"n": 1, "title": null, "due": null, "time": "15:00", "urgency": null, "assignee": null}], "done": []}
Input (recently deleted: 1. Купить молоко): "верни молоко обратно"
{"intent": "restore", "lang": "ru", "tasks": [], "done": [], "restore": [1]}
Input: "сколько стоил матрас?"
{"intent": "docs", "lang": "ru", "tasks": [], "done": [], "question": "Сколько стоил матрас?", "keywords": ["Matratze", "Luftmatratze", "Bett", "Lattenrost", "IKEA"]}
Input: "когда мы покупали колёса для машины и за сколько?"
{"intent": "docs", "lang": "ru", "tasks": [], "done": [], "question": "Когда мы покупали колёса для машины и сколько они стоили?", "keywords": ["Reifen", "Winterreifen", "Kompletträder", "Felgen", "Reifenwechsel"]}
Input: "сделай так, чтобы тебя было лучше слышно"
{"intent": "volume", "lang": "ru", "tasks": [], "done": [], "volume": {"step": 1}}
Input: "кто написал «Войну и мир»?"
{"intent": "chat", "lang": "ru", "tasks": [], "done": [], "question": "Кто написал «Войну и мир»?"}
Input: "сколько заряда у машины?"
{"intent": "home", "lang": "ru", "tasks": [], "done": [], "question": "Сколько заряда у машины?"}
Input: "поставь таймер на десять минут"
{"intent": "chat", "lang": "ru", "tasks": [], "done": [], "question": "Поставь таймер на десять минут."}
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


def llm(user, max_tokens=700, system=None, timeout=120, temperature=0.2, model=None):
    messages = [{"role": "system", "content": system or SYSTEM}, {"role": "user", "content": user}]
    for attempt in (1, 2):
        body = {"model": model or AI_MODEL, "messages": messages, "max_tokens": max_tokens, "temperature": temperature,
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


def ask(text, items, mode, context=None, follow=False):
    """mode 'command' (anything spoken) | 'add' (caller says: this is a task) |
    'assess' (an entry typed or dictated straight into Reminders). context = lines about
    the conversation so far (context_lines)."""
    lines = [now_line(), "", "Open tasks:"]
    lines += ["%d. %s%s" % (i + 1, base_title(it["title"]), due_hint(it)) for i, it in enumerate(items)] or ["(none)"]
    if mode == "assess":
        lines += ["", "This text was typed or dictated straight into the list: intent is add, exactly one task, "
                      "keep its meaning (only clean up wording and spelling)."]
    elif mode == "add":
        lines += ["", "The caller already knows this is something to put on the list: intent is add."]
    lines += context or []
    lines += ["", "Input: " + text.strip()]
    if follow:
        lines += ["", FOLLOW_RULE]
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


FOLLOW_RULE = """This input was heard WITHOUT the wake word, in the seconds after the assistant's last answer, while people in the room may be talking to each other. Decide first whether it is meant for the assistant and add "addressed": true or false to the JSON.
addressed true ONLY for a clear request or question to the assistant: the answer to the assistant's own question, a follow-up on its last answer (how much, when, why, which one, tell more), or a new clear command or question for it.
addressed false (and intent none) for: people talking to each other, comments or reactions to the answer, agreeing or arguing with someone in the room, thanks, "ok" or "понятно", unfinished or unclear fragments, TV, and whenever you are not sure.
Not addressed, for example:
"ну вот, видишь, я же говорил"
"интересно, а я думала дороже"
"спасибо, понятно"
"давай потом посмотрим"
"na siehst du, hab ich doch gesagt"
"""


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
        task["id"] = it["id"]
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


# --- pronunciation: Latin-script words inside a Russian answer ---------------------------------
# The Russian voice reads "Reifenwechsel" or "EUROMASTER" letter by letter or the English way.
# Every such word is written in Cyrillic the way a Russian speaker in Germany says it. Order:
# own corrections (pronounce.json, edited by hand) → built-in → what the model wrote once
# (pronounce-cache.json) → one model call for the new words of this answer → German rules.

PRON_FILE = os.path.join(DATA, "pronounce.json")
PRON_CACHE_FILE = os.path.join(DATA, "pronounce-cache.json")
PRON_LOCK = threading.Lock()
PRON_CACHE = {}
PRON_TIMEOUT = 8
LATIN_WORD = re.compile(r"[A-Za-zÀ-ÖØ-öø-ÿ]+(?:['’-][A-Za-zÀ-ÖØ-öø-ÿ]+)*")
PRON_BUILTIN = {
    "GmbH": "гэ эм бэ ха", "AG": "а гэ", "KG": "ка гэ", "e.V": "э фау", "Kfz": "ка эф цэт",
    "IKEA": "Икеа", "REWE": "Реве", "ADAC": "адак", "TÜV": "тюф", "DHL": "дэ ха эль",
    "PayPal": "Пэйпал", "Amazon": "Амазон", "Tesla": "Тесла", "OK": "окей", "Termin": "Термин",
}
PRON_SYSTEM = """You check how a Russian text-to-speech voice should say foreign words that appear in Russian sentences of a family living in Germany.
Each word comes with "rules": its spelling in Cyrillic by German pronunciation rules. For ordinary German words that is usually right: keep it.
Change it only where the rules go wrong:
- English words and international brands are said the English or usual Russian way: Care = Кэр, Service = Сервис, Jobcenter = Джобцентер, PayPal = Пэйпал.
- French and other foreign names keep their own sound: Charité = Шарите.
- A compound split at the wrong place: Gutschrift = Гутшрифт (gut + Schrift), not Гучрифт; Hausarzt = Хаусарцт, not Хаузарцт.
- Abbreviations spoken letter by letter use German letter names separated by spaces: ZDF = цэт дэ эф, dm = дэ эм, Kfz = ка эф цэт; abbreviations said as a word stay a word: ADAC = адак.
- Well-known brands with a Russian spelling: EUROMASTER = Евромастер, Pirelli = Пирелли.
Never translate. Keep the rules spelling letter for letter when it is right.
Reply with ONE JSON object that maps every word exactly as given to its final Cyrillic spelling."""

_DE_RULES = [("tsch", "ч"), ("sch", "ш"), ("chs", "кс"), ("ch", "х"), ("ck", "к"), ("tz", "ц"), ("ph", "ф"),
             ("th", "т"), ("qu", "кв"), ("ei", "ай"), ("ey", "ай"), ("ai", "ай"), ("eu", "ой"), ("äu", "ой"),
             ("ie", "и"), ("ee", "е"), ("aa", "а"), ("oo", "о"), ("ss", "с"), ("ß", "с"), ("x", "кс"),
             ("z", "ц"), ("w", "в"), ("v", "ф"), ("ä", "е"), ("ö", "ё"), ("ü", "ю"), ("y", "и"), ("a", "а"),
             ("b", "б"), ("d", "д"), ("e", "е"), ("f", "ф"), ("g", "г"), ("h", "х"), ("i", "и"), ("k", "к"),
             ("l", "л"), ("m", "м"), ("n", "н"), ("o", "о"), ("p", "п"), ("r", "р"), ("s", "с"), ("t", "т"),
             ("u", "у"), ("j", "й"), ("é", "е"), ("è", "е"), ("ê", "е"), ("á", "а"), ("à", "а"), ("â", "а"),
             ("ó", "о"), ("ô", "о"), ("í", "и"), ("ú", "у"), ("ç", "с"), ("ñ", "нь")]
_DE_MULTI = [r for r in _DE_RULES if len(r[0]) > 1]
_DE_SINGLE = dict(r for r in _DE_RULES if len(r[0]) == 1)
_DE_LETTERS = {"a": "а", "b": "бэ", "c": "цэ", "d": "дэ", "e": "э", "f": "эф", "g": "гэ", "h": "ха", "i": "и",
               "j": "йот", "k": "ка", "l": "эль", "m": "эм", "n": "эн", "o": "о", "p": "пэ", "q": "ку", "r": "эр",
               "s": "эс", "t": "тэ", "u": "у", "v": "фау", "w": "вэ", "x": "икс", "y": "ипсилон", "z": "цэт",
               "ä": "э", "ö": "ё", "ü": "ю"}
_VOWELS = "aeiouäöüy"


def de_to_cyrillic(word):
    """German spelling rules — only the fallback when the model is not reachable."""
    if "-" in word:
        return "-".join(de_to_cyrillic(p) for p in word.split("-") if p)
    w = word.lower().replace("’", "").replace("'", "")
    if word.isupper() and (len(w) <= 3 or not any(ch in _VOWELS for ch in w)):
        return " ".join(_DE_LETTERS.get(ch, ch) for ch in w)           # "AOK", "DB"
    out, i = [], 0
    while i < len(w):
        ch = w[i]
        nxt = w[i + 1] if i + 1 < len(w) else ""
        multi = next(((k, v) for k, v in _DE_MULTI if w.startswith(k, i)), None)
        if i == 0 and w[:2] in ("st", "sp"):
            out.append("ш" + ("т" if w[1] == "t" else "п")); i += 2
        elif multi:                                                    # sch, ch, ei, ie, ck, …
            out.append(multi[1]); i += len(multi[0])
        elif ch == "h" and i and w[i - 1] in _VOWELS and nxt not in _VOWELS:
            i += 1                                                     # "Bahn", "Uhr"
        elif ch == "s" and nxt and nxt in _VOWELS and (i == 0 or w[i - 1] in _VOWELS + "lmnr"):
            out.append("з"); i += 1
        elif ch == "j" and nxt and nxt in "aeouü":
            out.append({"a": "я", "e": "е", "o": "ё", "u": "ю", "ü": "ю"}[nxt]); i += 2
        elif ch == "c":
            out.append("ц" if nxt and nxt in "eiäy" else "к"); i += 1
        elif ch in "eä" and i == 0:
            out.append("э"); i += 1
        elif ch == "g" and i == len(w) - 1 and w.endswith("ig"):
            out.append("х"); i += 1
        elif ch == "l" and (not nxt or nxt not in _VOWELS + "l"):      # "Wechsel", "Helmut": light German l
            out.append("ль"); i += 1
        else:
            out.append(_DE_SINGLE.get(ch, ch)); i += 1
        if len(out) > 1 and out[-1] == out[-2] and out[-1] in "бвгдзклмнпрстфхц":
            out.pop()                                                   # double consonants: "Mutter"
    s = "".join(out)
    return s[:1].upper() + s[1:] if word[:1].isupper() else s


def _pron_load():
    for path in (PRON_CACHE_FILE,):
        try:
            with open(path, encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                PRON_CACHE.update({k: v for k, v in d.items() if isinstance(v, str)})
        except (OSError, ValueError):
            pass


def _pron_own():
    """Own corrections, read on every answer — an edit needs no restart."""
    try:
        with open(PRON_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if isinstance(v, str)} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _pron_ask(words):
    """One model call for the new words → {word: cyrillic}; {} when the model fails."""
    try:
        # Measured 2026-12-09 on 62 words: written from scratch the model got ~1 in 7 wrong
        # ("Рундфэнкбэйтраг", "ц дэ ф"); correcting the rules spelling it got nearly all right.
        user = json.dumps([{"word": w, "rules": de_to_cyrillic(w)} for w in words], ensure_ascii=False)
        r = llm(user, max_tokens=60 + 30 * len(words), system=PRON_SYSTEM, timeout=PRON_TIMEOUT)
    except Exception as e:
        log("pronunciation: model failed (%s) — German rules used" % e)
        return {}
    out = {}
    for w in words:
        v = r.get(w) if isinstance(r, dict) else None
        if isinstance(v, str) and v.strip() and not re.search(r"[A-Za-z]", v) and len(v) <= 4 * len(w) + 20:
            out[w] = " ".join(v.split())
    return out


def pronounce(text, lang):
    """Russian answer → the same with every Latin-script word in Cyrillic. German answers are read
    by the German voice (the listener picks it by "lang") and stay as they are."""
    if not text or lang == "de" or not LATIN_WORD.search(text):
        return text
    own = _pron_own()
    words = list(dict.fromkeys(m.group(0) for m in LATIN_WORD.finditer(text)))
    with PRON_LOCK:
        new = [w for w in words if w not in own and w not in PRON_BUILTIN and w not in PRON_CACHE]
        if new:
            got = _pron_ask(new[:20])
            if got:
                PRON_CACHE.update(got)
                try:
                    tmp = PRON_CACHE_FILE + ".tmp"
                    with open(tmp, "w", encoding="utf-8") as f:
                        json.dump(PRON_CACHE, f, ensure_ascii=False, indent=0, sort_keys=True)
                    os.replace(tmp, PRON_CACHE_FILE)
                except OSError as e:
                    log("pronunciation: cannot save the cache: %s" % e)
                log("pronunciation learned: %s" % ", ".join("%s = %s" % kv for kv in sorted(got.items())))
        table = dict(PRON_BUILTIN)
        table.update(PRON_CACHE)
    table.update(own)

    def one(m):
        w = m.group(0)
        return table.get(w) or table.get(w.lower()) or de_to_cyrillic(w)

    return LATIN_WORD.sub(one, text)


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


# --- speaker volume (living room) -------------------------------------------------------------
# The listener sends the current volume with every command, applies the new one and keeps it
# (run/volume) — this service only understands the request and words the answer.

VOLUME_STEP = 10       # "громче" / "тише"; "намного" = twice
VOLUME_MIN = 5         # never silent by voice: the answer itself must stay audible
VOL_CORE = {"громкость", "громкости", "звук", "звука", "звуком", "lautstärke", "ton"}
VOL_UP = {"громче", "погромче", "прибавь", "прибавить", "увеличь", "lauter"}
VOL_DOWN = {"тише", "потише", "убавь", "убавить", "уменьши", "leiser"}
VOL_MAX = {"максимум", "полную", "максимальную", "maximal", "maximum", "voll"}
VOL_BIG = {"намного", "гораздо", "сильно", "сильнее", "viel", "deutlich"}
VOL_ASK = {"какая", "какой", "сколько", "wie", "welche"}
VOL_FILL = {"сделай", "сделать", "поставь", "установи", "давай", "пожалуйста", "ещё", "еще", "чуть",
            "чуточку", "немного", "немножко", "на", "в", "до", "процентов", "процента", "процент", "сейчас",
            "можно", "у", "тебя", "mach", "bitte", "die", "den", "auf", "etwas", "noch", "ein", "bisschen",
            "stell", "prozent", "ist", "es", "dreh", "jetzt", "oh", "so", "the", "okay", "ok"}
RU_NUMWORDS = dict([(w, i) for i, w in enumerate(RU_ONES)] + [(w, i * 10) for i, w in enumerate(RU_TENS) if w]
                   + [("сто", 100)])
DE_NUMWORDS = dict([(de_num(i), i) for i in range(101)] + [("hundert", 100)])


def volume_command(text):
    """A plain volume request ("сделай громкость сто процентов", "погромче", "Lautstärke auf 50",
    "какая сейчас громкость") → the parsed intent without the LLM; None for anything else. Every
    word must belong to a volume request, so "напомни купить колонку погромче" still goes to the LLM."""
    words = re.findall(r"[0-9]+|[a-zäöüßа-яё]+", text.lower())
    if not words:
        return None
    nums, de, kind = [], False, set()
    for w in words:
        if w.isdigit():
            nums.append(int(w))
        elif w in RU_NUMWORDS:
            nums.append(RU_NUMWORDS[w])
        elif w in DE_NUMWORDS:
            nums.append(DE_NUMWORDS[w])
            de = True
        elif w in VOL_CORE or w in VOL_UP or w in VOL_DOWN:
            kind.add("up" if w in VOL_UP else "down" if w in VOL_DOWN else "core")
            de = de or w in ("lautstärke", "lauter", "leiser", "ton")
        elif w in VOL_MAX:
            nums.append(100)
        elif w in VOL_BIG:
            kind.add("big")
        elif w in VOL_ASK:
            kind.add("ask")
        elif w in VOL_FILL:
            de = de or w in ("mach", "bitte", "die", "den", "auf", "etwas", "noch", "stell", "prozent", "dreh", "jetzt")
        else:
            return None
    if not kind & {"core", "up", "down"} or {"up", "down"} <= kind:
        return None
    if nums and kind & {"up", "down"}:   # "громче на двадцать" = twenty points up
        vol = {"delta": sum(nums) * (1 if "up" in kind else -1)}
    elif nums:
        vol = {"set": sum(nums)}
    elif kind & {"up", "down"}:
        vol = {"step": (2 if "big" in kind else 1) * (1 if "up" in kind else -1)}
    elif "ask" in kind:
        vol = {}
    else:
        return None
    return {"intent": "volume", "lang": "de" if de else "ru", "volume": vol}


def volume_answer(req, now, lang):
    """→ {"intent": "volume", "speech": …, "volume": new} (no "volume" when nothing to set)."""
    ru = lang != "de"
    if now is None:
        return {"intent": "volume", "speech": "Громкость меняю только в гостиной." if ru
                else "Die Lautstärke ändere ich nur im Wohnzimmer."}
    req = req if isinstance(req, dict) else {}
    try:
        want = int(float(req["set"])) if req.get("set") is not None else None
        step = int(float(req.get("step") or 0))
        delta = int(float(req.get("delta") or 0))
    except (TypeError, ValueError):
        want, step, delta = None, 0, 0
    if delta:
        want, step = now + delta, (1 if delta > 0 else -1)
    if want is None and not step:
        level = ru_num(now) + " " + ru_plural(now, "процент", "процента", "процентов") if ru \
            else de_num(now) + " Prozent"
        return {"intent": "volume", "speech": ("Сейчас громкость %s." if ru else "Die Lautstärke ist %s.") % level}
    new = want if want is not None else now + max(-3, min(3, step)) * VOLUME_STEP
    new = max(VOLUME_MIN, min(100, new))
    level = ru_num(new) + " " + ru_plural(new, "процент", "процента", "процентов") if ru else de_num(new) + " Prozent"
    if step > 0 and now >= 100:
        speech = "Громче уже нельзя, громкость %s." if ru else "Lauter geht nicht, die Lautstärke ist %s."
    elif step < 0 and now <= VOLUME_MIN:
        speech = "Тише уже нельзя, громкость %s." if ru else "Leiser geht nicht, die Lautstärke ist %s."
    else:
        speech = "Громкость %s." if ru else "Lautstärke %s."
    return {"intent": "volume", "speech": speech % level, "volume": new}


def do_command(text, source, mode="command", forced=None, volume=None, follow=False):
    with CMD_LOCK:
        r = _do_command(text, source, mode, forced, volume, follow)
    r.setdefault("lang", LAST_LANG[0])
    return r


LAST_LANG = ["ru"]


def _do_command(text, source, mode, forced, volume=None, follow=False):
    c = conv(source)
    pend = c["pending"]
    yn = yes_no(text) if pend and mode == "command" and not forced else None
    vc = volume_command(text) if mode == "command" and not forced and not yn else None
    if vc:                         # "громче", "громкость сто процентов": no LLM, no list needed
        items, trash, r = [], [], vc
    else:
        items = sorted_items(open_items())
        trash = trash_list()
    if forced:
        r = dict(forced, lang=LAST_LANG[0])
    elif yn:                       # a plain "да" / "нет" needs no LLM
        r = {"intent": yn, "lang": pend["lang"]}
    elif not vc:
        r = ask(text, items, mode, context_lines(c, trash) if mode == "command" else None, follow)
    if follow and not yn and not vc and r.get("addressed") is not True:
        # Heard without the wake word right after an answer, but not meant for the assistant:
        # people talking in the room, a comment on the answer, thanks (user wish 2026-12-10).
        # Dropped silently; an open question stays as if nothing had been said.
        log("follow-up ignored, not for the assistant: %s" % text[:200])
        return {"intent": "none", "speech": "", "ignored": True, "expect_reply": False}
    intent, lang = r.get("intent"), r["lang"]
    LAST_LANG[0] = lang
    if pend and intent == "delete":
        ids = [it["id"] for it in (pick(items, n) for n in r.get("delete") or []) if it]
        if ids and sorted(ids) == sorted(pend["ids"]):
            intent = r["intent"] = "yes"   # the same delete again ("да, удали его") = confirmed
    if intent not in ("yes", "no"):
        c["pending"] = None        # something new: an unanswered question is dropped
    acts = []
    if intent == "volume":
        out = volume_answer(r.get("volume"), volume, lang)
        log("volume (%s): %s -> %s" % (source, volume, out.get("volume", "unchanged")))
    else:
        out = run_intent(r, text, items, trash, c, lang, source, acts)
    # After every spoken answer the living room listens a few seconds more without the wake
    # word (user wish 2026-12-10): "question" = the assistant asked something, "open" = a
    # follow-up may come. The listener only takes the speaker's own voice there.
    asked = bool(c["pending"]) or out.get("intent") == "ask" or bool(out.pop("ask_back", False))
    out["expect_reply"] = asked or bool(out.get("speech")) and intent != "none"
    out["listen"] = "question" if asked else "open"
    if intent != "none":
        c["turns"].append({"ts": time.time(), "user": text, "said": out.get("speech") or "", "acts": acts})
        conv_save()
    return out


def pick(items, n):
    try:
        i = int(n)
    except (TypeError, ValueError):
        return None
    return items[i - 1] if 1 <= i <= len(items) else None


def not_found(intent, lang):
    return {"intent": intent, "speech": "Не нашла такую задачу." if lang == "ru" else "Diese Aufgabe habe ich nicht gefunden."}


def run_intent(r, text, items, trash, c, lang, source, acts):
    intent = r.get("intent")
    ru = lang == "ru"
    if intent == "add":
        tasks = add_tasks(r["tasks"], source)
        acts += [{"op": "added", "id": t["id"], "title": t["title"]} for t in tasks]
        return {"intent": "add", "speech": say_added(tasks, lang), "tasks": tasks}
    if intent == "update":
        return update_tasks(r["update"], items, lang, source, acts)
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
        kws = r.get("keywords") or r.get("queries") or []
        out = answer_from_documents(r.get("question") or text, kws if isinstance(kws, list) else [], lang,
                                    recent_docs(c))
        acts += [{"op": "answered from document %s" % d["id"], "title": d["title"]} for d in (out.get("docs") or [])[:2]]
        return out
    if intent == "chat":
        return answer_chat(r.get("question") or text, lang, c, acts)
    if intent == "home":
        return answer_home(r.get("question") or text, lang, c)
    if intent == "list":
        return {"intent": "list", "speech": say_list(items, lang), "items": public(items)}
    if intent == "done":
        hit = []
        for n in r.get("done") or []:
            it = pick(items, n)
            if not it or any(a["id"] == it["id"] for a in acts):
                continue
            bridge("/reminders/update", {"id": it["id"], "completed": True})
            to_trash(it, "done")
            acts.append({"op": "marked done", "id": it["id"], "title": base_title(it["title"])})
            hit.append(base_title(it["title"]))
            log("done (%s): %s" % (source, it["title"]))
        if not hit:
            return not_found("done", lang)
        renumber()
        return {"intent": "done", "speech": ("Отметила как сделано: " if ru else "Erledigt: ") + ", ".join(hit) + "."}
    if intent == "delete":
        sel = []
        for n in r.get("delete") or []:
            it = pick(items, n)
            if it and it not in sel:
                sel.append(it)
        return ask_delete(sel, c, lang)
    if intent == "yes":
        return confirm(c, lang, source, acts)
    if intent == "no":
        if c["pending"]:
            log("not confirmed: %s" % c["pending"]["question"])
            c["pending"] = None
            return {"intent": "no", "speech": "Хорошо, оставляю." if ru else "Gut, es bleibt."}
        return {"intent": "no", "speech": "Хорошо." if ru else "Gut."}
    if intent == "undo":
        return undo(c, items, trash, lang, source, acts)
    if intent == "restore":
        sel = []
        for n in r.get("restore") or []:
            t = pick(trash, n)
            if t and t not in sel:
                sel.append(t)
        return restore(sel, lang, source, acts)
    if intent == "ask":
        q = r.get("reply").strip() if isinstance(r.get("reply"), str) else ""
        return {"intent": "ask", "speech": q or ("Что именно ты имеешь в виду?" if ru else "Was genau meinst du?")}
    return {"intent": "none", "speech": ""}


# --- conversation: follow-ups, confirmations, bring back -------------------------------------

YES = {"да", "ага", "угу", "конечно", "давай", "верно", "точно", "удали", "удаляй", "удалить", "можно",
       "пожалуйста", "ok", "okay", "ок", "окей", "ja", "jawohl", "genau", "klar", "bitte", "lösch",
       "löschen", "mach", "yes"}
NO = {"нет", "не", "неа", "отмена", "отмени", "стоп", "оставь", "оставить", "nein", "nee", "nicht",
      "stopp", "abbrechen", "lass", "behalten", "no"}
FILLER = {"надо", "это", "ну", "так", "его", "её", "ее", "их", "всё", "все", "das", "es", "so", "nun",
          "doch", "sie", "ihn", "alles"}


def yes_no(text):
    """A plain yes or no (to the open question) without the LLM; None = anything else."""
    words = re.findall(r"\w+", (text or "").lower())
    if not words or len(words) > 5 or any(w not in YES | NO | FILLER for w in words):
        return None
    if any(w in NO for w in words):
        return "no"
    return "yes" if any(w in YES for w in words) else None


CONV_FILE = os.path.join(DATA, "conversation.json")


def conv_save():
    """The last minutes of every place, so a restart (update) does not cut a conversation."""
    try:
        keep = {k: {"turns": v["turns"]} for k, v in CONV.items() if v["turns"]}
        tmp = CONV_FILE + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
            json.dump(keep, f, ensure_ascii=False)
        os.replace(tmp, CONV_FILE)
    except (OSError, TypeError, ValueError) as e:
        log("cannot save the conversation: %s" % e)


def conv_load():
    try:
        with open(CONV_FILE, encoding="utf-8") as f:
            d = json.load(f)
        for k, v in (d.items() if isinstance(d, dict) else []):
            turns = [t for t in v.get("turns") or [] if isinstance(t, dict) and time.time() - t.get("ts", 0) < CONV_SEC]
            if turns:
                CONV[k] = {"turns": turns, "pending": None}
    except (OSError, ValueError, AttributeError):
        pass


def conv(source):
    """The conversation of one place (living room, Home Assistant): turns of the last
    CONV_SEC and an open question (pending) of at most CONFIRM_SEC."""
    now = time.time()
    c = CONV.setdefault(source, {"turns": [], "pending": None})
    c["turns"] = [t for t in c["turns"] if now - t["ts"] < CONV_SEC][-10:]
    if c["pending"] and now - c["pending"]["ts"] > CONFIRM_SEC:
        c["pending"] = None
    return c


def trash_list():
    """Deleted / marked done by voice within TRASH_DAYS, most recent first (= prompt numbering)."""
    cutoff = time.time() - TRASH_DAYS * 86400
    with LOCK:
        return [t for t in reversed(STATE["trash"]) if t["ts"] > cutoff][:10]


def to_trash(it, op):
    entry = {"id": it["id"], "title": it.get("title") or "", "notes": it.get("notes") or "",
             "priority": it.get("priority") or 0, "due": it.get("due") or None, "op": op, "ts": int(time.time())}
    with LOCK:
        STATE["trash"] = [t for t in STATE["trash"] if t["id"] != it["id"]][-29:] + [entry]
        save_state()


def context_lines(c, trash):
    out = []
    if c["turns"]:
        out += ["", "Conversation of the last minutes, oldest first. Use it to resolve references (\"это\", "
                "\"нет, лучше в три\", \"да\", \"das\"); the new input may also be about something else entirely:"]
        for t in c["turns"]:
            hm = time.strftime("%H:%M", time.localtime(t["ts"]))
            did = "; ".join("%s: %s" % (a["op"], a["title"]) for a in t["acts"])
            out.append("[%s] Person: %s" % (hm, t["user"]))
            out.append("[%s] Assistant: %s%s" % (hm, t["said"] or "(no answer)", " [%s]" % did if did else ""))
    if c["pending"]:
        out += ["", "The assistant's question is still open: \"%s\" — an answer to it is intent yes or no."
                % c["pending"]["question"]]
    if trash:
        out += ["", "Recently deleted or marked done (bring back with intent restore, by number):"]
        for i, t in enumerate(trash):
            out.append("%d. %s (%s %s)" % (i + 1, base_title(t["title"]),
                                           "deleted" if t["op"] == "deleted" else "marked done",
                                           time.strftime("%d.%m. %H:%M", time.localtime(t["ts"]))))
    return out


def ask_delete(sel, c, lang):
    """Deleting is always asked back first; the answer comes as the next command."""
    if not sel:
        return not_found("delete", lang)
    titles = [base_title(it["title"]) for it in sel]
    if lang == "de":
        q = ("„%s“ löschen?" % titles[0]) if len(titles) == 1 else "%s löschen: %s?" % (
            count_words(len(titles), "de", None, ("Aufgabe", "Aufgaben")), ", ".join(titles))
    else:
        q = ("Удалить «%s»?" % titles[0]) if len(titles) == 1 else "Удалить %s: %s?" % (
            count_words(len(titles), "ru", ("задачу", "задачи", "задач"), None, acc=True), ", ".join(titles))
    c["pending"] = {"op": "delete", "ids": [it["id"] for it in sel], "question": q, "lang": lang, "ts": time.time()}
    log("asking: %s" % q)
    return {"intent": "delete", "speech": q}


def confirm(c, lang, source, acts):
    p, c["pending"] = c["pending"], None
    ru = lang == "ru"
    if not p:
        return {"intent": "yes", "speech": "Сейчас нечего подтверждать." if ru else "Es gibt gerade nichts zu bestätigen."}
    current = {it["id"]: it for it in open_items()}
    gone = []
    for i in p["ids"]:
        it = current.get(i)
        if not it:
            continue
        bridge("/reminders/delete", {"id": i})
        to_trash(it, "deleted")
        with LOCK:
            STATE["recent"] = [x for x in STATE["recent"] if x["id"] != i]
            save_state()
        acts.append({"op": "deleted", "id": i, "title": base_title(it["title"])})
        gone.append(base_title(it["title"]))
        log("deleted (%s): %s" % (source, it["title"]))
    if not gone:
        return {"intent": "yes", "speech": "Этой задачи уже нет в списке." if ru else "Die Aufgabe steht nicht mehr auf der Liste."}
    renumber()
    return {"intent": "yes", "speech": ("Удалила: " if ru else "Gelöscht: ") + ", ".join(gone) + "."}


def restore(sel, lang, source, acts):
    """Bring back what was deleted (created anew with title, notes, priority, due) or
    marked done (opened again)."""
    ru = lang == "ru"
    back = []
    for t in sel:
        it = None
        if t["op"] == "done":
            try:
                it = bridge("/reminders/update", {"id": t["id"], "completed": False})
            except RuntimeError:
                it = None              # deleted meanwhile: create it again
        if it is None:
            body = {"list": LIST, "title": t["title"], "notes": t.get("notes") or "", "priority": t.get("priority") or 0}
            if t.get("due"):
                body["due"] = t["due"]
            it = bridge("/reminders/create", body)
        with LOCK:
            mark_processed(it["id"], it["title"], "restored via " + source)
            STATE["trash"] = [x for x in STATE["trash"] if not (x["id"] == t["id"] and x["ts"] == t["ts"])]
            save_state()
        acts.append({"op": "restored", "id": it["id"], "title": base_title(t["title"])})
        back.append(base_title(t["title"]))
        log("restored (%s): %s" % (source, t["title"]))
    if not back:
        return {"intent": "restore", "speech": "Не нашла, что вернуть." if ru else "Ich habe nichts zum Zurückholen gefunden."}
    renumber()
    return {"intent": "restore", "speech": ("Вернула: " if ru else "Wieder da: ") + ", ".join(back) + "."}


UNDO_OPS = ("added", "restored", "deleted", "marked done", "updated")


def undo(c, items, trash, lang, source, acts):
    """Take back the last thing done in this conversation: added → asked back, then deleted;
    deleted / marked done → brought back; changed → old values."""
    ru = lang == "ru"
    nothing = {"intent": "undo", "speech": "Нечего отменять." if ru else "Es gibt nichts rückgängig zu machen."}
    # a document answer is nothing to take back: look past it
    last = next((t for t in reversed(c["turns"]) if any(a["op"] in UNDO_OPS for a in t["acts"])), None)
    by_id = {it["id"]: it for it in items}
    if last is None:
        # no conversation: what was added last (within UNDO_MIN), e.g. through Home Assistant
        with LOCK:
            recent = [x for x in STATE["recent"] if time.time() - x["ts"] < UNDO_MIN * 60]
        sel = [by_id[x["id"]] for x in recent[-1:] if x["id"] in by_id]
        return ask_delete(sel, c, lang) if sel else nothing
    parts = []
    gone = {a["id"] for a in last["acts"] if a["op"] in ("deleted", "marked done")}
    if gone:
        parts.append(restore([t for t in trash if t["id"] in gone], lang, source, acts)["speech"])
    reverted = []
    for a in last["acts"]:
        if a["op"] == "updated" and a["id"] in by_id:
            b = a["before"]
            bridge("/reminders/update", {"id": a["id"], "title": b["title"], "notes": b["notes"],
                                         "priority": b["priority"], "due": b["due"]})
            acts.append({"op": "updated back", "id": a["id"], "title": base_title(b["title"])})
            reverted.append(base_title(b["title"]))
            log("undo (%s): %s back to %s" % (source, a["title"], b))
    if reverted:
        parts.append(("Вернула как было: " if ru else "Wieder wie vorher: ") + ", ".join(reverted) + ".")
    sel = [by_id[a["id"]] for a in last["acts"] if a["op"] in ("added", "restored") and a["id"] in by_id]
    if sel:
        parts.append(ask_delete(sel, c, lang)["speech"])
    if not parts:
        return nothing
    return {"intent": "undo", "speech": " ".join(parts)}


def update_tasks(updates, items, lang, source, acts=None):
    """Change existing entries: day/time (moves the alert), urgency, wording, assignee."""
    said = []
    for u in updates:
        it = pick(items, u.get("n"))
        if not it:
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
        if acts is not None:
            acts.append({"op": "updated", "id": it["id"], "title": title,
                         "before": {"title": old, "notes": it.get("notes") or "", "priority": it.get("priority") or 0,
                                    "due": it.get("due") or None}})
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
When the total also contains other positions (mounting, delivery, service, discounts), say what the asked thing cost and what the total includes.
Example: "шины стоили пятьсот восемьдесят четыре евро, вместе с монтажом и скидкой — шестьсот шестнадцать евро".
Write EVERY number, amount, date, unit and abbreviation out in full words with correct grammar (Russian: "шестьсот сорок девять евро девяносто центов", "в марте две тысячи двадцать пятого года"; German: "sechshundertneunundvierzig Euro", "im März zweitausendfünfundzwanzig").
No digits, no symbols, no lists.
Name the shop or sender and the date when it helps. If several documents fit, answer from the most likely one and say briefly that there are more. If the documents answer only part of it (an offer or a credit note instead of an invoice, a price without a date), still give what they say and name the kind of document ("по предложению автосервиса … стоили бы …"). A document marked "(the document of the previous answer)" is what the last answer was about: a short follow-up ("а скидки были?", "und wann war das?") is about it unless the question names something else.
Ignore documents that only match a word by accident (general terms and conditions, manuals) unless they are the answer. If nothing answers the question: found false and say in one sentence that you did not find it in the documents."""

def index_documents(question, keywords):
    """The own document index (docsearch: meaning + keywords, reranked). Returns
    [{id, title, url, block}], or None when the index is not reachable."""
    kws = []
    for k in keywords:
        for w in re.split(r"\s+OR\s+|,", str(k)):
            w = " ".join(re.sub(r"[*()\"]", " ", w).split())
            if len(w) >= 3 and w.lower() not in ("and", "not") and w not in kws:
                kws.append(w)
    body = json.dumps({"query": question, "keywords": kws[:12], "limit": DOC_MAX}).encode("utf-8")
    req = Request(DOCSEARCH_URL + "/api/search", data=body, headers={
        "Content-Type": "application/json", "Authorization": "Bearer " + DOCSEARCH_TOKEN})
    try:
        with urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode("utf-8"))
    except (URLError, socket.timeout, ConnectionError, ValueError) as e:
        log("docs: document index unavailable (%s)" % getattr(e, "reason", e))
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


def recent_docs(c):
    """The documents of the newest document answer in this conversation, newest first."""
    for t in reversed(c["turns"]):
        ids = [int(m.group(1)) for m in (re.match(r"answered from document (\d+)$", a.get("op") or "")
                                         for a in t.get("acts") or []) if m]
        if ids:
            return ids[:2]
    return []


def document_block(did, max_chars=6000):
    """The whole text of one indexed document as a prompt block, or None."""
    req = Request("%s/api/document?id=%d&max_chars=%d" % (DOCSEARCH_URL, did, max_chars),
                  headers={"Authorization": "Bearer " + DOCSEARCH_TOKEN})
    try:
        with urlopen(req, timeout=10) as r:
            h = json.loads(r.read().decode("utf-8"))
    except (URLError, socket.timeout, ConnectionError, ValueError) as e:
        log("docs: document %s not readable (%s)" % (did, getattr(e, "reason", e)))
        return None
    head = "Date: %s | From: %s | Type: %s" % ((h.get("date") or "")[:10], h.get("correspondent") or "-",
                                               h.get("type") or "-")
    return {"id": h["doc_id"], "title": h.get("title") or "", "url": h.get("url"),
            "block": "[Document %d] %s (the document of the previous answer)\n%s\n%s" % (
                h["doc_id"], h.get("title") or "", head, h.get("text") or "")}


def answer_from_documents(question, keywords, lang, follow=()):
    """follow: documents of the previous answer — a follow-up ("а скидки были?") is searched
    afresh, but alone that question finds other documents (seen 2026-12-09: Shell receipts
    instead of the tyre invoice), so their whole text goes first."""
    ru = lang == "ru"
    if not (DOCS_ON and DOCSEARCH and DOCSEARCH_TOKEN):
        return {"intent": "docs", "lang": lang, "speech": "Поиск по документам не включён." if ru
                else "Die Dokumentsuche ist nicht eingeschaltet."}
    docs = index_documents(question, keywords)
    if docs is None:
        return {"intent": "docs", "lang": lang, "speech": "Поиск по документам сейчас недоступен." if ru
                else "Die Dokumentsuche ist gerade nicht erreichbar."}
    if not docs:
        return {"intent": "docs", "lang": lang, "docs": [],
                "speech": "В документах ничего не нашла." if ru else "In den Dokumenten habe ich nichts gefunden."}
    prev = [b for b in (document_block(i) for i in follow) if b]
    if prev:
        ids = [b["id"] for b in prev]
        docs = prev + [d for d in docs if d["id"] not in ids]
        log("docs: follow-up, whole text of %s added" % ids)
    user = "%s\nLanguage: %s\nQuestion: %s\n\n%s" % (now_line().split("\n")[0], lang, question,
                                                    "\n\n".join(d["block"] for d in docs))
    r = llm(user, max_tokens=400, system=DOCS_SYSTEM)
    answer = (r.get("answer") or "").strip() if isinstance(r, dict) else ""
    if not answer:
        answer = "В документах ничего не нашла." if ru else "In den Dokumenten habe ich nichts gefunden."
    used = [i for i in (r.get("docs") or []) if isinstance(i, int)] if isinstance(r, dict) else []
    found = r.get("found") is not False if isinstance(r, dict) else False
    log("docs answer (%s): %s" % (used, answer[:200]))
    # nothing found → no documents remembered, so a follow-up still sees the last real answer's
    return {"intent": "docs", "lang": lang, "speech": answer,
            "docs": [{"id": d["id"], "title": d["title"], "url": d["url"]} for d in docs
                     if found and (not used or d["id"] in used)]}


# --- general questions, web search, home ------------------------------------------------

CHAT_SYSTEM = """You are the voice assistant in the living room of a family in Germany who speak Russian and German. Your answer is read aloud by a speech synthesizer.

Reply with ONE JSON object: {"text": "...", "answer": "...", "ask_back": false, "search": null}

text: first write the answer as in a book — correct facts, numbers as digits, any calculation written out and done carefully.
answer: then the same answer for speech in the language given (ru or de): natural spoken language, usually one to three short sentences (at most about 50 words); only when asked for details ("подробнее", "расскажи", "erklär genauer") up to about 120 words.
In answer: no lists, no markdown, no emojis, no links; every number, date, unit and abbreviation from text written out in full words with correct grammar (years and dates as ordinal words where the language needs it) — never change a number.
Answer from your own knowledge. If you are not sure, say so briefly instead of guessing. Never invent facts about the family, their papers, their to-do list or their home.
Health, law, money: give general information and suggest asking a doctor, lawyer or advisor when it matters.
ask_back: true when the question is unclear or misses something you need (which city, for how many people, which one is meant); answer is then ONE short question back. Do not ask back when a sensible answer is possible.
search: only when a good answer needs current facts you cannot know (news, today's events, opening hours, current prices, results, weather elsewhere, anything after your training data): a short web search query, without any personal details (no family names, addresses, numbers or document contents); answer is null then. Otherwise null.
You cannot set timers or alarms, play music, call anyone or switch devices: say so in one sentence and offer what you can do (put it on the to-do list, answer a question).
Use the conversation for what a short follow-up refers to ("а почему?", "und wann?")."""

HOME_SYSTEM = """You answer a family member's spoken question about their home, car, energy system, appliances or the weather ONLY from the current Home Assistant readings given. Your answer is read aloud.

Reply with ONE JSON object: {"text": "...", "answer": "...", "ask_back": false}

text: first the answer with the numbers as digits, rounded sensibly (64.3 % = about 64 %).
answer: then the same for speech in the language given (ru or de), one to three short sentences, every number, unit and time from text in full words with correct grammar — never change a number.
Every reading says how old it is. The car only reports while it is awake: when its readings are older than about an hour, say how old they are. Never suggest waking the car. You can only read — never claim to have switched or changed anything.
Names: "car_model_y", "Tesla Model Y" and the German car sensors = the family car; "dc_battery" = the house battery (Victron); "dc_pv" = the solar panels; "ac_grid" = the power grid; "Geschirrspüler" = dishwasher; "Trockner" = dryer.
If the readings do not answer the question, say so in one sentence. ask_back only when it is unclear what is meant."""


def conv_text(c):
    """The conversation of the last minutes for the answering prompts."""
    if not c["turns"]:
        return "Conversation so far: (none)"
    out = ["Conversation so far, oldest first:"]
    for t in c["turns"]:
        hm = time.strftime("%H:%M", time.localtime(t["ts"]))
        out.append("[%s] Person: %s" % (hm, t["user"]))
        out.append("[%s] Assistant: %s" % (hm, t["said"] or "(no answer)"))
    return "\n".join(out)


def web_search(query, n=5):
    """Own SearXNG (JSON API) → [{title, site, text}] or None. Only the query leaves the house."""
    url = "%s/search?%s" % (SEARCH_URL, urlencode({"q": query, "format": "json", "language": "auto",
                                                  "safesearch": 1}))
    log("web search: %s" % query)
    try:
        with urlopen(Request(url, headers={"Accept": "application/json", "User-Agent": "voicetodo"}), timeout=10) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except (URLError, socket.timeout, ConnectionError, ValueError) as e:
        log("web search failed: %s" % getattr(e, "reason", e))
        return None
    out = [{"title": "", "site": "", "text": str(a)} for a in (d.get("answers") or [])[:2]]
    for h in (d.get("results") or [])[:n]:
        text = " ".join((h.get("content") or "").split())[:400]
        if text or h.get("title"):
            out.append({"title": (h.get("title") or "").strip(), "site": urlparse(h.get("url") or "").netloc,
                        "text": text})
    return out[:n]


def answer_chat(question, lang, c, acts):
    """General question: the local model; one web search when it asks for current facts."""
    ru = lang == "ru"
    base = "%s\nLanguage: %s\n%s\n\nQuestion: %s" % (now_line().split("\n")[0], lang, conv_text(c), question)
    tokens = 900 if CHAT_MODEL == AI_MODEL else 3000      # text + answer; a thinking model reasons first
    r = llm(base, max_tokens=tokens, system=CHAT_SYSTEM, temperature=0.3, model=CHAT_MODEL)
    r = r if isinstance(r, dict) else {}
    query = r.get("search")
    if isinstance(query, str) and query.strip() and not r.get("ask_back"):
        query = " ".join(query.split())[:200]
        acts.append({"op": "searched the web", "title": query})
        hits = web_search(query) if SEARCH_URL else None
        if hits:
            found = "\n".join("[#%d] %s%s\n%s" % (i + 1, h["title"], " (%s)" % h["site"] if h["site"] else "", h["text"])
                              for i, h in enumerate(hits))
            r = llm("%s\n\nWeb search results for \"%s\", found just now:\n%s\n\nAnswer from these results and name the "
                    "source site briefly. If they do not answer it, say so. search must be null now."
                    % (base, query, found), max_tokens=tokens, system=CHAT_SYSTEM, temperature=0.3, model=CHAT_MODEL)
            r = r if isinstance(r, dict) else {}
        else:
            if not SEARCH_URL:
                log("chat: the model wanted a web search (%s), but VOICETODO_SEARCH_URL is not set" % query)
            r = {"answer": "Актуальные данные я сейчас проверить не могу." if ru
                 else "Aktuelle Daten kann ich gerade nicht nachsehen."}
    answer = (r.get("answer") or "").strip() if isinstance(r.get("answer"), str) else ""
    if not answer:
        answer = "Не знаю, что ответить." if ru else "Darauf habe ich keine Antwort."
    log("chat answer%s: %s" % (" (asks back)" if r.get("ask_back") else "", answer[:200]))
    return {"intent": "chat", "lang": lang, "speech": answer, "ask_back": bool(r.get("ask_back"))}


HA_ENTITIES_FILE = os.path.join(DATA, "ha-entities.txt")
WEATHER_ATTRS = ("temperature", "apparent_temperature", "humidity", "wind_speed", "cloud_coverage")


def ha_request(path, body=None, timeout=10):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = Request(HA_URL + path, data=data, method="POST" if data is not None else "GET",
                  headers={"Authorization": "Bearer " + HA_TOKEN, "Content-Type": "application/json"})
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def ha_allowed():
    """Entity ids the assistant may read: DATA/ha-entities.txt, one per line, # = comment.
    Read on every question — an edit needs no restart."""
    try:
        with open(HA_ENTITIES_FILE, encoding="utf-8") as f:
            return {l.split("#")[0].strip() for l in f if l.split("#")[0].strip()}
    except OSError:
        return set()


def _age(iso):
    try:
        t = datetime.datetime.fromisoformat(iso)
        m = int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() // 60)
    except (TypeError, ValueError):
        return "age unknown"
    return "just now" if m < 2 else "%d min ago" % m if m < 120 else "%d h ago" % (m // 60)


def home_readings():
    """Current states of the allowed entities as prompt lines — state and unit only (weather:
    a few plain weather attributes), never other attributes (the car tracker's coordinates)."""
    allowed = ha_allowed()
    lines, weather = [], []
    for st in ha_request("/api/states"):
        eid = st.get("entity_id") or ""
        if eid not in allowed:
            continue
        a = st.get("attributes") or {}
        unit = a.get("unit_of_measurement") or ""
        extra = ""
        if eid.startswith("weather."):
            weather.append(eid)
            extra = ", ".join("%s %s" % (k, a[k]) for k in WEATHER_ATTRS if a.get(k) is not None)
            extra = " (%s)" % extra if extra else ""
        lines.append("%s: %s%s%s — updated %s" % (a.get("friendly_name") or eid, st.get("state"),
                                                  " " + unit if unit else "", extra, _age(st.get("last_updated"))))
    for eid in weather[:1]:
        # the one service call allowed: a response-only forecast, changes nothing
        for kind, n in (("hourly", 12), ("daily", 4)):
            try:
                d = ha_request("/api/services/weather/get_forecasts?return_response",
                               {"entity_id": eid, "type": kind}, timeout=10)
                fc = (((d.get("service_response") or {}).get(eid) or {}).get("forecast") or [])[:n]
            except (URLError, socket.timeout, ConnectionError, ValueError) as e:
                log("home: %s forecast failed (%s)" % (kind, getattr(e, "reason", e)))
                continue
            for f in fc:
                lines.append("Forecast %s %s: %s, %s°%s%s" % (
                    kind, (f.get("datetime") or "")[:16].replace("T", " "), f.get("condition"), f.get("temperature"),
                    " / low %s°" % f["templow"] if f.get("templow") is not None else "",
                    ", rain %s mm" % f["precipitation"] if f.get("precipitation") else ""))
    return lines


def answer_home(question, lang, c):
    ru = lang == "ru"
    if not (HA_URL and HA_TOKEN):
        return {"intent": "home", "lang": lang, "speech": "Данные дома пока не подключены." if ru
                else "Die Daten aus dem Haus sind noch nicht angebunden."}
    try:
        lines = home_readings()
    except (URLError, socket.timeout, ConnectionError, ValueError) as e:
        log("home: Home Assistant not reachable (%s)" % getattr(e, "reason", e))
        return {"intent": "home", "lang": lang, "speech": "Дом сейчас не отвечает." if ru
                else "Das Haus antwortet gerade nicht."}
    if not lines:
        log("home: no readable entities (%s empty?)" % HA_ENTITIES_FILE)
        return {"intent": "home", "lang": lang, "speech": "Мне пока не открыты данные дома." if ru
                else "Ich darf noch keine Daten aus dem Haus lesen."}
    user = "%s\nLanguage: %s\n%s\n\nCurrent readings:\n%s\n\nQuestion: %s" % (
        now_line().split("\n")[0], lang, conv_text(c), "\n".join(lines), question)
    r = llm(user, max_tokens=600, system=HOME_SYSTEM, temperature=0.2)
    r = r if isinstance(r, dict) else {}
    answer = (r.get("answer") or "").strip() if isinstance(r.get("answer"), str) else ""
    if not answer:
        answer = "Не нашла это в данных дома." if ru else "Das finde ich in den Daten aus dem Haus nicht."
    log("home answer (%d readings): %s" % (len(lines), answer[:200]))
    return {"intent": "home", "lang": lang, "speech": answer, "ask_back": bool(r.get("ask_back"))}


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
                r["text"] = r["speech"]
                try:
                    r["speech"] = pronounce(r["speech"], r.get("lang") or "ru")
                except Exception as e:
                    log("pronunciation skipped: %s" % e)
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
            # only the living-room listener sends its speakers' volume: it can apply a new one
            vol = b.get("volume")
            vol = int(vol) if isinstance(vol, (int, float)) and 0 <= vol <= 100 else None
            follow = b.get("follow") is True        # heard without the wake word, right after an answer
            return self.run(lambda: do_command(text, source, mode, volume=vol, follow=follow))
        if path == "/api/undo":
            return self.run(lambda: do_command(text or "undo", source, "command", forced={"intent": "undo"}))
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
    _pron_load()
    conv_load()
    log("starting: list %r, bridge %s, model %s, port %d" % (LIST, BRIDGE, AI_MODEL, PORT))
    threading.Thread(target=scanner, name="scanner", daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    srv.serve_forever()


if __name__ == "__main__":
    main()
