# Connecting clients & services

How to point apps at this server, what the endpoints look like, and ready-to-paste
configs for the common clients (Home Assistant, Open WebUI, paperless-ngx, the
OpenAI/Anthropic SDKs, embeddings/RAG). For *what the server is* and *how to
install/operate it*, see [README.md](README.md).

> Replace `mac.home.arpa` with your Mac's hostname or LAN IP if different.
> The gateway listens on **all interfaces**, so any host on your LAN can reach it.

---

## The one address apps use

Everything goes through the **LiteLLM gateway**:

```
http://mac.home.arpa:11434
```

Apps only ever see **stable aliases**, never the underlying model id. The model
behind an alias can be swapped (`llm-models`) without the app noticing.

| Alias  | What it is                       | Endpoint(s)                       | Backed by                     |
|--------|----------------------------------|-----------------------------------|-------------------------------|
| `main` | The big always-on model (chat **+ images**), reasons by default | `/v1/chat/completions`, `/v1/completions`, `/v1/messages` | unified oMLX main (always on; context capped by `OMLX_MAX_CONTEXT_WINDOW`, default 64K) |
| `main-fast` | Exactly `main` but **thinking OFF** — fast, non-reasoning chat / tool use / web / cron / email | same as `main` | **same loaded model**, thinking-off |
| `embed` | Dense text **embeddings** for RAG (1024-dim, multilingual) | `/v1/embeddings` | BAAI/bge-m3, served by the SAME oMLX process as `main` |
| `rerank` | Cross-encoder **reranker** (scores docs against a query) | `/v1/rerank`, `/rerank` | BAAI/bge-reranker-v2-m3, served by the SAME oMLX process as `main` |
| `image` | Text-to-**image** generation (opt-in `INSTALL_IMAGES`) | `/v1/images/generations` | FLUX via mflux, on-demand backend (public :5005) — see "Images service" below |
| `stt` | **Speech-to-text** (opt-in `INSTALL_VOICE`) | `/v1/audio/transcriptions` | FluidAudio/Parakeet on the ANE, on-demand (public :5006) |
| `tts` | **Text-to-speech** (opt-in `INSTALL_VOICE`) | `/v1/audio/speech` | macOS `say`, on-demand (public :5007); pass a `voice` field |

The gateway always exposes `main`, `main-fast`, `embed`, `rerank`; `image` (when
`INSTALL_IMAGES=1`) and `stt`/`tts` (when `INSTALL_VOICE=1`) are added on top. For
image *understanding*, send `image_url` straight to `main`/`main-fast` (both
multimodal) — the `image` alias is for image *generation*. `main` and `main-fast` point at the **one** big loaded model (they
differ only in DEFAULT thinking, so picking one does **not** load a second model).
`main`/`main-fast` share Gemma's reference sampling (**temperature 1.0 / top_p 0.95 /
top_k 64**); temp+top_p come from the catalog, `top_k` from `GEMMA_TOP_K` (via `extra_body`, since
top_k is not a native OpenAI param). Clients may override any of these per request.
Toggle `main-fast` with `PRESET_ALIASES`.

**Thinking/reasoning:** `main` reasons by default (a reasoning model thinks; clients
can send `enable_thinking:false` to turn it off). **`main-fast` always runs without
thinking** (suppressed at the gateway) — so `main-fast` is the fast/clean chat & tool path.

**Forced tool calls belong on `main-fast`.** With `tool_choice: "required"` (or a named
function) `main-fast` returned a tool call in 10 of 10 tries, `main` only in 8–9 of 12:
after thinking, Gemma sometimes writes the call as plain text (`set_tags(tags=[…])`)
instead of a real tool call. Clients that cannot work without one — paperless-ngx AI
suggestions, agents with `tool_required` — should use `main-fast`.

**Images:** the unified oMLX `main` is multimodal — send `image_url` straight to
`main` (or `main-fast`). Document OCR is handled by the separate **paperless-ocr** service
(Apple Vision, see below), not a gateway alias.

### Authentication

LiteLLM does **not** enforce a master key here — **any** non-empty API key is
accepted (e.g. `sk-local`). Apps usually require *some* value in the key field;
put anything there.

This is a deliberate choice for a gateway that is only reachable on the home LAN:
everyone on that network can use the models. Newer LiteLLM versions refuse to start
without a master key, so `setup.sh` states the choice explicitly in the generated config
(`general_settings.dangerously_permit_weak_or_unset_master_key: true`). Do not expose
port 11434 to the internet in this state.

### Endpoint reference

| Method & path                     | Use with model | Purpose                                  |
|-----------------------------------|----------------|------------------------------------------|
| `GET  /v1/models`                 | —              | List available aliases                   |
| `POST /v1/chat/completions`       | `main`, `main-fast` | Chat (OpenAI). `stream: true`; `image_url` input for `main`/`main-fast` |
| `POST /v1/completions`            | `main`         | Legacy text completion                   |
| `POST /v1/messages`               | `main`         | **Anthropic** Messages API               |
| `POST /v1/embeddings`             | `embed`        | Dense embeddings (OpenAI embeddings API) |
| `POST /v1/rerank` (or `/rerank`)  | `rerank`       | Rerank documents against a query         |

### Quick smoke tests

```bash
# list aliases
curl -s http://mac.home.arpa:11434/v1/models -H "Authorization: Bearer sk-local"

# chat
curl -s http://mac.home.arpa:11434/v1/chat/completions \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"model":"main","messages":[{"role":"user","content":"Say hi"}]}'

# image Q&A — the unified main is multimodal (put the image BEFORE the text)
curl -s http://mac.home.arpa:11434/v1/chat/completions \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"model":"main","messages":[{"role":"user","content":[
        {"type":"image_url","image_url":{"url":"data:image/png;base64,..."}},
        {"type":"text","text":"What is in this image?"}]}]}'

# embeddings — BGE-M3 dense vectors (1024-dim) for RAG (served by the same oMLX process as main)
curl -s http://mac.home.arpa:11434/v1/embeddings \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"model":"embed","input":["hallo welt","the quick brown fox"]}'

# rerank — score documents against a query, return the top matches
curl -s http://mac.home.arpa:11434/v1/rerank \
  -H "Authorization: Bearer sk-local" -H "Content-Type: application/json" \
  -d '{"model":"rerank","query":"Wie ist das Wetter?",
       "documents":["Es regnet heute.","Die Katze schläft.","Morgen wird es sonnig."],
       "top_n":2}'
```

---

## Web dashboard (browser + JSON API)

Management (not inference) lives on its own port — **`http://mac.home.arpa:8090`**:
browser control of models / services / settings / logs / telemetry (see the
README's "Web dashboard" section). Unlike the LiteLLM gateway it **is**
token-protected: log in with `DASHBOARD_TOKEN` from
`/usr/local/etc/macstudio.conf`, or script against the JSON API with a Bearer
header:

```bash
TOKEN=…   # sudo sed -n "s/^DASHBOARD_TOKEN=//p" /usr/local/etc/macstudio.conf | tr -d "'"
curl -s -H "Authorization: Bearer $TOKEN" http://mac.home.arpa:8090/api/status      # daemons + memory + active models
curl -s -H "Authorization: Bearer $TOKEN" http://mac.home.arpa:8090/api/telemetry   # power/thermal/RAM history
curl -s -H "Authorization: Bearer $TOKEN" -X POST http://mac.home.arpa:8090/api/models/select \
  -H "Content-Type: application/json" -d '{"slot":"main","id":"gemma4-26b-qat"}'  # returns {"job_id":…}
```

---

## Remote desktop (VNC + browser) — `INSTALL_REMOTE` / `INSTALL_NOVNC`

The Mac is headless, but sometimes you need the **graphical desktop** — a GUI app,
System Settings, a login prompt. `INSTALL_REMOTE` (default **on**) turns on macOS'
built-in **Screen Sharing** (VNC on `:5900`); `INSTALL_NOVNC` (default **on**) adds a
tiny browser bridge so you don't even need a client. Both use the **same password**,
auto-generated once into `VNC_PASSWORD` in `/usr/local/etc/macstudio.conf`
(plaintext, LAN-only — like `DASHBOARD_TOKEN`/`MQTT_PASS`). Read it with:

```bash
sudo sed -n "s/^VNC_PASSWORD=//p" /usr/local/etc/macstudio.conf | tr -d "'"
```

> **Use `:5901`, not `:5900`, for password-only login.** macOS' Screen Sharing on `:5900`
> offers its own Apple/ARD account authentication (real macOS username + password) *before*
> plain VNC-password auth, and most clients (including the browser) pick whichever the
> server prefers — so connecting straight to `:5900` gets you a macOS username/password
> prompt instead of the shared `VNC_PASSWORD`, and noVNC crashes outright (Apple's auth needs
> WebCrypto, which browsers only expose over HTTPS/localhost, not plain LAN HTTP). A tiny
> proxy, `com.local.vncfilter` on **`VNC_FILTER_PORT`** (default **5901**), sits in front of
> `:5900` and strips that offer down to VNC-password auth only. Both entry points below
> already go through it.

**From Windows (VNC client):** install RealVNC Viewer or TightVNC Viewer, connect to
**`mac.home.arpa:5901`** (`VNC_FILTER_PORT` — **not** `:5900`), enter the `VNC_PASSWORD`
only (no username field, or leave it blank).

**From a browser (no client):** open **`http://mac.home.arpa:6080/vnc.html`**
(`NOVNC_PORT`, default 6080) → **Connect** → enter the `VNC_PASSWORD`. This is
[noVNC](https://novnc.com) served by `websockify` (~30 MB, always-on) bridging through
`com.local.vncfilter` to `:5900`; `screensharingd` itself only spawns while a session is
open, so the RAM cost is negligible and never touches the model budget.

**RAM:** websockify ~30 MB idle; Screen Sharing ~0 idle (on-demand). It does **not**
count against the "one big model" / 30 GB-wired budget.

**Headless notes:**
- **Resolution:** attach an **HDMI dummy plug** (or a real monitor) so macOS renders a
  usable framebuffer — a fully displayless Mac defaults to a tiny resolution over VNC.
- **Login window vs desktop:** without auto-login, VNC shows the **login window** after a
  reboot; log in over VNC to reach the desktop. To land straight on the desktop, enable
  auto-login manually (System Settings → Users & Groups → *Automatically log in as* — note
  it stores the login password locally).
- **FileVault:** Screen Sharing only starts **after** boot reaches the macOS login window,
  so with FileVault on you can't do the pre-boot disk unlock over VNC — unlock it locally
  (or keep FileVault off on a headless LAN server) so it can boot to the login window.
- **Turning it off:** toggling `INSTALL_REMOTE=0` stops the noVNC bridge but does **not**
  disable macOS Screen Sharing (one-way, like the SMB share). Turn it off in
  System Settings → General → Sharing → Screen Sharing, or run
  `sudo /System/Library/CoreServices/RemoteManagement/ARDAgent.app/Contents/Resources/kickstart -deactivate -configure -access -off`.

---

## Mac Studio in Home Assistant (MQTT)

Besides serving LLMs, the Mac can publish its **runtime telemetry** to your MQTT
broker and appear in Home Assistant as a device — power draw, GPU load,
thermal/memory pressure, RAM/disk, the active model, update status — plus a
**`select` to switch the main model from HA with one click**. This is separate
from the LLM gateway above; it's the `com.local.mqtt.bridge` daemon (stdlib
Python, speaks MQTT 3.1.1 directly — no add-on needed on the Mac).

**Turn it on:** `sudo bash setup.sh` → *Select services* → toggle `INSTALL_MQTT`
on, then *Change settings* (menu 4) to set at least `MQTT_HOST` (and
`MQTT_USER`/`MQTT_PASS` if your broker needs auth), then apply. Or set the keys
directly in `/usr/local/etc/macstudio.conf` and run `sudo bash setup.sh --apply`.

| Key | Default | Meaning |
|-----|---------|---------|
| `INSTALL_MQTT` | `0` | Run the bridge |
| `MQTT_HOST` | `mqtt.home.arpa` | Broker host/IP (empty = bridge idles) |
| `MQTT_PORT` | `1883` | Broker port (plain TCP) |
| `MQTT_USER` / `MQTT_PASS` | empty | Broker credentials (stored plaintext in the 644 conf — use a dedicated low-privilege broker user) |
| `MQTT_TOPIC_PREFIX` | `macstudio` | Base topic |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | Must match HA's MQTT integration discovery prefix |
| `MQTT_PUBLISH_INTERVAL_SEC` | `10` | Telemetry cadence (version/update checks run every 6 h) |

With HA's **MQTT integration** enabled and pointed at the same broker, a device
**"Mac Studio"** appears automatically (autodiscovery) with sensors, binary
sensors and a **Main Model** select. No YAML required.

### Topics

| Topic | Dir | Retained | Payload |
|-------|-----|----------|---------|
| `macstudio/availability` | pub (LWT) | yes | `online` / `offline` |
| `macstudio/silicon/availability` | pub | yes | health of the powermetrics scrape (gates the power sensors) |
| `macstudio/state` | pub | yes | JSON snapshot: `total_power_w` (whole system, SMC), `package_power_w`, `cpu_power_w`, `gpu_power_w`, `ane_power_w`, `cpu_temp_c`, `gpu_temp_c`, `gpu_util_pct`, `thermal_pressure`, `memory_pressure`, `ram_free_mb`, `wired_limit_mb`, `gpu_mem_used_mb`, `gpu_mem_free_mb`, `swap_used_mb`, `disk_free_gb`, `boot_time`, `reboot_pending`, `active_model`, `text_engine`, `text_backend_running`, `litellm_up` |
| `macstudio/updates` | pub | yes | JSON: `updates_available`, `macos_version`, `omlx`/`litellm` (installed+latest — `omlx` compares against its latest GitHub tag, not PyPI), `brew_outdated`, `last_autoupdate_run` |
| `macstudio/model/state` | pub | yes | catalog id of the active main model |
| `macstudio/model/status` | pub | yes | `ready` / `loading <id>` / `error: <msg>` |
| `macstudio/model/set` | **sub** | no | publish a catalog id here to switch the main model |

`thermal_pressure`/`memory_pressure` are strings (`Nominal`/`Fair`/…,
`Normal`/`Warn`/`Critical`). The power/temperature/GPU/thermal sensors have a
second availability bound to `macstudio/silicon/availability`, so if the
Prometheus exporters are off (`INSTALL_EXPORTERS=0`) those sensors show
*unavailable* while everything else keeps working.

The silicon numbers come from **macmon** (IOReport/SMC): `total_power_w` is the
whole-system draw (what macmon's TUI shows as *Total*), `package_power_w` only
the CPU+GPU+ANE compute rails, and `gpu_util_pct` is real utilization. Values
are averaged over `SILICON_SAMPLE_INTERVAL_MS` (default 10 s, matched to the
publish cadence). Without macmon the exporter falls back to `powermetrics` —
then `total_power_w`/`cpu_temp_c`/`gpu_temp_c` stay `null`.

`gpu_mem_used_mb` is what the GPU allocator currently holds (IORegistry
"Alloc system memory" — MLX model weights + KV cache; GPU-wired memory is
accounted separately from normal wired pages), and `gpu_mem_free_mb` =
`iogpu.wired_limit_mb` − used: the headroom left for a bigger model or longer
context. `swap_used_mb` comes from `vm.swapusage`. All three are read locally
by the bridge, so they work even with the exporters off.

### Switching the model from HA

The **Main Model** select lists every downloaded, non-broken `role=text` model
in the catalog. Picking one publishes the id to `macstudio/model/set`; the bridge
runs `setup.sh --set-model main <id>` (same validation as the TUI), restarts the
text backend (~30–60 s, no hot-swap), and reports progress on
`macstudio/model/status` (`loading <id>` → `ready`). A second request during a
switch is rejected. Switching is also available as a plain CLI:
`sudo bash setup.sh --set-model main <id>`.

### Smoke tests

```bash
# Watch everything the Mac publishes:
mosquitto_sub -h mqtt.home.arpa -u <user> -P <pass> -t 'macstudio/#' -v

# See the retained HA discovery messages:
mosquitto_sub -h mqtt.home.arpa -u <user> -P <pass> -t 'homeassistant/+/macstudio/+/config' -v

# Switch the main model (id from `llm-models`):
mosquitto_pub -h mqtt.home.arpa -u <user> -P <pass> -t macstudio/model/set -m gemma4-26b-qat
```

An ESP32 (e.g. ESPHome) can subscribe to the same `macstudio/state` topic to drive
a local display — the JSON keys above are the contract.

---

## Beszel monitoring agent (`INSTALL_BESZEL`)

Puts the Mac into your [Beszel](https://beszel.dev) hub (CPU, RAM, disk, network,
temperatures). The agent is the vendor's brew formula, but it runs as a **root
LaunchDaemon** (`com.local.beszel.agent`), not via `brew services`: `brew services`
registers a LaunchAgent, which only runs while `mac` is logged in — and after a
reboot nobody is. Not via Docker either: on macOS the agent would only see the VM.

The agent connects **out** to the hub, so no firewall change is needed.

**Turn it on** (on the Mac, one line each):

```bash
cd ~/macstudio-llm && git pull                                       # get the latest repo
sudo bash setup.sh --set-config BESZEL_HUB_URL 'http://vm.home.arpa:8090'   # where the hub runs
sudo bash setup.sh --set-config BESZEL_KEY 'ssh-ed25519 AAAA…'       # hub's public key ("Add system" dialog)
sudo bash setup.sh --set-config BESZEL_TOKEN '<universal token>'      # hub → Settings → Tokens & Fingerprints
sudo bash setup.sh --set-config INSTALL_BESZEL 1                     # enable the service
sudo bash setup.sh --apply                                           # install brew formula + start daemon
```

The Mac shows up in the hub by itself a few seconds later. On first contact the hub
binds the system to a fingerprint the agent stores in `/var/macstudio/beszel` — after
that you can disable the universal token in the hub without breaking this agent.

| Key | Default | Meaning |
|---|---|---|
| `INSTALL_BESZEL` | `0` | Run the agent |
| `BESZEL_HUB_URL` | _(empty)_ | Hub URL |
| `BESZEL_KEY` | _(empty)_ | Hub public key (quote it — it has a space) |
| `BESZEL_TOKEN` | _(empty)_ | Universal/system token (plaintext in the 644 conf, LAN-only) |
| `BESZEL_LISTEN` | `45876` | Agent listen port (hub SSH fallback) |
| `BESZEL_GPU_COLLECTOR` | `macmon` | Apple-Silicon GPU usage/power/temp source (`macmon` or `powermetrics`, empty = off). Beszel has no ANE metric — that stays in the silicon exporter / Home Assistant |

**Check it:**

```bash
llm-status | grep beszel        # daemon running, has a PID
llm-logs beszel-agent           # wrong key/token/URL shows up here
sudo llm-restart beszel         # restart after changing a BESZEL_* key
```

The weekly autoupdate upgrades the formula (`brew upgrade`) and restarts the agent.

---

## Meeting recorder (`INSTALL_MEETINGS`)

Plug a USB microphone into the Mac (tested: Seeed **ReSpeaker 4 Mic Array**, class-
compliant, no driver) and every meeting in the room is recorded and transcribed — also
the remote side of a Teams call, as long as it plays through a loudspeaker in the room.
Open **`http://mac.home.arpa:8765/`**:

Left the transcript, right the meeting's options, your goals/notes and the AI summary
(each scrolls on its own).

- **Live text:** a quick draft every 10 s (grey), replaced about every minute by a
  refined block that ends in a pause (transcribed in one piece — no words cut). The
  refined blocks are the meeting's text.
- **AI corrections** (local LLM, `main-fast`): misheard words are fixed — **highlighted**,
  hover shows what was heard. The AI first works out the current **topic** (shown as
  dividers) and judges terms by it and by your notes.
- **Listen back:** click a line's time to hear exactly that passage.
- **Edit meeting** (side panel → "✎ Edit meeting"): ✎ at the end of a line edits it (your
  changes in green, they win over the AI); per block **Delete / Restore**, **Cut from
  here** (removes the rest, "Undo cut") and **Split from here** (the rest becomes a new
  meeting with its audio, text, speakers and corrections — for two meetings recorded as
  one). Deleted text is struck through in edit mode and left out of downloads, summary
  and search; everything is reversible.
- **Another language in the middle:** a block that comes back garbled (e.g. Russian under
  `EN`) is automatically transcribed again with language detection. Per block, **⟳** (on
  hover) transcribes it again in a language you pick.
- **Search** all meetings from the box above the meeting list: the list becomes a filter —
  only meetings with hits, the hits grouped underneath (exact words first, then ≈ related
  by meaning via the vector index). A hit opens the meeting at that line. The list's
  border can be dragged.
- **Ask about this meeting** (side panel): a chat with follow-ups, answered only from the
  transcript, with time links; "not discussed" when it isn't there. **✦ Ask all meetings**
  does the same across every meeting (passages found by `embed` + `rerank`).
- **Titles:** the AI names each finished meeting; ✎ renames it.
- **Jump:** click a topic or a goal's time in the summary to scroll the transcript there.
- **Speakers:** "Speaker 1, 2, …" — FluidAudio's diarization over the whole meeting,
  re-run every minute and once more at the end (separates voices, not seats, so the
  loudspeaker's remote participants are separated too). A voice keeps its number for
  the whole meeting. A line two people spoke is split at the sentence where the speaker
  changes (word timestamps from the stt); very short pieces the diarizer skips get the
  nearest speaker. **Click a speaker label to name it** — the name applies to the
  whole meeting and its downloads, and the voice goes into a small local library
  (`voices.json`): in later meetings a matching voice is named automatically, shown
  with a `?` (click to confirm or correct).
- **Your goals & questions** (one per line) and **notes**, per meeting — or prepared under
  **Next meeting** before it starts. The AI summary (every 5 min, English) checks each
  goal/question: ✓ discussed · ◐ partly · ○ open, with what was said and when; it also
  lists the topics, decisions, open questions and action items.
- **Translation only on request** (`MEETINGS_TRANSLATE`, e.g. `ru`): hover a speaker block
  and click its language button — the translation opens in a small window; "Translate
  whole meeting" does the rest. The summary's language tab translates just the English
  summary (seconds), not the meeting. Nothing is translated live.
- **End of a meeting:** after 10 min without speech, when the mic is unplugged, or with
  **End meeting**. Speakers are recomputed over the whole meeting, the summary is final,
  and **Text / SRT / Summary / Audio** downloads appear. Silence is never stored.
  **Re-transcribe** a finished meeting in another language (e.g. German) from the panel.
- **Upload a recording** (iPhone voice memo, m4a, mp3, wav, …) in the meeting list: it
  goes through the same pipeline and becomes a normal meeting (time = the file's date).
- **Pause / Resume** and the language (`EN`, `DE`, `RU`, `Auto`) are on the page. Mixed
  German/English: choose `Auto` (Parakeet detects the language per sentence).

Everything runs on the Mac: speech-to-text is the `stt` backend (Parakeet, Neural
Engine), speaker labels are FluidAudio (Neural Engine), the AI is the local gateway —
nothing leaves the LAN. The AI prompts are built append-only (one growing conversation
per meeting for corrections; summary = fixed instructions → transcript → notes), so
oMLX's KV/SSD prefix cache reuses earlier calls (`llm-logs meetings` shows `cached`).
The page has **no login** (like the gateway): keep it inside the LAN.

**Turn it on** (on the Mac, one line each):

```bash
cd ~/macstudio-llm && git pull                        # get the latest repo
sudo bash setup.sh --set-config INSTALL_VOICE 1       # the stt backend it transcribes with
sudo bash setup.sh --set-config INSTALL_MEETINGS 1    # enable the recorder
sudo bash setup.sh --apply                            # builds MeetingRecorder.app + the speaker tool, starts both halves
```

**One-time, on the Mac screen:** the first `--apply` makes macOS ask *"MeetingRecorder
would like to access the microphone"*. Connect with VNC (`mac.home.arpa:5901`, or
`http://mac.home.arpa:6080/vnc.html`) and click **Allow**. If you missed it: System
Settings → Privacy & Security → Microphone → turn on **MeetingRecorder**. The page shows
"No microphone permission" until then.

Why VNC: macOS gives the microphone only to an app in a logged-in desktop session —
never to anything started over SSH or as a background daemon (it refuses silently). So
the recording half (`com.local.meetings.capture`) runs in the auto-login session of
`MEETINGS_SESSION_USER` (default `colima-svc`, the account Colima already uses).

| Key | Default | Meaning |
|---|---|---|
| `INSTALL_MEETINGS` | `0` | Run the recorder (needs `INSTALL_VOICE=1`) |
| `MEETINGS_PORT` | `8765` | Web page + API |
| `MEETINGS_DEVICE` | `ReSpeaker` | Part of the mic's name (`ffmpeg -f avfoundation -list_devices true -i ''`) |
| `MEETINGS_LANGUAGE` | `auto` | Default language: `auto` (detected per chunk), or `en`, `de`, `ru`, … (Parakeet's 25) to force one |
| `MEETINGS_CHUNK_SEC` | `10` | Draft delay in seconds |
| `MEETINGS_REFINE_SEC` | `60` | Refine the draft every N seconds of speech (0 = drafts only) |
| `MEETINGS_GAP_MIN` | `10` | Minutes of silence that end a meeting |
| `MEETINGS_FINAL_PASS` | `0` | Transcribe the whole meeting once more at the end (replaces the block text — corrections are redone) |
| `MEETINGS_SPEAKERS` | `1` | Speaker labels (builds `fluidaudiocli` once, a few minutes) |
| `MEETINGS_AI` | `1` | AI corrections, topics, summary, goal check (needs `INSTALL_MLX`) |
| `MEETINGS_AI_MODEL` | `main-fast` | Gateway alias it uses |
| `MEETINGS_AI_CONTEXT` | _(empty)_ | What the meetings are about, one phrase — steers corrections and summaries |
| `MEETINGS_TRANSLATE` | _(empty)_ | Language for on-request translation (e.g. `ru`); empty = none |
| `MEETINGS_SUMMARY_MIN` | `5` | Minutes between live summary updates |
| `MEETINGS_AUDIO_RETENTION_DAYS` | `30` | Delete meeting audio after N days; transcripts stay (0 = keep) |
| `MEETINGS_KEEP_STEREO` | `1` | Calls from the capture apps also keep both channels (`stereo.flac`) for tuning the echo handling; set `0` once it is reliable |
| `MEETINGS_DATA_DIR` | `/Users/Shared/meetings` | `sessions/<date_time>/` = one meeting: `transcript.txt/.srt`, `audio.flac` |
| `MEETINGS_SESSION_USER` | `colima-svc` | Auto-login account whose session holds the mic permission |

**API** (JSON, same port) — e.g. for a live caption/translation page:

| Call | Returns |
|---|---|
| `GET /api/status` | recording state, current meeting, language, backlog |
| `GET /api/sessions` | meetings, newest first |
| `GET /api/session/<id>` | one meeting: `segments` = `{i, k, wall, start, end, text, parts, edited, tr, topic, draft, label, speaker, auto}` (`parts` = changes with the original — AI's, or the user's when `edited`; `k` = key for edits; `label` = "Speaker N", `speaker` = its name if set), plus `summary`, `memo`, `agenda` |
| `GET /api/search?q=…` | hits in all meetings: `{session, started, wall, speaker, text, tr}` |
| `POST /api/session/<id>/edit` `{"k":"…","text":"…"}` | your own text for a line (empty = undo) |
| `POST /api/session/<id>/lines` `{"keys":[…],"deleted":true}` · `/cut` `{"k":"…"}` or `{"undo":true}` · `/split` `{"k":"…"}` → `{"id"}` | delete/restore, cut, split (finished meetings) |
| `POST /api/session/<id>/reblock` `{"from":i,"to":i,"language":"ru"}` | transcribe those lines again in another language |
| `GET /api/session/<id>/clip?start=&end=` | WAV of that stretch (audio seconds) |
| `POST /api/session/<id>/speaker` `{"label":"Speaker 2","name":"…"}` | name a speaker (empty name = reset) |
| `POST /api/session/<id>/notes` `{"memo":"…","agenda":"…"}` · `/api/next` (same body) | notes and goals of a meeting / of the next one |
| `POST /api/session/<id>/translate` `{"from":i,"to":i}` (empty = all) · `/summarize` `{"translate":true}` | translation / summary on request |
| `POST /api/session/<id>/retranscribe` `{"language":"de"}` · `/delete` | finished meetings |
| `POST /api/upload` (raw body, headers `X-Requested-With: meetings`, `X-Filename`, optional `X-File-Date` ms, `X-Language`) | import a recording → `{"id": …}` |
| `GET /api/live?since=<i>` | new live lines of all meetings after index `i` (`kind`: `draft` or `refined`; a `refined` line's `block` = the chunk range whose drafts it replaces) |
| `GET /files/<id>/transcript.txt` · `transcript.<lang>.txt` · `.srt` · `summary.md` · `audio.flac` | downloads |
| `POST /api/pause` `{"paused":true}` · `/api/language` `{"language":"de"}` · `/api/end` `{"session":"<id>"}` | controls (JSON body required) |
| `POST /api/ingest?source=<name>&start=<ms>` (WAV 16-bit 16 kHz, 1 or 2 channels: left = mic, right = call; header `X-Requested-With: meetings`) · `POST /api/ingest/end?source=<name>` | audio from a capture app; one meeting stream per source |
| `GET /api/downloads` · `GET /download/<file>` · `GET /download/install-mac.sh` | recorder apps (from `MEETINGS_DATA_DIR/downloads`) |

### Recording Teams calls on a PC or Mac (capture apps)

A tray app (Windows) / menu bar app (macOS 14.4+) records **the call audio and your own
microphone** while Teams is in a call — it starts when Teams opens the microphone and stops
~8 s after the call — and sends 10-s chunks to `/api/ingest` (kept on disk while the Mac
is unreachable). No USB mic needed. Each computer is its own source (its host name), so a
call and a room meeting can run at the same time. "Me" = the speaker who is loudest on the
mic channel — someone else in the room still gets their own speaker label.

- **Loudspeakers → echo cancelled.** If the call plays on loudspeakers, the mic hears the other
  side again (measured on a MacBook Air: 60–100 ms late and *louder* than the call channel). The
  server measures that echo per 10-s chunk from the two channels (delay up to 1 s, level) and
  subtracts it with WebRTC's echo canceller (built by `setup.sh`). Nothing is muted on your
  computer or in Teams — this only cleans the recording for the transcript. Your words *during*
  theirs are partly recovered (about half of them on real calls); headphones are still the best
  way to get all of them. If the canceller is missing, or echo is left in a chunk, the mic track
  is silenced there while the other side speaks. `llm-logs meetings` shows "loudspeaker echo … ms
  late — echo cancelled" / "no echo … (headphones?)".
- **Two tracks, transcribed apart.** A call is transcribed as two tracks — your microphone
  (without the echo) and the call audio — like call-centre "dual-channel" recordings: when
  both sides talk at once, both sentences stay complete, and every line knows its side
  (mic → "Me", unless the diarization finds a second voice that lives only on the mic: someone
  in the room keeps their own label; call → the other participants, never "Me"). Stored as
  `tracks.flac` (left = mic after the gate, right = call) for re-transcribing; `audio.flac`
  stays the mono mix for listening. Older meetings and the room microphone are unchanged.
- **Device switches during a call** (AirPods/headset plugged in or out, default device changed):
  both apps (1.1.0+) start the microphone again on the current device; until then the wall clock
  fills the gap with silence, so the call audio keeps flowing (the mic is the apps' clock).
  The Mac app also rebuilds its system-audio tap when the output device changes.
- **Call end with a grace period.** Teams opens the microphone already before/while joining, so
  the app may report a call end and a new call seconds later. The end takes effect after 90 s;
  a call that starts within them continues the same meeting. "End meeting" on the page is
  immediate.
- **Both channels kept** (`MEETINGS_KEEP_STEREO=1`, for now): `stereo.flac` (left = mic, right
  = call) next to `audio.flac`, to tune the echo gate and re-mix later. Not downloadable;
  removed with the meeting and by the audio retention.

The page's **⚙ button** (top right, next to "✦ Ask all" and "⇪ Upload") offers both:

- **Windows:** `MeetingRecorder-Setup-<version>.exe` — per user, no admin rights; asks for
  the server address; settings in `%APPDATA%\MeetingRecorder\config.json`, log in
  `%LOCALAPPDATA%\MeetingRecorder\log.txt`.
- **Mac:** in Terminal: `curl -fsSL http://mac.home.arpa:8765/download/install-mac.sh | bash`
  (installs `~/Applications/Meeting Recorder.app` and sets the address you used plus fallbacks —
  `mac.home.arpa` and the Mac Studio's Bonjour name `<name>.local`; curl sets no quarantine flag, so the
  ad-hoc signed app opens without Gatekeeper's block). On the first recording macOS asks
  for **Microphone** and **System Audio Recording** — allow both. Settings in
  `~/Library/Application Support/MeetingRecorder/config.json`, log next to it. A new build
  has a new ad-hoc signature, so macOS may ask again after an update.

**Build and publish** (both are built from `clients/`, then copied into the download dir):

```bash
# Mac app — on the Mac Studio (Command Line Tools are enough):
cd ~/macstudio-llm && git pull && bash clients/macos/build.sh /Users/Shared/meetings/downloads
# Windows installer — on a Windows PC with .NET 9 SDK + Inno Setup 6, then copy it over:
powershell -File clients\windows\build-installer.ps1
scp clients\windows\dist\MeetingRecorder-Setup-*.exe mac@mac.home.arpa:/Users/Shared/meetings/downloads/
```

**Vector index:** every meeting is cut into ~1-minute passages, embedded with the gateway's
`embed` alias and stored with the model id (`vectors.json` per meeting). Only changed
passages are embedded again (after AI corrections, edits, deletions, splits, renames); a
new `ALIAS_EMBED` rebuilds everything by itself; "Rebuild index" is on the ✦ page.

### MCP for agents on the LAN (`MEETINGS_MCP=1`)

`POST http://mac.home.arpa:8765/mcp` (MCP streamable HTTP, JSON responses), header
`Authorization: Bearer <MEETINGS_MCP_TOKEN>` (generated by `--apply`, in the conf). For
agents that plan work around the meetings — **never** transcripts or quotes:

| Tool | Returns |
|---|---|
| `list_meetings` `{since?, limit?}` | date, duration, title, topic titles |
| `meeting_brief` `{meeting_id}` | summary, topics, decisions, action items, open questions, goal check — people as roles |
| `project_overview` `{since?, limit?}` | decisions, action items and open questions across recent meetings |
| `ask` `{question, meeting_id?}` | an answer from the local model — aggregated, anonymised |

Privacy layers, in order: (1) questions about individuals' private, career or HR matters
are declined; (2) topics the AI classifies as (partly) personal are removed from all
material; (3) the local model answers with names → roles and private matters left out;
(4) an independent filter pass over every answer/brief; (5) a fixed redaction of every
known name (speaker names, voice library, names the AI found, `MEETINGS_MCP_REDACT`) plus
e-mail addresses and phone numbers. AI filters are not a guarantee — put names that must
never appear (patients, partners) into `MEETINGS_MCP_REDACT`. **The web page itself has no
login**: an agent on the LAN can still read `/api/…` directly until the page gets one.

Example client config (Claude Code, `.mcp.json`):

```json
{"mcpServers": {"meetings": {"type": "http", "url": "http://mac.home.arpa:8765/mcp",
  "headers": {"Authorization": "Bearer <MEETINGS_MCP_TOKEN>"}}}}
```

**Check it:**

```bash
llm-status | grep meetings      # server daemon running
llm-logs meetings               # transcription / meetings / speakers
llm-logs meetings-capture       # microphone side: permission, device, ffmpeg
sudo llm-restart meetings       # restart the server (recording keeps going)
```

---

## Home Assistant Voice Assistant (Wyoming)

Separate from the MQTT bridge above — this gives Home Assistant's **Assist** voice
pipeline on-device Speech-to-Text and Text-to-Speech, running on the Mac's Apple
Neural Engine. Requires `INSTALL_VOICE=1` (same flag as the Open WebUI STT/TTS setup
below — this reuses the same backend, just adds a second entry point for it).

Home Assistant speaks the [Wyoming protocol](https://www.home-assistant.io/integrations/wyoming/)
for local voice pipelines — a single TCP port that HA auto-discovers as *both* an STT
and a TTS provider. This is a **different protocol from Open WebUI's** (which uses
plain OpenAI-shaped HTTP) — it's served by the same `macos-speech-server` process
that backs the `stt` LiteLLM alias, just on a second port (`VOICE_WYOMING_PUBLIC_PORT`,
default `10300`, fronted by its own always-on proxy `com.local.voicewyoming.proxy`).

**Non-English languages (e.g. Russian) in the pipeline language picker:**
`macos-speech-server` advertises each provider's real languages over Wyoming
since upstream commit `2a03e7d` (2026-09-11, included in the pinned
`VOICE_REPO_REF`): the multilingual Parakeet ASR model (`VOICE_STT_MODEL`, default
`ultra`; `v3` reports the same) is reported with all 25 of its languages (incl. Russian and German), and every AVSpeechSynthesizer
TTS voice carries its real locale, so voices like Katya/Milena/Yuri show up
tagged `ru` and HA's pipeline language dropdown offers Russian. (Older upstream
builds hardcoded "en" for everything — this repo carried a local patch for that
from 2026-07 until the upstream fix landed; retired 2026-09-16.)

**Adding the integration in Home Assistant** (manual — no auto-discovery):

1. **Settings → Devices & Services → Add Integration**
2. Search for **Wyoming Protocol**
3. Host: the Mac's IP/hostname (`mac.home.arpa`); Port: `10300`
4. Home Assistant discovers both an STT and a TTS entity on that one connection

**Using it in a voice pipeline:** Settings → Voice assistants → **Add assistant**
(or edit an existing one):

1. **Language:** e.g. Russian (Parakeet v3 advertises 25 languages incl. Russian and German)
2. **Conversation agent:** pick one separately (this repo doesn't wire one up — HA's
   built-in "OpenAI Conversation" integration can point at `main-fast` via the same
   gateway if you want the Mac's LLM as the assistant's brain, but that's a separate,
   unconfigured step)
3. **Speech-to-text:** the `macos-speech-server` entity from the Wyoming integration
4. **Text-to-speech:** the `macos-speech-server` entity from the same integration;
   **Voice:** `Katya (Enhanced)` (or any installed voice tagged `ru`)

Test it from Settings → Voice assistants → ⋮ on the assistant → **Debug**, then assign
the assistant to your Assist satellites / the HA app's microphone button.

**Troubleshooting — "Wyoming doesn't answer" / the STT+TTS entities are unavailable:**
Host + port `10300` is all HA needs, so an outage is almost always the shared Mac
backend, not the HA configuration. Check in this order:

1. `llm-logs voicewyoming-proxy` — repeating `did not become healthy within 60s` and
   `launchctl kickstart returned 1: … Operation not permitted` means the backend is
   alive but wedged and the proxy could not restart it (fixed 2026-09-08: the proxy now
   escalates via `sudo -n`; an older install needs one `sudo bash setup.sh --apply`).
2. `sudo llm-restart voicestt` — restarts `com.local.voicestt.serve`; HA recovers within
   seconds (reload the Wyoming integration entry if the entities stay unavailable).
3. `llm-logs voicestt` — every connection must log both `Wyoming connection opened` and
   `Wyoming connection closed`. Only "opened" lines mean the fd-leak fix (upstream
   since `VOICE_REPO_REF` 211c5de; a local patch before that) isn't built in yet →
   `sudo bash setup.sh --apply` (rebuilds the Swift binary, then restarts the backend).

The same backend also serves Open WebUI's `stt` alias (:5006), so that fails at the same
time — one restart fixes both.

**TTS voice for Home Assistant** comes from `speech-server.yaml`'s
`tts.avspeech.default_voice`, which `ensure_voice_project()` sets to
`VOICE_TTS_DEFAULT_VOICE` (same voice as Open WebUI's `tts` alias, e.g.
`Katya (Enhanced)` — see the manual voice-install step below if not chosen yet).
Note this path goes through `macos-speech-server`'s own bundled AVSpeechSynthesizer
engine (not the `say`-based backend used for Open WebUI) — its one known quirk (a
small dropped silence between sentences when concatenating multi-sentence text) is
a non-issue here, since HA voice-assistant replies are almost always one short
sentence.

**Network note:** Home Assistant normally runs on a separate device — the Wyoming
port is fronted by an on-demand proxy that listens on all interfaces
(`0.0.0.0:10300`), same as every other public port in this stack, so it's reachable
from HA out of the box as long as both are on the same LAN.

---

## Open WebUI

**Settings → Connections → OpenAI API**:

- **API Base URL:** `http://mac.home.arpa:11434/v1`
- **API Key:** `sk-local`

The models `main` and `main-fast` appear in the model picker.
For chat use `main`, which may emit reasoning that Open WebUI renders as a foldable
"thinking" block; `main-fast` is thinking-off, so it returns clean output with no
thinking block (the fast non-reasoning chat path).
Embeddings (`embed`) and rerank (`rerank`) are served too, if you want Open WebUI's own
document RAG on them. For questions about your **paperless documents**, add the document
search as an MCP tool instead — see
[Document search over paperless-ngx](#document-search-over-paperless-ngx-install_docsearch).

### Speech-to-Text (STT) and Text-to-Speech (TTS)

Requires `INSTALL_VOICE=1` on the Mac (`sudo bash setup.sh` → menu 4, or edit
`/usr/local/etc/macstudio.conf`, then `sudo bash setup.sh --apply`). This adds the
`stt` and `tts` aliases on the same LiteLLM gateway used for chat — Speech-to-Text
via FluidAudio's Parakeet model (Apple Neural Engine) and Text-to-Speech via macOS's
own `say`/AVSpeechSynthesizer.

Since Open WebUI runs on a **separate machine**, this is a manual step on *that*
machine — `setup.sh` cannot reach it. In Open WebUI's **Admin Settings → Audio**, or
via environment variables:

- **Speech-to-Text:** Engine `OpenAI`, API Base URL `http://mac.home.arpa:11434/v1`,
  API Key `sk-local`, Model `stt`.
  ```
  AUDIO_STT_ENGINE=openai
  AUDIO_STT_OPENAI_API_BASE_URL=http://mac.home.arpa:11434/v1
  AUDIO_STT_OPENAI_API_KEY=sk-local
  AUDIO_STT_MODEL=stt
  ```
  The language is detected automatically. A client may send the optional `language`
  field to pin it — a two-letter code such as `de`, `ru` or `en` (or `auto`). Region
  codes such as `de-DE` are rejected with HTTP 400, so leave the field empty if the
  client can only send those.
- **Text-to-Speech:** Engine `OpenAI`, API Base URL `http://mac.home.arpa:11434/v1`,
  API Key `sk-local`, Model `tts`.
  ```
  AUDIO_TTS_ENGINE=openai
  AUDIO_TTS_OPENAI_API_BASE_URL=http://mac.home.arpa:11434/v1
  AUDIO_TTS_OPENAI_API_KEY=sk-local
  AUDIO_TTS_MODEL=tts
  AUDIO_TTS_VOICE=Katya (Enhanced)   # MUST be set to something — LiteLLM's audio_speech
                                      # routing requires a 'voice' field on every request
                                      # and 500s if it's entirely missing (a client that
                                      # sends an empty string is fine; one that omits the
                                      # key isn't). Match whatever VOICE_TTS_DEFAULT_VOICE
                                      # is set to on the Mac, or any voice already
                                      # installed there (e.g. plain 'Milena', no setup).
  ```

**One-time manual step on the Mac** for the best-sounding Russian voice: the default
(`VOICE_TTS_DEFAULT_VOICE="Katya (Enhanced)"`) is an Apple system voice that is **not**
installed on a fresh macOS and has **no headless/CLI install path** — Apple only
offers it through a GUI flow. On the Mac's desktop (directly, or via the noVNC remote
desktop — see [Remote desktop](#remote-desktop-vnc--browser--install_remote--install_novnc)):
System Settings → Accessibility → VoiceOver → **Open VoiceOver Utility…** → **Speech** → **Voices** → **+** → language Russian → download **Katya (Enhanced)** (and/or
**Yuri (Enhanced)**, **Milena (Enhanced)** as alternatives — all were A/B-tested
2026-07, Katya (Enhanced) sounded best). Until that's done, `tts` still works with
whatever voice is already installed (e.g. plain `Milena`) — just set
`VOICE_TTS_DEFAULT_VOICE` to a voice `say -v '<name>' ...` can already speak, or pass
`voice` explicitly per request.

The first real request after either backend wakes may take a few seconds longer than
usual while the on-demand proxy starts it.

---

## paperless-ngx — native AI features (v3.0+)

**paperless-ngx v3.0.0** (2026-07-22) added AI features natively, so the third-party
`paperless-gpt` container is no longer needed for titles/tags. They speak plain
OpenAI protocol (`openai-like`), which makes this gateway a drop-in backend — nothing
on the Mac needs changing, and no document content leaves the LAN.

Two independent tiers:

| Tier | What you get | Switched on by |
|---|---|---|
| **Suggestions** | A "Suggest" control per document: title, correspondent, document type, tags, storage path, dates. Opt-in per request; the classic classifier keeps working alongside it. | `PAPERLESS_AI_ENABLED` + `PAPERLESS_AI_LLM_BACKEND` |
| **Chat / RAG** | Document chat, similar-document retrieval, and suggestions grounded in real examples from your library | additionally `PAPERLESS_AI_LLM_EMBEDDING_BACKEND` + a one-time index build |

Add to the **`webserver`** service's `environment:` (that one container also runs the
Celery worker and scheduler, so this is the only place it belongs). Quote every value —
Compose trips over bare booleans:

```yaml
environment:
  PAPERLESS_AI_ENABLED: "true"
  PAPERLESS_AI_LLM_ALLOW_INTERNAL_ENDPOINTS: "true"    # must stay true for a LAN endpoint
  # text LLM — suggestions + chat answers
  PAPERLESS_AI_LLM_BACKEND: "openai-like"              # NOT "openai" — no such value
  PAPERLESS_AI_LLM_ENDPOINT: "http://mac.home.arpa:11434/v1"
  PAPERLESS_AI_LLM_MODEL: "main-fast"                  # thinking-off: fast, clean JSON
  PAPERLESS_AI_LLM_API_KEY: "sk-local"                 # dummy; also used for embeddings
  PAPERLESS_AI_LLM_CONTEXT_SIZE: "32768"               # default 8192 is needlessly tight
  PAPERLESS_AI_LLM_REQUEST_TIMEOUT: "300"              # default 120 s is too short
  PAPERLESS_AI_LLM_OUTPUT_LANGUAGE: "German"           # free text, goes into the prompt
  # embeddings — vector index for chat + similar documents
  PAPERLESS_AI_LLM_EMBEDDING_BACKEND: "openai-like"
  PAPERLESS_AI_LLM_EMBEDDING_ENDPOINT: "http://mac.home.arpa:11434/v1"
  PAPERLESS_AI_LLM_EMBEDDING_MODEL: "embed"            # BGE-M3, 1024-dim, multilingual
  PAPERLESS_AI_LLM_EMBEDDING_CHUNK_SIZE: "1024"
  PAPERLESS_LLM_INDEX_TASK_CRON: "10 2 * * *"          # note: no AI_ in this one
```

Then build the vector index **once** (`docker compose exec webserver …`, or Portainer →
Containers → the paperless container → Console):

```sh
document_llmindex rebuild
```

It reads every document, chunks it, and embeds the chunks via `embed` on the Mac — run it
in the evening on a large library. `PAPERLESS_LLM_INDEX_TASK_CRON` keeps it current after
that. Other subcommands: `update` (incremental, what the cron task runs), `compact`,
`migrate`. It's a positional subcommand, **not** a `--rebuild` flag.

**Things that cost people an hour:**

- **The database beats the environment.** Any AI field filled in under *Settings →
  Application Configuration* silently overrides the `PAPERLESS_AI_*` env vars. Leave
  them empty if you configure via Compose.
- **`PAPERLESS_AI_LLM_EMBEDDING_API_KEY` does not exist** — embeddings reuse
  `PAPERLESS_AI_LLM_API_KEY`. Nor does `PAPERLESS_AI_LLM_URL`; it's `..._ENDPOINT`.
- **`rerank` is unused here** — paperless has no reranker hook. That alias stays for the
  docling/Qdrant RAG pipeline.
- **Embedding dimensions are probed at runtime** (v3.0 replaced the beta's FAISS store
  with sqlite-vec), so `embed`'s 1024 dims need no declaration. Changing the embedding
  model later triggers an automatic index rebuild.
- **Keep the index off network storage.** It's a SQLite file under the `data` volume;
  SQLite locking over NFS/SMB is trouble.
- **`mac.home.arpa` must resolve inside the container.** If `curl -s
  http://mac.home.arpa:11434/v1/models` fails from the container's console, use the Mac's
  LAN IP in both `..._ENDPOINT` vars.
- **`PAPERLESS_OCR_PAGES` bounds what the AI sees** for documents paperless OCRs itself
  (e-mail attachments, text-less scans) — the AI only ever reads indexed text. Documents
  arriving through the Apple-Vision worker below carry a full text layer, so they are
  unaffected.

> **Suggestions need `patches/omlx-honor-tool-choice.patch`.** paperless asks for
> suggestions via forced tool calling (`tool_choice: required`). Stock oMLX honours only
> `tool_choice: none` and silently downgrades everything else to `auto`, so Gemma 4
> answers in prose and paperless fails with a misleading 400 *"Invalid AI configuration"*
> (the real error, `Expected at least one tool call`, only shows in the paperless
> container log). `setup.sh --apply` applies the patch automatically. Since 2026-09-16
> the patch puts the forcing instruction into the *last user turn* — Gemma 4 ignores it
> in the system turn, which had silently broken suggestions again on oMLX v0.6.4. Quick
> check after any oMLX bump (and after any chat-template change — since 2026-09-23
> `setup.sh` overlays Google's canonical Gemma 4 template over the mlx-community
> one): a `tool_choice: "required"` request to `main-fast` with a chit-chat prompt
> must come back with `finish_reason: tool_calls`. **Chat, RAG and embeddings are
> unaffected** and work on stock oMLX.

*Fallback with no Mac dependency:* `PAPERLESS_AI_LLM_EMBEDDING_BACKEND: "huggingface"`
and drop `..._EMBEDDING_MODEL` — paperless downloads a small model into the `data` volume
and runs it on the Docker host's CPU. Weaker on German/Russian, but self-contained.

### paperless-gpt (superseded)

Only worth running if you want its automation on top of the native features. Point its
OpenAI provider at the gateway:

```yaml
environment:
  LLM_PROVIDER: openai
  LLM_MODEL: main
  OPENAI_API_KEY: sk-local
  OPENAI_BASE_URL: http://mac.home.arpa:11434/v1
```

For OCR, use the **Apple-Vision worker** below rather than paperless-gpt's
`OCR_PROVIDER=llm` path. If you insist on that route, point `VISION_LLM_MODEL` at
`main-fast` (the multimodal VLM); there is no dedicated OCR gateway alias.

---

## paperless-ngx — Apple-Vision searchable-PDF OCR (`INSTALL_PAPERLESS_OCR`)

A Mac-side worker (`com.local.paperless.ocr`, opt-in `INSTALL_PAPERLESS_OCR=1`) that
produces **genuinely searchable PDFs** using **Apple Vision** OCR — the engine that, in
testing, cleanly transcribed dense Russian/Cyrillic documents that Tesseract (paperless's
built-in OCR) turns into mojibake. It adds an *invisible*,
correctly-Unicode-encoded text layer (via `ocrmac` + PyMuPDF) without changing how the page
looks. Runs on the Mac because Apple Vision is macOS-only; paperless-ngx can live anywhere
reachable over HTTP.

**Enable it** (edit `/usr/local/etc/macstudio.conf`, then `sudo bash setup.sh --apply`):
```sh
INSTALL_PAPERLESS_OCR=1
PAPERLESS_OCR_URL=http://paperless.home.arpa:8000      # your paperless-ngx
PAPERLESS_OCR_TOKEN=<paperless API token>              # Settings → API token
PAPERLESS_OCR_LANGS=ru-RU,en-US                        # Apple Vision locales (multiple OK)
# optional: PAPERLESS_OCR_RECMODE=accurate  PAPERLESS_OCR_DPI=200
```

**On the paperless-ngx side:** keep the default `PAPERLESS_OCR_MODE=skip` so paperless
**indexes the text layer we provide** instead of re-running Tesseract. Create the trigger tags
you want to use — `ocr:apple`, `ocr:apple-force`, `ocr:vlm`, `ocr:vlm-force` (see the retro-fix
table below) — plus `ocr:done` / `ocr:superseded` (the worker creates the latter two on demand).

Two workflows run together:

- **Gateway (new documents):** drop PDFs/images into `PAPERLESS_OCR_INBOX`
  (`~/paperless-ocr/inbox`). Each is OCR'd, uploaded to paperless (searchable), and the
  pristine original is kept in `PAPERLESS_OCR_ARCHIVE`. After OCR the worker asks the LLM
  for a **short descriptive name** from the text (e.g. `Rechnung Airbrush City Juni 2026`
  instead of `SCN_0001`) and uses it as the paperless title **and** the archived-original
  filename (`PAPERLESS_OCR_SMART_NAME=0` to keep the scanner's name). Archived originals are
  auto-deleted after **`PAPERLESS_OCR_ARCHIVE_RETENTION_DAYS`** (default 30; `0` = keep
  forever) — the searchable copy already lives in paperless.
- **Retro-fix (existing documents):** tag any paperless document with one of **four** tags.
  The worker downloads the original, re-OCRs it, uploads a new searchable copy (tagged
  `ocr:done`, metadata preserved), and retags the old one `ocr:superseded` (kept unless
  `PAPERLESS_OCR_DELETE_ORIGINAL=1`). The tags differ on **engine** × **force**:

  | Tag | Engine | If the doc already has a text layer |
  |---|---|---|
  | `ocr:apple` | Apple Vision | **skipped** (safe to mass-tag; digital-born released) |
  | `ocr:apple-force` | Apple Vision | **re-OCR'd anyway** (replace e.g. Tesseract mojibake) |
  | `ocr:vlm` | Gemma-4 | skipped |
  | `ocr:vlm-force` | Gemma-4 | re-OCR'd anyway (handwriting/math) |

  > **Most existing paperless docs already have a Tesseract text layer** (from ingestion), so
  > plain `ocr:apple` would just skip them. To actually replace that layer with Apple Vision,
  > use **`ocr:apple-force`**. The plain tags stay useful for mass-tagging a mail source where
  > digital-born docs should be left untouched.

**Digital-born vs scan (important).** By default both loops are smart: a PDF that **already has
a good text layer** (digital-born — e.g. an emailed invoice from a report generator) is **passed
through untouched** — never rasterized or re-OCR'd, so perfect text is preserved. Only
**scans/images without a text layer** get Apple-Vision OCR. The threshold is
`PAPERLESS_OCR_TEXT_MIN_CHARS` (avg chars/page, default 50). The **`*-force`** retro-fix tags
override this — they re-OCR regardless of an existing layer.

**Handwriting / math → VLM fallback route.** Rule of thumb: **Apple Vision for printed text**
(fast, exact, tiny RAM), **the unified `main` VLM for handwriting/math** (reads pencil, emits
correct LaTeX) — the VLM is a fallback, not a replacement (it can loop on dense tables). See
[`docs/ocr-benchmark.md`](docs/ocr-benchmark.md) for the underlying comparison. Handwriting/math
docs are routed to the VLM (`PAPERLESS_OCR_VLM_MODEL`, default `main-fast`), which lays its
transcription down as one **invisible full-page** searchable layer (no per-word boxes). Two ways
to trigger it:
- **Manual (reliable):** tag a paperless doc **`ocr:vlm`** (retro-fix), or put **`_vlm`** in an
  inbox filename (gateway) — forces the Gemma-4 route.
- **Auto (best-effort):** if Apple Vision reads fewer than `PAPERLESS_OCR_VLM_MIN_CHARS`
  chars/page (default 80 — a near-empty scan), the worker re-OCRs with the VLM. This only fires
  on *sparse* pages; a printed form whose labels alone exceed the threshold won't auto-escalate,
  so use the tag for known-handwriting docs. Set `PAPERLESS_OCR_VLM_AUTO=0` to disable auto.
The VLM route reuses the already-loaded `main` (no second model — the "one big model" rule holds)
but a full-page Gemma pass takes ~1–2 min, versus ~2 s for Apple Vision.

**Pictures without text (drawings, paintings, photos, graphics).** When Apple Vision reads
(almost) nothing, the worker first asks the VLM **once** whether page 1 is a picture, a blank
page or a document (`PAPERLESS_OCR_PICTURE_DETECT=1`, default on). A **picture** is described,
not transcribed:
- a title that names technique + motif (e.g. `Aquarell mit blauen und gelben Farbflächen`,
  `Buntstiftzeichnung Haus mit Sonne`) instead of the scanner's file name,
- an invisible text layer `Bildbeschreibung: …` — 2–3 sentences on what is visible (motifs,
  people, animals, objects, colours, technique), so it is findable in paperless and
  paperless-gpt has something to fill a Summary field from. The VLM is told to describe only
  what it sees — never to guess who made it, anyone's age or where it was made,
- and the tag **`bild:zeichnung`**, **`bild:foto`** or **`bild:grafik`**
  (`PAPERLESS_OCR_PICTURE_TAG_PREFIX`, default `bild:`).

A **blank page** keeps an empty text layer. A **document** (handwriting, forms) takes the VLM
route above unchanged; the forced routes (`ocr:vlm*`, `_vlm` filename) skip the check. Works for
the inbox, scan jobs, the page editor and retro-fix — to describe an existing text-less picture,
tag it `ocr:apple`. Who made a drawing (your child, …) is yours to add: e.g. a paperless
**Workflow** (trigger *Document Added*, filter *has tag* `bild:zeichnung`) can set a document type,
and the custom field *Person* you fill in by hand. To keep paperless-gpt off pictures, let that
workflow also remove `paperless-gpt-auto` and give it a higher *order* than the one that adds it.

**E-mail attachments.** paperless-ngx reads mail and ingests attachments **itself** — those
never pass through this worker. Digital-born attachments (most) already have text, so paperless
indexes them fine. For the rare **scanned** attachment (no text, e.g. Cyrillic → Tesseract
mojibake), tag it `ocr:apple` (manually, or via a paperless **Workflow** that auto-tags a whole
mail source): retro-fix then re-OCRs scans with Apple Vision and simply releases the
already-text ones (no duplicates).

**Scan straight into the inbox (SMB).** A network scanner (e.g. Canon MAXIFY GX2050 →
"Scan to shared folder / SMB") can drop files directly into `PAPERLESS_OCR_INBOX`:
1. macOS **System Settings → General → Sharing → File Sharing** on; add the inbox folder;
   give the scanner's SMB login (ideally the same `mac` user) read/write.
2. Set the scanner's file format to **one multi-page PDF per job** (not one file per page),
   point it at `smb://<mac>/…/paperless-ocr/inbox`, and scan. Each job becomes one paperless
   document with all its pages.
The gateway only picks up a file once it is **fully written**. The authoritative signal is that
**no process still holds the file open** (`lsof`): while your scanner keeps the file open for
the job, the file is never touched — its *close* is the real "scan finished" event (this check
fails **safe** — if it can't tell, it waits). As a fallback for scanners that *close* the file
between pages, the file must also be a **complete, parseable** PDF, unchanged in size *and* page
count across two polls, and mtime-quiet for `PAPERLESS_OCR_STABLE_SEC` (**default 90 s**).

> **Important for flatbed, page-by-page scanning:** `PAPERLESS_OCR_STABLE_SEC` **must be larger
> than the longest pause you leave between two pages**. If you sometimes take, say, 2 minutes to
> place the next page *and* your scanner closes the file between pages, raise it (e.g. `150`),
> or the gateway may treat the partial scan as finished. If your scanner keeps the file open the
> whole job, the `lsof` gate covers you regardless and you can keep it short.

The archived original in `PAPERLESS_OCR_ARCHIVE` is chowned back to the `mac` user (mode
`644`), so you can browse, download and delete it over SMB even though the worker runs as root.

**Host the inbox on the Mac itself** (not on a NAS): the worker runs on the Mac and reads
the folder locally, and the "still being written" guard uses `lsof`, which only sees writes
on the Mac. An inbox on a NAS would need mounting on the Mac and would fall back to the
weaker mtime-only settle. Files here are temporary (deleted after upload), so disk use is nil.

**Double-sided originals (simplex ADF, e.g. GX2050) — and paper jams.** The GX2050's ADF scans
one side per pass, and it mis-feeds: when a page is swallowed the scanner *finalizes* the PDF
with the pages so far, and the rest has to be re-scanned → one document arrives as 2–4 files.
So the `<inbox>/duplex/` subfolder is a **job, not a pair**: *every* file in it belongs to
one document.

1. Scan the fronts, flip the stack, scan the backs — all into `duplex/`. After a jam just
   clear it and scan the **remaining** sheets into the same folder; don't re-scan what's
   already there.
2. The worker splits fronts/backs by **page count** (both halves must be equal; with
   fragments `7 + 11` fronts and `18` backs the split is unambiguous), concatenates the
   fragments of each pass in scan order, reverses the backs as a whole and interleaves.
3. **Only the plain case runs by itself**: exactly 2 files with equal page counts, once
   nothing new arrived for `PAPERLESS_OCR_JOB_QUIET_SEC` (default 180 s — long enough to
   clear a jam). Everything else (3+ files, unequal counts, odd totals) **waits in the
   dashboard** (`http://mac.home.arpa:8090/#paperless`, card *Duplex*) with a proposal:
   check the roles (vorne/hinten), reorder with ▲▼ if needed, tick *Rückseiten umgekehrt*
   as appropriate, then **Zusammenführen (Duplex)** — or **Hintereinander (einseitig)** if
   the stack was single-sided after all. **Anhalten** pauses the automatics while you are
   still re-scanning. `PAPERLESS_OCR_DUPLEX_AUTO=0` makes *every* duplex job wait for your
   click.
4. Blank backs (single-sided sheets in a double-sided stack) are dropped automatically
   (`PAPERLESS_OCR_DUPLEX_DROP_BLANK_BACKS`; the threshold `PAPERLESS_OCR_BLANK_MAX_DARK` is deliberately low — a kept blank page is harmless, a dropped signature is not; the log prints the measured value for every dropped page).

A single file left alone in `duplex/` for `PAPERLESS_OCR_DUPLEX_TIMEOUT_SEC` (30 min) is
uploaded single-sided. If pages come out mis-ordered (depends on how you flip), set
`PAPERLESS_OCR_DUPLEX_REVERSE=0`. The SSH login banner (MOTD) shows a **Paperless-OCR**
block with waiting jobs, errors and the last result, plus the dashboard link — it refreshes
within ~10 s of any change.

> **Known blind spot:** a jam *exactly* in the middle of the fronts pass (9 + 9 sheets) looks
> like a complete 9/9 duplex job. If you then take longer than the quiet time before scanning
> the backs, the two front halves merge by themselves (the old behaviour did this instantly).
> The page-number check below usually catches it (`scan:check`); raise the quiet time or set
> `DUPLEX_AUTO=0` if it bites you.

**Single-sided jobs split by a jam** go into **`<inbox>/stapel/`**: every file there is
concatenated (scan order) into one document after the quiet time, or immediately with
**Jetzt abschließen** in the dashboard. Plain `inbox/` stays one-file-per-document.

**Page-number check (`PAPERLESS_OCR_PAGE_CHECK=1`).** After OCR, every gateway upload is
checked against the page numbers printed on the pages (`Seite 3 von 18`, `Page 3 of 18`,
`Стр. 3`, bare footer numbers). A broken sequence (a mis-assembled duplex reads 1, 18, 2, 17,
…) or a `von 18` in a 7-page file uploads **tagged `scan:check`** (`PAPERLESS_OCR_CHECK_TAG`)
— open the document in paperless, fix or re-scan, remove the tag. Deliberately conservative:
only explicit `Seite/Page X` matches can raise it, and only with ≥3 numbered pages. Documents
you split in the page editor are only checked for order, not for the `von N` total (every part
still carries the bundle's total).

**Recovery:** a failed job moves *all* its fragments to `errors/`; the dashboard's *Fehler*
and *Originale* cards have **In Duplex** / **In Stapel** buttons that move a file back into a
job folder (originals are kept 30 days, so a wrongly merged document can be re-assembled
from its archived fragments).

**Page editor ("Arbeitsmappe").** For anything the automatics can't settle — or whenever you
want to *see* the pages before they go to paperless — open a job or any file in the editor:
**Im Editor öffnen** on the Duplex/Stapel card (takes the files *out* of the job folder so
nothing processes them meanwhile), **Im Editor** on a single file in *Inbox* / *Originale* /
*Fehler*, or tick several files and **Markierte im Editor öffnen** (e.g. two jam fragments
from the archive). A progress dialog stays open while the worker takes the files over and
renders a thumbnail + preview per page (a few seconds), then the browser jumps to the editor
(`#editor/<id>`). **Vorschau** (default) shows a vertical page list on the left, grouped per
document, and the selected page large on the right — zoom with **Einpassen / Breite / 100 /
150 / 200 %**, − / +, Ctrl+mouse wheel or double-click (100 % = paper size, 200 % ≈ the
1600-px preview 1:1), ← / → flip pages; **Raster** is the plain thumbnail grid. Both views
offer the same actions:

- **Drag & drop** to reorder (also across documents), ◀ ▶ for one step, **Tauschen** with
  exactly two pages ticked, **Umkehren** to reverse the ticked pages in place, **Duplex** to
  interleave them as fronts + backs-scanned-backwards (first half = fronts, second half =
  backs reversed, then F1 B1 F2 B2 … — the usual "1, 3, … 17 then 18, 16, … 2" ADF result:
  *Alle* → *Duplex* and the pages read 1–18; backs scanned forwards? tick only the backs,
  *Umkehren*, then *Alle* → *Duplex*), ↶ ↷ / **180°** to rotate (tick *Gerade* for every
  second page — the usual "all backs upside down" fix), ✕ to drop a page, **✂** to start a
  new document at that page (each document gets its own title; empty = LLM name as usual),
  **Rückgängig**.
  Click a thumbnail to show that page in the large view; the view has its own ◀ ▶, rotate,
  ✂ and ✕ for the page on screen.
- **＋ Dateien** pulls more files into the open workspace — from *Eingang* / *Duplex* /
  *Stapel* (moved, like opening) or *Originale* / *Fehler* (copied). Their pages are appended
  to the last document and pre-selected, so a forgotten page or a second jam fragment joins
  without starting over. A file with the same name as an existing source gets " (2)".
- **🤖 KI-Vorschlag** analyses every page (≈1 s per page) and shows a badge per page:
  *✓ richtig*, *→ Seite 7* (belongs elsewhere), *↻ 180°* (text upside down / sideways),
  *✂ neues Dokument?* (a second letter in the stack), *leer*. Hover for the reason.
  **Vorschlag übernehmen** applies all of it (order, rotation, split, blank pages removed) —
  then check and send. How it works, so you know what to trust: Apple Vision reads each
  page once; the *order* in which it returns the text boxes tells the orientation (text
  itself reads fine upside down, the geometry doesn't); the printed page numbers
  (`Seite 3 von 18`, footer numbers) order the pages deterministically, grouped per
  document by their total; one short text call to `main-fast`
  (`PAPERLESS_OCR_ANALYZE_MODEL`) only adds document boundaries (different sender /
  subject / letterhead) and a place for pages *without* a number. Pages with a number are
  never moved by the LLM. `PAPERLESS_OCR_ANALYZE_LLM=0` keeps it Vision-only.
- **An Paperless senden** builds one PDF per document from the plan (rotation becomes real
  page rotation, so OCR sees upright pages), OCRs, runs the page-number check and uploads;
  the moved originals are archived to `originals/` as usual. **Verwerfen** deletes the
  workspace — files that were moved in and never sent go back to their folder (each added
  file remembers where it came from).
- Every button that needs the worker (open, add, KI-Vorschlag, send, discard, the job
  cards' merge / concat) shows a progress dialog with the worker's live step ("Vorschau 3",
  "Seite 4/8 (Vision)", "Zusammenbau") and only closes when the worker has reported back —
  the worker picks commands up within a second. `PAPERLESS_OCR_PREVIEW_WIDTH` (default
  1600 px) sets the preview resolution; raise it if you need more than 200 % zoom.
- Workspaces live in `~/paperless-ocr/work/edit/<id>/` and are kept for
  `PAPERLESS_OCR_ARCHIVE_RETENTION_DAYS` (30) **including after sending**, so a scan can be
  re-opened ("Erneut bearbeiten"), corrected and re-sent — re-sending creates *new* paperless
  documents, delete the old ones there. The *Arbeitsmappen* card lists them; open ones also
  show up in the MOTD block.

**Ad-hoc CLI:** `paperless-ocr in.pdf out.pdf -l ru-RU,en-US` (also accepts images).
Verify with `pdftotext out.pdf -` → clean Unicode text.

Notes: `PAPERLESS_OCR_RECMODE` must be `accurate` or `fast` — **not** `livetext` (VisionKit,
crashes headless). This supersedes the `OCR_PROVIDER=llm` path above for OCR quality; keep
paperless-gpt only if you also want LLM-generated titles/tags. The API token sits in the
644 conf (LAN-only, same precedent as `MQTT_PASS`/`DASHBOARD_TOKEN`).

---

## Document search over paperless-ngx (`INSTALL_DOCSEARCH`)

An own search index over every paperless document, kept on the Mac
(`com.local.docsearch`, port **8767**). It finds documents by meaning as well as by
words: "сколько стоил матрас?" finds the invoice that only says "HÖVÅG 140x200", and a
German compound like "Winterreifen" is found by "reifen". paperless is only **read**; its
own AI index stays as it is.

**Switch it on** (needs `INSTALL_MLX=1` with `embed` + `rerank`, and the paperless URL and
token that `INSTALL_PAPERLESS_OCR` uses):

```bash
sudo bash setup.sh --set-config INSTALL_DOCSEARCH 1   # turn it on
sudo bash setup.sh --apply                            # installs it and creates DOCSEARCH_TOKEN
grep DOCSEARCH_TOKEN /usr/local/etc/macstudio.conf    # the token for the page and for MCP
```

**What it does on its own:**

| When | What |
|---|---|
| every minute | asks paperless for documents changed since the last look: new ones are split into passages and embedded at once (also at night) |
| every 10 minutes | compares the whole document list: catches deletions, restores from the trash, bulk edits, renamed correspondents/tags/types/fields |
| weekly, within the work hours | re-reads every text and compares hashes |
| 9–19 (`DOCSEARCH_WORK_HOURS`) | the local model (`main-fast`) writes a card per document (summary in German and Russian, generic terms for product names, amounts, dates) and one context sentence per passage. One request at a time; pauses while a meeting is recorded and for two minutes after a wake word or a search |
| outside the work hours | only new documents, at most 20 an hour, no LLM. The first full build waits for 9:00 |

Only what really changed is recomputed: unchanged passages keep their vectors and
context; a metadata change (title, tag, correspondent, custom field, note) only rewrites
the headers. A new `ALIAS_EMBED` re-embeds everything by itself. Documents tagged
`ocr:superseded` (`DOCSEARCH_EXCLUDE_TAGS`) stay out; documents still carrying a
paperless-ocr trigger tag are indexed but enriched only after the tag is gone.

**Search page:** `http://mac.home.arpa:8767/` — enter the token once (kept in the
browser). "Suchen" lists documents with the matching passages and a link to paperless;
"Frage stellen" answers from the passages with numbered sources. The status line shows
documents, passages, enrichment progress and whether the work window is open.

**API** (all with `Authorization: Bearer <DOCSEARCH_TOKEN>`):

| Call | Body / query | Returns |
|---|---|---|
| `POST /api/search` | `{query, keywords?, limit?, filters?: {date_from, date_to, correspondent, document_type, tag}}` | `{hits: [{doc_id, title, date, correspondent, type, amount, tags, url, score, passages}], low_confidence, took_ms}` |
| `POST /api/ask` | `{question, filters?}` | `{answer, found, sources: [{n, doc_id, title, date, url}], hits}` — the answer in the language of the question |
| `POST /api/list` | `{filters, limit?}` | documents with metadata and amount, newest first |
| `GET /api/document` | `?id=&offset=&max_chars=` | metadata + text, page by page |
| `GET /api/facets` | – | correspondents, types, tags with counts |
| `GET /api/status` | – | counts, work window, last poll/reconcile, last error |
| `POST /api/reconcile` | – | compare with paperless now |
| `GET /health` | no token | counts only |

```bash
TOKEN=$(. /usr/local/etc/macstudio.conf; echo "$DOCSEARCH_TOKEN")   # on the Mac
curl -s http://mac.home.arpa:8767/api/search -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' -d '{"query": "Wie viel hat die Matratze gekostet?"}'
```

### MCP for Open WebUI and other agents

`POST http://mac.home.arpa:8767/mcp` (MCP streamable HTTP, JSON responses), header
`Authorization: Bearer <DOCSEARCH_TOKEN>`. Read-only tools:

| Tool | Returns |
|---|---|
| `search_documents` `{query, keywords?, limit?, date_from?, date_to?, correspondent?, document_type?, tag?}` | best documents with passages, amount and paperless link |
| `get_document` `{doc_id, offset?, max_chars?}` | metadata and the text, page by page |
| `list_documents` `{correspondent?, document_type?, tag?, date_from?, date_to?, limit?}` | metadata lists ("all invoices from X in 2025") |
| `list_facets` `{}` | correspondents, types and tags with counts |

**Open WebUI** (`http://ollama.home.arpa`, needs 0.6.31 or newer):

1. **Admin Panel → Settings → External Tools → +** (add a connection).
2. Type **MCP (Streamable HTTP)**, URL `http://mac.home.arpa:8767/mcp`, authentication
   **Bearer** with the token. Save; the four tools appear.
3. Allow the tool for the local models only (**Workspace → Models → `main` / `main-fast`
   → Tools**), and set **Function Calling: Native** in the model's advanced parameters.
4. In a chat, switch the tool on (the **+** / tools button under the input) and ask, e.g.
   "Сколько стоил матрас?".

> **Privacy:** what a tool returns goes to the model chosen in the chat. Use only the
> local `main` / `main-fast` with this tool — never a cloud model connection. The token
> sees **every** document: paperless' per-user permissions are not mirrored, so give it
> only to people who may read the whole archive.

Claude Code (`.mcp.json`):

```json
{"mcpServers": {"documents": {"type": "http", "url": "http://mac.home.arpa:8767/mcp",
  "headers": {"Authorization": "Bearer <DOCSEARCH_TOKEN>"}}}}
```

**Voice to-do:** document questions to the voice assistant are answered from this index
only (paperless itself is not searched); with the index off or unreachable it says so.

**Measuring quality** (on the Mac as `mac`; frozen test questions, written once from the
raw text):

```bash
/usr/local/libexec/start-docsearch.sh --eval-make 50   # 50 documents → one German + one Russian question each
/usr/local/libexec/start-docsearch.sh --eval           # Recall@1/@5 and MRR: paperless full text, BM25, vectors, hybrid, rerank
/usr/local/libexec/start-docsearch.sh --eval tune      # only the rerank tuning variants (pool size, passages per document)
```

The query analysis of each question is stored in `eval/analysis.json` on the first run and
reused after that, so two runs differ only in the search itself (`--fresh-analysis` asks the
model again). `R@5~` also counts a document of the same kind from the same sender: a generic
question like "how much did I spend at the supermarket?" is answered by another receipt too.
The eval pauses the enrichment while it runs and uses the GPU for about 2–3 s per question
and variant: run it inside the work hours.

**Check it:**

```bash
llm-status | grep docsearch          # daemon running
llm-logs docsearch                   # build, changes, enrichment, errors
curl -s http://mac.home.arpa:8767/health   # counts without a token
sudo llm-restart docsearch           # restart (the index is kept)
```

The index lives in `DOCSEARCH_DATA_DIR` (`/Users/Shared/docsearch`, mode 700). Delete
`index.db*` there and restart to rebuild it from scratch; switching the service off keeps
it.

---

## Voice assistant: general questions, home, web search (`INSTALL_VOICETODO`)

Besides the to-do list, calendar and documents, "Okay Nabu" answers **general questions**
(local model, `VOICETODO_CHAT_MODEL`, empty = `main-fast`), **questions about the home**
(Home Assistant, read only) and, when a question needs current facts, runs **one web search**
on your own SearXNG. After every answer it listens 7 s more without the wake word (up to 6
turns). What is heard there counts only when it is the same person and clearly meant for the
assistant — talk in the room, comments on the answer and "спасибо" are dropped silently
(`follow-up ignored` in the logs).

What leaves the house: only the short search query (no names, addresses or document
contents; every one is logged as `web search: …` in `llm-logs voicetodo`). Home Assistant
is only read: `GET /api/states` of the listed entities and `weather.get_forecasts` (a
response-only forecast). The car is never woken; old car readings are answered with their
age.

**Home Assistant (you do this once):**

1. In Home Assistant: Settings → People → **Add person** "Sprachassistent Mac", allow
   login, **not** administrator.
2. Log in as that user (private window), Profile → Security → **Long-lived access
   tokens** → Create. Copy it.
3. On the Mac:
   ```bash
   sudo bash setup.sh --set-config VOICETODO_HA_URL http://192.168.178.8:8123   # your HA address
   sudo bash setup.sh --set-config VOICETODO_HA_TOKEN '<the token>'
   sudo bash setup.sh --apply                                                    # reloads voicetodo
   ```
4. Which entities it may read: `/Users/Shared/voicetodo/ha-entities.txt`, one entity id
   per line (pre-filled with the entities exposed to Assist + `weather.forecast_home`).
   Edits apply to the next question. Only state + unit reach the model (weather: temperature,
   humidity, wind, clouds) — never other attributes such as the tracker's coordinates.

A non-admin HA user can still switch devices in principle; the assistant never calls a
service other than the forecast, and the token sits in the conf and the voicetodo plist
like the other local tokens.

**SearXNG (web search, optional):** a Portainer stack on any LAN host:

```yaml
services:
  searxng:
    image: searxng/searxng:latest
    container_name: searxng
    restart: unless-stopped
    ports:
      - "8888:8080"
    volumes:
      - ./searxng:/etc/searxng
    environment:
      - SEARXNG_BASE_URL=http://<host>:8888/
```

`./searxng/settings.yml` next to it (JSON output must be enabled, the bot limiter off —
only the Mac talks to it):

```yaml
use_default_settings: true
server:
  secret_key: "<openssl rand -hex 32>"
  limiter: false
  image_proxy: false
search:
  safe_search: 1
  formats:
    - html
    - json
```

Then on the Mac: `sudo bash setup.sh --set-config VOICETODO_SEARCH_URL http://<host>:8888`
and `--apply`. Test: `curl -s 'http://<host>:8888/search?q=test&format=json' | head -c 300`.
Empty `VOICETODO_SEARCH_URL` = no web search; the assistant then says it cannot check
current facts.

**Model for general questions:** `main-fast` answers in about 3–5 s (intent + answer) and
now and then gets a fact wrong (measured: an age, a distance); `VOICETODO_CHAT_MODEL=main`
(thinking) was right on every test question but takes about 9–13 s per answer.

---

## Immich — machine learning (`INSTALL_IMMICH`)

Runs Immich's **official** machine-learning image
(`ghcr.io/immich-app/immich-machine-learning`) on the Mac, so Smart Search (CLIP), face
detection and OCR run here instead of on your Immich host. It is **not** a LiteLLM
alias — your Immich server talks to it directly on **:3003**. Off by default; opt in
with `INSTALL_IMMICH=1` (TUI menu 2, or the conf) and re-apply.

**Requirements & what `--apply` does.** One-time manual host setup: a dedicated,
non-admin auto-login account `IMMICH_SESSION_USER` (default `colima-svc`) — Colima's VM
manager is a LaunchAgent and needs that GUI session after a reboot (see CLAUDE.md).
`setup.sh --apply` then installs `colima`/`docker`, sizes the Colima VM
(`IMMICH_COLIMA_CPU`/`_MEMORY`, default 8 vCPU / 6 GiB), **pulls the `release` tag**,
and (re)creates the container only when the image or its env actually changed. It runs
**CPU-only** — no Metal image exists for Apple Silicon.

**Updates follow your Immich server.** The image tag floats on purpose: `--apply` and the
**weekly autoupdate** (`setup.sh --update-immich-ml`) re-pull it, so after you update
the Immich server in Portainer the ML side catches up within a week — or immediately
with `sudo bash setup.sh --update-immich-ml`.

**Optimized models (`IMMICH_ML_MODEL_REVISION=v2`, default).** Immich v3.3 re-exported
the same models in a faster, lower-memory format. They are numerically equivalent, so
**no re-index** is needed; the first load downloads them once into the
`immich-model-cache` volume. Requires an Immich server ≥ v3.3.

**Point your Immich server at the Mac.** In the Immich **machine-learning** container's
environment (edit in your compose / Portainer stack, not host-side):

```yaml
# Immich server / machine-learning service env:
IMMICH_MACHINE_LEARNING_URL: http://mac.home.arpa:3003
# Older Immich releases use this name instead:
# MACHINE_LEARNING_URL: http://mac.home.arpa:3003
```

Then in the Immich web UI: **Administration → Settings → Machine Learning** — confirm it's
enabled and the URL matches. Recommended model picks:

- **Smart Search:** a multilingual model (e.g. `nllb-clip-large-siglip__mrl`) for
  German/Russian search — the default `ViT-B-32` is English-only.
- **OCR:** `PP-OCRv6_small` (Immich ≥ v3.3, multilingual, clearly more accurate than
  `PP-OCRv5_mobile`). Only new assets use it automatically; re-run the OCR job to
  re-scan existing photos.

**On-demand behaviour.** The public :3003 proxy always listens; the backend wakes on the
first request and **idle-sleeps after `IDLE_TIMEOUT_IMMICH`** (900 s). The first request
after a model switch downloads that model once (a few minutes) — later requests are fast.

**Smoke test (on the Mac or any LAN host):**

```bash
sudo llm-service-ctl wake immich          # force the backend up
curl -s http://mac.home.arpa:3003/ping    # -> pong (through the proxy)
llm-logs immich-ml                        # watch model load / inference
```

---

## OpenAI SDK (Python / JS / anything OpenAI-compatible)

```python
from openai import OpenAI
client = OpenAI(base_url="http://mac.home.arpa:11434/v1", api_key="sk-local")

# chat
r = client.chat.completions.create(
    model="main",
    messages=[{"role": "user", "content": "Erklär mir Hausratversicherung in einem Satz."}],
)
print(r.choices[0].message.content)

# image Q&A — the unified main is multimodal (no separate vision alias).
# Put the image BEFORE the text (Gemma multimodal recommendation).
v = client.chat.completions.create(
    model="main",
    messages=[{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}},
        {"type": "text", "text": "Was steht auf diesem Bild?"},
    ]}],
)
print(v.choices[0].message.content)

# override sampling per request (e.g. Gemma's top_k via extra_body):
r = client.chat.completions.create(
    model="main-fast",
    messages=[{"role": "user", "content": "..."}],
    temperature=1.0, top_p=0.95,
    extra_body={"top_k": 64},
)
```

### Gemma multimodal tips

- **Put image (and audio) content *before* the text** in the `content` array — Gemma's
  recommended modality order.
- **Sampling:** `main`/`main-fast` already default to Gemma's reference
  (temp 1.0 / top_p 0.95 / top_k 64). `top_k` is not a native OpenAI field, so pass it
  via `extra_body` when overriding per request.
- **Image detail / resolution:** Gemma's per-image *visual token budget*
  (`max_soft_tokens`, 70–1120 — higher for dense OCR, lower for captioning) is **not
  exposed by oMLX** — there is no per-request image-resolution knob in this
  stack. The unified `main` handles general image Q&A; document OCR goes through the
  separate **paperless-ocr** service (Apple Vision, see above).

---

## Anthropic SDK (`/v1/messages`)

The gateway also speaks the Anthropic Messages API, so tools built for Claude
(e.g. agent frameworks) can target the local `main` model:

```python
from anthropic import Anthropic
client = Anthropic(base_url="http://mac.home.arpa:11434", api_key="sk-local")
msg = client.messages.create(
    model="main",
    max_tokens=512,
    messages=[{"role": "user", "content": "Hallo!"}],
)
print(msg.content[0].text)
```

---

## Reaching oMLX directly (bypassing LiteLLM) — `OMLX_BIND_HOST` / `OMLX_API_KEY`

The gateway above (LiteLLM, `:11434`) is the normal way every client connects, and its own
`/v1/messages` just translates to oMLX's OpenAI-shaped `/v1/chat/completions` underneath.
oMLX also runs its **own** native OpenAI + Anthropic Messages + audio + admin-panel server —
useful if you specifically need something LiteLLM's translation doesn't expose (e.g. oMLX's
`claude_code` context-scaling feature, which only fires on oMLX's own native `/v1/messages`,
not through LiteLLM).

This is off by default (`OMLX_BIND_HOST=127.0.0.1`, loopback-only, matching every other
backend in this repo) because **oMLX's inference routes have no authentication at all** until
you set one. To reach it from the LAN:

```bash
# on the Mac
sudo bash setup.sh --set-config OMLX_API_KEY "$(openssl rand -hex 16)"   # or leave empty; --apply auto-generates one
sudo bash setup.sh --set-config OMLX_BIND_HOST 0.0.0.0
sudo bash setup.sh --apply
```

`OMLX_API_KEY` is then required by **every** caller, including LiteLLM's own local calls —
`setup.sh` wires the same key into `main`/`main-fast`/`embed`/`rerank`'s `litellm_params`
automatically, so the gateway keeps working unmodified. Point a direct client at
`http://mac.home.arpa:18000` with that key as its bearer token; the admin panel is at
`http://mac.home.arpa:18000/admin` (its own separate login, unrelated to `OMLX_API_KEY`).

---

## Things to know

- **One main model at a time.** `main` is whatever model is currently loaded;
  switching it (`llm-models`) restarts the engine (~30–60 s) — there is no silent
  hot-swap. **`embed`/`rerank` are served by the SAME resident process as `main`**
  (oMLX) — no separate backend, no idle/wake cycle for them. The `main` model
  handles images itself.
- **On-demand backends** (the companion services — immich-ml, docling-serve,
  images, voice) wake on the first request after idle — expect a one-time
  spin-up delay, then normal latency. `main`/`embed`/`rerank` are always-on, not
  on-demand.
- **Long requests:** the gateway timeout is `LLM_REQUEST_TIMEOUT` (default 3600 s
  = 60 min) with **no retries**, sized for long documents / OCR.
- **Streaming** is supported on chat completions (`"stream": true`).
- **Health check:** `GET /v1/models` returns 200 with the alias list when the
  gateway and backend are up.
