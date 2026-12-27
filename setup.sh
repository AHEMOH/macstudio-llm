#!/usr/bin/env bash
# =============================================================================
# MacStudio LLM Server — single entry point
#
#   sudo bash setup.sh             # interactive TUI
#   sudo bash setup.sh --apply     # non-interactive install/update
#   sudo bash setup.sh --status    # print live status and exit
#   sudo bash setup.sh --help      # show flags
#
# Idempotent. Re-run safely at any time. Every action inspects live state
# before changing anything.
# =============================================================================
set -u

REPO_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
SCRIPT_VERSION=1.0.0

# --- On-Mac target paths ----------------------------------------------------
CONF_FILE=/usr/local/etc/macstudio.conf
REPO_POINTER_FILE=/usr/local/etc/macstudio.repo
LOG_DIR=/var/log/macstudio
LIBEXEC_DIR=/usr/local/libexec
BIN_DIR=/usr/local/bin
SBIN_DIR=/usr/local/sbin
PLIST_DIR=/Library/LaunchDaemons
MOTD_FILE=/etc/motd
MOTD_BACKUP=/etc/motd.macstudio.bak
MOTD_BASE=/etc/motd.macstudio.base
# Meeting recorder capture side: a LaunchAgent in MEETINGS_SESSION_USER's GUI
# session, NOT a LaunchDaemon — so not in ALL_LABELS (see ensure_meetings_capture).
MEETINGS_AGENT_LABEL=com.local.meetings.capture
MEETINGS_APP="$LIBEXEC_DIR/MeetingRecorder.app"
# Voice to-do EventKit bridge: same reason — Reminders access (TCC) only exists in the
# GUI session of the account signed in to iCloud (see ensure_voicetodo_bridge).
VOICETODO_AGENT_LABEL=com.local.voicetodo.bridge
VOICETODO_APP="$LIBEXEC_DIR/VoiceTodo.app"

# --- Labels & their plist source filenames ---------------------------------
# Always-on services
ALWAYS_ON_LABELS=(
  com.local.omlx.main
  com.local.litellm.proxy
  com.local.images.proxy
  com.local.voicestt.proxy
  com.local.voicetts.proxy
  com.local.voicewyoming.proxy
  com.local.immich.proxy
  com.local.docling.proxy
  com.local.node.exporter
  com.local.silicon.exporter
  com.local.ondemand.exporter
  com.local.llm.watchdog
  com.local.preventsleep
  com.local.iogpu.wiredlimit
  com.local.weekly.autoupdate
  com.local.mqtt.bridge
  com.local.dashboard
  com.local.vncfilter
  com.local.novnc
  com.local.paperless.ocr
  com.local.beszel.agent
  com.local.meetings
  com.local.voicetodo
  com.local.docsearch
)
# On-demand backends (KeepAlive=false, RunAtLoad=false)
ONDEMAND_LABELS=(
  com.local.images.serve
  com.local.voicestt.serve
  com.local.voicetts.serve
  com.local.immich.ml
  com.local.docling.serve
)
ALL_LABELS=( "${ALWAYS_ON_LABELS[@]}" "${ONDEMAND_LABELS[@]}" )
# Label the dashboard/TUI may power off/on to free RAM. Whitelisted — this is
# the only daemon with KeepAlive=true that holds significant memory; a plain
# `launchctl stop` on it is undone by launchd within a second, so freeing
# memory for good requires the persistent disable+bootout below.
POWER_LABELS=(com.local.omlx.main)

# --- Config keys with defaults --------------------------------------------
# (order preserved, used for save_config and menu_settings)
CONFIG_KEYS=(
  TARGET_USER
  TARGET_HOME
  IMMICH_SESSION_USER
  IMMICH_ML_IMAGE
  IMMICH_ML_IMAGE_TAG
  DOCLING_PROJECT_DIR
  IOGPU_WIRED_LIMIT_MB
  INSTALL_MLX
  VENV_DIR
  HF_CACHE_DIR
  ALIAS_MAIN
  MODEL_PIN_MAIN
  MAIN_BACKEND_PORT
  LLM_REQUEST_TIMEOUT
  TEXT_ENGINE
  OMLX_REPO
  OMLX_REPO_REF
  OMLX_PROJECT_DIR
  OMLX_MODEL_DIR
  OMLX_MEMORY_GUARD_GB
  OMLX_SSD_CACHE_DIR
  OMLX_SSD_CACHE_MAX_SIZE
  OMLX_HOT_CACHE_MAX_SIZE
  OMLX_NATIVE_KERNELS
  OMLX_MAX_CONCURRENT_REQUESTS
  OMLX_MAX_CONTEXT_WINDOW
  OMLX_ACTIVATION_FP16
  OMLX_BIND_HOST
  OMLX_API_KEY
  GEMMA_TOP_K
  PRESET_ALIASES
  LITELLM_PORT
  ALIAS_EMBED
  ALIAS_RERANK
  INSTALL_IMAGES
  IMAGES_PUBLIC_PORT
  IMAGES_BACKEND_PORT
  IDLE_TIMEOUT_IMAGES
  STARTUP_TIMEOUT_IMAGES
  MFLUX_MODEL
  MFLUX_QUANTIZE
  MFLUX_STEPS
  MFLUX_MODEL_DIR
  INSTALL_VOICE
  VOICE_PROJECT_DIR
  VOICE_REPO_REF
  VOICE_STT_MODEL
  VOICESTT_PUBLIC_PORT
  VOICESTT_BACKEND_PORT
  IDLE_TIMEOUT_VOICESTT
  STARTUP_TIMEOUT_VOICESTT
  VOICETTS_PUBLIC_PORT
  VOICETTS_BACKEND_PORT
  IDLE_TIMEOUT_VOICETTS
  STARTUP_TIMEOUT_VOICETTS
  VOICE_TTS_DEFAULT_VOICE
  VOICE_WYOMING_PUBLIC_PORT
  VOICE_WYOMING_BACKEND_PORT
  ML_PUBLIC_PORT
  ML_BACKEND_PORT
  IMMICH_COLIMA_CPU
  IMMICH_COLIMA_MEMORY
  IMMICH_ML_MODEL_REVISION
  DOCLING_PUBLIC_PORT
  DOCLING_BACKEND_PORT
  IDLE_TIMEOUT_IMMICH
  IDLE_TIMEOUT_DOCLING
  STARTUP_TIMEOUT_IMMICH
  STARTUP_TIMEOUT_DOCLING
  AUTOUPDATE_WEEKDAY
  AUTOUPDATE_HOUR
  AUTOUPDATE_MINUTE
  NODE_EXPORTER_PORT
  SILICON_EXPORTER_PORT
  ONDEMAND_EXPORTER_PORT
  SILICON_SAMPLE_INTERVAL_MS
  INSTALL_IMMICH
  INSTALL_DOCLING
  INSTALL_EXPORTERS
  INSTALL_TUI
  INSTALL_WATCHDOG
  WATCHDOG_PRESSURE_THRESHOLD
  WATCHDOG_AUTO_RESTORE
  INSTALL_MQTT
  MQTT_HOST
  MQTT_PORT
  MQTT_USER
  MQTT_PASS
  MQTT_TOPIC_PREFIX
  MQTT_DISCOVERY_PREFIX
  MQTT_PUBLISH_INTERVAL_SEC
  INSTALL_DASHBOARD
  DASHBOARD_PORT
  DASHBOARD_TOKEN
  INSTALL_REMOTE
  INSTALL_NOVNC
  NOVNC_PORT
  VNC_FILTER_PORT
  VNC_PASSWORD
  INSTALL_BESZEL
  BESZEL_HUB_URL
  BESZEL_KEY
  BESZEL_TOKEN
  BESZEL_LISTEN
  BESZEL_GPU_COLLECTOR
  INSTALL_PAPERLESS_OCR
  PAPERLESS_OCR_URL
  PAPERLESS_OCR_TOKEN
  PAPERLESS_OCR_LANGS
  PAPERLESS_OCR_RECMODE
  PAPERLESS_OCR_FONT
  PAPERLESS_OCR_DPI
  PAPERLESS_OCR_JPEG_Q
  PAPERLESS_OCR_TEXT_MIN_CHARS
  PAPERLESS_OCR_SMART_NAME
  PAPERLESS_OCR_ARCHIVE_RETENTION_DAYS
  PAPERLESS_OCR_INBOX
  PAPERLESS_OCR_ARCHIVE
  PAPERLESS_OCR_ERRORS
  PAPERLESS_OCR_TRIGGER_TAG
  PAPERLESS_OCR_TRIGGER_FORCE_TAG
  PAPERLESS_OCR_VLM_FORCE_TAG
  PAPERLESS_OCR_DONE_TAG
  PAPERLESS_OCR_SUPERSEDED_TAG
  PAPERLESS_OCR_DELETE_ORIGINAL
  PAPERLESS_OCR_POLL_SEC
  PAPERLESS_OCR_STABLE_SEC
  PAPERLESS_OCR_SMB_SHARE
  PAPERLESS_OCR_SMB_NAME
  PAPERLESS_OCR_DUPLEX_SUBDIR
  PAPERLESS_OCR_DUPLEX_TIMEOUT_SEC
  PAPERLESS_OCR_DUPLEX_REVERSE
  PAPERLESS_OCR_DUPLEX_AUTO
  PAPERLESS_OCR_DUPLEX_DROP_BLANK_BACKS
  PAPERLESS_OCR_BLANK_MAX_DARK
  PAPERLESS_OCR_JOB_QUIET_SEC
  PAPERLESS_OCR_BATCH_SUBDIR
  PAPERLESS_OCR_PAGE_CHECK
  PAPERLESS_OCR_CHECK_TAG
  PAPERLESS_OCR_ANALYZE_MODEL
  PAPERLESS_OCR_ANALYZE_RECMODE
  PAPERLESS_OCR_ANALYZE_DPI
  PAPERLESS_OCR_ANALYZE_LLM
  PAPERLESS_OCR_VLM_AUTO
  PAPERLESS_OCR_VLM_MODEL
  PAPERLESS_OCR_VLM_URL
  PAPERLESS_OCR_VLM_TAG
  PAPERLESS_OCR_VLM_MIN_CHARS
  PAPERLESS_OCR_VLM_MAX_TOKENS
  PAPERLESS_OCR_VLM_TIMEOUT_SEC
  PAPERLESS_OCR_PICTURE_DETECT
  PAPERLESS_OCR_PICTURE_TAG_PREFIX
  INSTALL_MEETINGS
  MEETINGS_PORT
  MEETINGS_DATA_DIR
  MEETINGS_SESSION_USER
  MEETINGS_DEVICE
  MEETINGS_LANGUAGE
  MEETINGS_CHUNK_SEC
  MEETINGS_REFINE_SEC
  MEETINGS_GAP_MIN
  MEETINGS_FINAL_PASS
  MEETINGS_SPEAKERS
  MEETINGS_AI
  MEETINGS_AI_MODEL
  MEETINGS_AI_CONTEXT
  MEETINGS_TRANSLATE
  MEETINGS_SUMMARY_MIN
  MEETINGS_MCP
  MEETINGS_MCP_TOKEN
  MEETINGS_MCP_REDACT
  MEETINGS_AUDIO_RETENTION_DAYS
  MEETINGS_KEEP_STEREO
  MEETINGS_ROOM_CAPTURE
  INSTALL_VOICETODO
  VOICETODO_PORT
  VOICETODO_BRIDGE_PORT
  VOICETODO_DATA_DIR
  VOICETODO_SESSION_USER
  VOICETODO_LIST
  VOICETODO_AI_MODEL
  VOICETODO_QUICK_MIN
  VOICETODO_ASSIGNEE_TAG
  VOICETODO_NUMBERING
  VOICETODO_LISTEN
  VOICETODO_DEVICE
  VOICETODO_WAKEWORD
  VOICETODO_WAKE_CUTOFF
  VOICETODO_TV_SECTOR
  VOICETODO_DIR_TOL
  VOICETODO_VOICE_SAME
  VOICETODO_AUDIO_OUT
  VOICETODO_VOICE
  VOICETODO_VOICE_DE
  VOICETODO_PAUSE_IN_CALLS
  VOICETODO_CALENDARS
  VOICETODO_PAPERLESS
  VOICETODO_HA_URL
  VOICETODO_HA_TOKEN
  VOICETODO_SEARCH_URL
  VOICETODO_CHAT_MODEL
  VOICETODO_BEEP
  VOICETODO_BEEP_END
  VOICETODO_BEEP_VOLUME
  VOICETODO_OUTPUT_VOLUME
  VOICETODO_USB_CONTROL
  INSTALL_DOCSEARCH
  DOCSEARCH_PORT
  DOCSEARCH_DATA_DIR
  DOCSEARCH_TOKEN
  DOCSEARCH_WORK_HOURS
  DOCSEARCH_ENRICH
  DOCSEARCH_EXCLUDE_TAGS
  AUTO_ACCEPT
)
# Bash-3.2 safe (macOS ships /bin/bash 3.2): lookup functions instead of
# associative arrays. Keep key order in CONFIG_KEYS above as the source of
# truth for iteration.
config_default() {
  case "$1" in
    TARGET_USER)                 echo mac ;;
    TARGET_HOME)                 echo /Users/mac ;;
    IMMICH_SESSION_USER)         echo colima-svc ;;
    IMMICH_ML_IMAGE)             echo ghcr.io/immich-app/immich-machine-learning ;;
    IMMICH_ML_IMAGE_TAG)         echo release ;;
    DOCLING_PROJECT_DIR)         echo /Users/mac/projects/docling-serve ;;
    IOGPU_WIRED_LIMIT_MB)        echo 30720 ;;
    INSTALL_MLX)                 echo 1 ;;
    VENV_DIR)                    echo /Users/mac/.macstudio-venvs ;;
    HF_CACHE_DIR)                echo /Users/mac/.cache/huggingface ;;
    ALIAS_MAIN)                  echo gemma4-26b-qat ;;
    MODEL_PIN_MAIN)              echo 1 ;;
    MAIN_BACKEND_PORT)           echo 18000 ;;
    LLM_REQUEST_TIMEOUT)         echo 3600 ;;
    TEXT_ENGINE)                 echo omlx ;;
    OMLX_REPO)                   echo https://github.com/jundot/omlx ;;
    OMLX_REPO_REF)               echo v0.8.7 ;;
    OMLX_PROJECT_DIR)            echo /Users/mac/projects/omlx ;;
    OMLX_MODEL_DIR)              echo /Users/mac/.cache/omlx-models ;;
    OMLX_MEMORY_GUARD_GB)        echo 30 ;;
    OMLX_SSD_CACHE_DIR)          echo /Users/mac/.cache/omlx-ssd-cache ;;
    OMLX_SSD_CACHE_MAX_SIZE)     echo 20GB ;;
    OMLX_HOT_CACHE_MAX_SIZE)     echo "" ;;
    OMLX_NATIVE_KERNELS)         echo 1 ;;
    OMLX_MAX_CONCURRENT_REQUESTS) echo 8 ;;
    OMLX_MAX_CONTEXT_WINDOW)     echo 65536 ;;
    OMLX_ACTIVATION_FP16)        echo 1 ;;
    OMLX_BIND_HOST)              echo 127.0.0.1 ;;
    OMLX_API_KEY)                echo "" ;;
    GEMMA_TOP_K)                 echo 64 ;;
    PRESET_ALIASES)              echo 1 ;;
    LITELLM_PORT)                echo 11434 ;;
    ALIAS_EMBED)                 echo bge-m3 ;;
    ALIAS_RERANK)                echo bge-reranker-v2-m3 ;;
    INSTALL_IMAGES)              echo 0 ;;
    IMAGES_PUBLIC_PORT)          echo 5005 ;;
    IMAGES_BACKEND_PORT)         echo 15005 ;;
    IDLE_TIMEOUT_IMAGES)         echo 900 ;;
    STARTUP_TIMEOUT_IMAGES)      echo 60 ;;
    MFLUX_MODEL)                 echo flux2-klein-4b ;;
    MFLUX_QUANTIZE)              echo 4 ;;
    MFLUX_STEPS)                 echo "" ;;
    MFLUX_MODEL_DIR)             echo /Users/mac/.cache/mflux-models ;;
    INSTALL_VOICE)               echo 0 ;;
    VOICE_PROJECT_DIR)           echo /Users/mac/projects/macos-speech-server ;;
    VOICE_REPO_REF)              echo 68d050ad27baf47dc32530dbc94b414ee30e0025 ;;
    VOICE_STT_MODEL)             echo ultra ;;
    VOICESTT_PUBLIC_PORT)        echo 5006 ;;
    VOICESTT_BACKEND_PORT)       echo 15006 ;;
    IDLE_TIMEOUT_VOICESTT)       echo -1 ;;
    STARTUP_TIMEOUT_VOICESTT)    echo 60 ;;
    VOICETTS_PUBLIC_PORT)        echo 5007 ;;
    VOICETTS_BACKEND_PORT)       echo 15007 ;;
    IDLE_TIMEOUT_VOICETTS)       echo 900 ;;
    STARTUP_TIMEOUT_VOICETTS)    echo 60 ;;
    VOICE_TTS_DEFAULT_VOICE)     echo "Katya (Enhanced)" ;;
    VOICE_WYOMING_PUBLIC_PORT)   echo 10300 ;;
    VOICE_WYOMING_BACKEND_PORT)  echo 15008 ;;
    ML_PUBLIC_PORT)              echo 3003 ;;
    ML_BACKEND_PORT)             echo 13003 ;;
    IMMICH_COLIMA_CPU)           echo 8 ;;
    IMMICH_COLIMA_MEMORY)        echo 6 ;;
    IMMICH_ML_MODEL_REVISION)    echo v2 ;;
    DOCLING_PUBLIC_PORT)         echo 5001 ;;
    DOCLING_BACKEND_PORT)        echo 15001 ;;
    IDLE_TIMEOUT_IMMICH)         echo 900 ;;
    IDLE_TIMEOUT_DOCLING)        echo 900 ;;
    STARTUP_TIMEOUT_IMMICH)      echo 60 ;;
    STARTUP_TIMEOUT_DOCLING)     echo 120 ;;
    AUTOUPDATE_WEEKDAY)          echo 6 ;;
    AUTOUPDATE_HOUR)             echo 6 ;;
    AUTOUPDATE_MINUTE)           echo 0 ;;
    NODE_EXPORTER_PORT)          echo 9100 ;;
    SILICON_EXPORTER_PORT)       echo 9101 ;;
    ONDEMAND_EXPORTER_PORT)      echo 9103 ;;
    SILICON_SAMPLE_INTERVAL_MS)  echo 10000 ;;
    INSTALL_IMMICH)              echo 0 ;;
    INSTALL_DOCLING)             echo 1 ;;
    INSTALL_EXPORTERS)           echo 0 ;;
    INSTALL_TUI)                 echo 1 ;;
    INSTALL_WATCHDOG)            echo 1 ;;
    WATCHDOG_PRESSURE_THRESHOLD) echo warn ;;
    WATCHDOG_AUTO_RESTORE)       echo 0 ;;
    INSTALL_MQTT)                echo 0 ;;
    MQTT_HOST)                   echo mqtt.home.arpa ;;
    MQTT_PORT)                   echo 1883 ;;
    MQTT_USER)                   echo "" ;;
    MQTT_PASS)                   echo "" ;;
    MQTT_TOPIC_PREFIX)           echo macstudio ;;
    MQTT_DISCOVERY_PREFIX)       echo homeassistant ;;
    MQTT_PUBLISH_INTERVAL_SEC)   echo 10 ;;
    INSTALL_DASHBOARD)           echo 1 ;;
    DASHBOARD_PORT)              echo 8090 ;;
    DASHBOARD_TOKEN)             echo "" ;;
    INSTALL_REMOTE)              echo 1 ;;
    INSTALL_NOVNC)               echo 1 ;;
    NOVNC_PORT)                  echo 6080 ;;
    VNC_FILTER_PORT)             echo 5901 ;;
    VNC_PASSWORD)                echo "" ;;
    INSTALL_BESZEL)              echo 0 ;;
    BESZEL_HUB_URL)              echo "" ;;
    BESZEL_KEY)                  echo "" ;;
    BESZEL_TOKEN)                echo "" ;;
    BESZEL_LISTEN)               echo 45876 ;;
    BESZEL_GPU_COLLECTOR)        echo macmon ;;
    INSTALL_PAPERLESS_OCR)       echo 0 ;;
    PAPERLESS_OCR_URL)           echo "" ;;
    PAPERLESS_OCR_TOKEN)         echo "" ;;
    PAPERLESS_OCR_LANGS)         echo ru-RU,en-US ;;
    PAPERLESS_OCR_RECMODE)       echo accurate ;;
    PAPERLESS_OCR_FONT)          echo "/System/Library/Fonts/Supplemental/Arial Unicode.ttf" ;;
    PAPERLESS_OCR_DPI)           echo 300 ;;
    PAPERLESS_OCR_JPEG_Q)        echo 75 ;;
    PAPERLESS_OCR_TEXT_MIN_CHARS) echo 50 ;;
    PAPERLESS_OCR_SMART_NAME)    echo 1 ;;
    PAPERLESS_OCR_ARCHIVE_RETENTION_DAYS) echo 30 ;;
    PAPERLESS_OCR_INBOX)         echo /Users/mac/paperless-ocr/inbox ;;
    PAPERLESS_OCR_ARCHIVE)       echo /Users/mac/paperless-ocr/originals ;;
    PAPERLESS_OCR_ERRORS)        echo /Users/mac/paperless-ocr/errors ;;
    PAPERLESS_OCR_TRIGGER_TAG)   echo ocr:apple ;;
    PAPERLESS_OCR_TRIGGER_FORCE_TAG) echo ocr:apple-force ;;
    PAPERLESS_OCR_VLM_FORCE_TAG) echo ocr:vlm-force ;;
    PAPERLESS_OCR_DONE_TAG)      echo ocr:done ;;
    PAPERLESS_OCR_SUPERSEDED_TAG) echo ocr:superseded ;;
    PAPERLESS_OCR_DELETE_ORIGINAL) echo 0 ;;
    PAPERLESS_OCR_POLL_SEC)      echo 60 ;;
    PAPERLESS_OCR_STABLE_SEC)    echo 90 ;;
    PAPERLESS_OCR_SMB_SHARE)     echo 0 ;;
    PAPERLESS_OCR_SMB_NAME)      echo inbox ;;
    PAPERLESS_OCR_DUPLEX_SUBDIR) echo duplex ;;
    PAPERLESS_OCR_DUPLEX_TIMEOUT_SEC) echo 1800 ;;
    PAPERLESS_OCR_DUPLEX_REVERSE) echo 1 ;;
    PAPERLESS_OCR_DUPLEX_AUTO)   echo 1 ;;
    PAPERLESS_OCR_DUPLEX_DROP_BLANK_BACKS) echo 1 ;;
    PAPERLESS_OCR_BLANK_MAX_DARK) echo 0.0003 ;;
    PAPERLESS_OCR_JOB_QUIET_SEC) echo 180 ;;
    PAPERLESS_OCR_BATCH_SUBDIR)  echo stapel ;;
    PAPERLESS_OCR_PAGE_CHECK)    echo 1 ;;
    PAPERLESS_OCR_CHECK_TAG)     echo scan:check ;;
    PAPERLESS_OCR_ANALYZE_MODEL) echo main-fast ;;
    PAPERLESS_OCR_ANALYZE_RECMODE) echo accurate ;;
    PAPERLESS_OCR_ANALYZE_DPI)   echo 150 ;;
    PAPERLESS_OCR_ANALYZE_LLM)   echo 1 ;;
    PAPERLESS_OCR_VLM_AUTO)      echo 1 ;;
    PAPERLESS_OCR_VLM_MODEL)     echo main-fast ;;
    PAPERLESS_OCR_VLM_URL)       echo "http://127.0.0.1:11434/v1/chat/completions" ;;
    PAPERLESS_OCR_VLM_TAG)       echo ocr:vlm ;;
    PAPERLESS_OCR_VLM_MIN_CHARS) echo 80 ;;
    PAPERLESS_OCR_VLM_MAX_TOKENS) echo 4000 ;;
    PAPERLESS_OCR_VLM_TIMEOUT_SEC) echo 300 ;;
    PAPERLESS_OCR_PICTURE_DETECT) echo 1 ;;
    PAPERLESS_OCR_PICTURE_TAG_PREFIX) echo bild: ;;
    INSTALL_MEETINGS)            echo 0 ;;
    MEETINGS_PORT)               echo 8765 ;;
    MEETINGS_DATA_DIR)           echo /Users/Shared/meetings ;;
    MEETINGS_SESSION_USER)       echo colima-svc ;;
    MEETINGS_DEVICE)             echo ReSpeaker ;;
    MEETINGS_LANGUAGE)           echo auto ;;
    MEETINGS_CHUNK_SEC)          echo 10 ;;
    MEETINGS_REFINE_SEC)         echo 60 ;;
    MEETINGS_GAP_MIN)            echo 10 ;;
    MEETINGS_FINAL_PASS)         echo 0 ;;
    MEETINGS_SPEAKERS)           echo 1 ;;
    MEETINGS_AI)                 echo 1 ;;
    MEETINGS_AI_MODEL)           echo main-fast ;;
    MEETINGS_AI_CONTEXT)         echo "" ;;
    MEETINGS_TRANSLATE)          echo "" ;;
    MEETINGS_SUMMARY_MIN)        echo 5 ;;
    MEETINGS_MCP)                echo 0 ;;
    MEETINGS_MCP_TOKEN)          echo "" ;;
    MEETINGS_MCP_REDACT)         echo "" ;;
    MEETINGS_AUDIO_RETENTION_DAYS) echo 30 ;;
    MEETINGS_KEEP_STEREO)        echo 1 ;;
    MEETINGS_ROOM_CAPTURE)       echo 1 ;;
    INSTALL_VOICETODO)           echo 0 ;;
    VOICETODO_PORT)              echo 8766 ;;
    VOICETODO_BRIDGE_PORT)       echo 18766 ;;
    VOICETODO_DATA_DIR)          echo /Users/Shared/voicetodo ;;
    VOICETODO_SESSION_USER)      echo colima-svc ;;
    VOICETODO_LIST)              echo "Дела" ;;
    VOICETODO_AI_MODEL)          echo main-fast ;;
    VOICETODO_QUICK_MIN)         echo 15 ;;
    VOICETODO_ASSIGNEE_TAG)      echo 1 ;;
    VOICETODO_NUMBERING)         echo 0 ;;
    VOICETODO_LISTEN)            echo 0 ;;
    VOICETODO_DEVICE)            echo ReSpeaker ;;
    VOICETODO_WAKEWORD)          echo okay_nabu ;;
    VOICETODO_WAKE_CUTOFF)       echo "" ;;
    VOICETODO_TV_SECTOR)         echo 30 ;;
    VOICETODO_DIR_TOL)           echo 50 ;;
    VOICETODO_VOICE_SAME)        echo 0.25 ;;
    VOICETODO_HA_URL)            echo "" ;;
    VOICETODO_HA_TOKEN)          echo "" ;;
    VOICETODO_SEARCH_URL)        echo "" ;;
    VOICETODO_CHAT_MODEL)        echo "" ;;
    VOICETODO_AUDIO_OUT)         echo "Mac Studio Speakers" ;;
    VOICETODO_VOICE)             echo "" ;;
    VOICETODO_VOICE_DE)          echo "Anna (Premium)" ;;
    VOICETODO_PAUSE_IN_CALLS)    echo 1 ;;
    VOICETODO_CALENDARS)         echo "" ;;
    VOICETODO_PAPERLESS)         echo 1 ;;
    VOICETODO_BEEP)              echo Glass ;;
    VOICETODO_BEEP_END)          echo Pop ;;
    VOICETODO_BEEP_VOLUME)       echo 5 ;;
    VOICETODO_OUTPUT_VOLUME)     echo 60 ;;
    VOICETODO_USB_CONTROL)       echo 1 ;;
    INSTALL_DOCSEARCH)           echo 0 ;;
    DOCSEARCH_PORT)              echo 8767 ;;
    DOCSEARCH_DATA_DIR)          echo /Users/Shared/docsearch ;;
    DOCSEARCH_TOKEN)             echo "" ;;
    DOCSEARCH_WORK_HOURS)        echo 9-19 ;;
    DOCSEARCH_ENRICH)            echo 1 ;;
    DOCSEARCH_EXCLUDE_TAGS)      echo "" ;;
    AUTO_ACCEPT)                 echo 0 ;;
    *)                           echo "" ;;
  esac
}

config_hint() {
  case "$1" in
    IOGPU_WIRED_LIMIT_MB)        echo "GPU wired memory ceiling in MB (28672–30720 on 32 GB; 2048 headroom for OS)" ;;
    INSTALL_MLX)                 echo "1 = install the MLX stack (oMLX — unified text+images+embed+rerank main + LiteLLM gateway) as the primary backend" ;;
    VENV_DIR)                    echo "Where the omlx/litellm Python venvs live (owned by TARGET_USER)" ;;
    HF_CACHE_DIR)                echo "HuggingFace model cache (HF_HOME) — where downloaded MLX models land" ;;
    ALIAS_MAIN)                  echo "Catalog id of the ONE active main/text model (manage via 'llm-models')" ;;
    MODEL_PIN_MAIN)              echo "1 = keep the main model permanently warm (agentic main load)" ;;
    MAIN_BACKEND_PORT)           echo "Internal port the text engine (oMLX) binds; LiteLLM fronts it" ;;
    LLM_REQUEST_TIMEOUT)         echo "Per-request timeout in seconds for the text engine + LiteLLM (default 3600 = 60 min; long docs/OCR)" ;;
    TEXT_ENGINE)                 echo "Engine serving 'main'/'embed'/'rerank': omlx (UNIFIED text+images+embed+rerank in ONE process, SSD paged-prefix-cache, continuous batching). The only supported engine" ;;
    OMLX_REPO)                   echo "Git URL of oMLX (jundot/omlx), cloned+editable-installed into OMLX_PROJECT_DIR" ;;
    OMLX_REPO_REF)               echo "Pinned oMLX tag (default v0.8.7, stable 2026-12-18 — three security fixes: GHSA-fg8r admin key without a key set, GHSA-9gf4 a chat_template inside chat_template_kwargs was rendered without the sandbox (now HTTP 400), GHSA-xw6q secrets in TRACE logs; Muse Glimmer 1.5 + DFlash-2 drafter support; same mlx/mlx-vlm/transformers as v0.8.5; model_settings.json version 4 upstream, our version-1 file still honoured. The tool_choice patch was re-based (v0.8.6 resolves the template tools before the json-instruction block), the fp16 patch applies unchanged. Sandbox on the M1 Max with gemma4-26b-qat + fp16: all smoke tests pass, forced tool calls 10/10 without thinking, extraction fields 35/36, vision 15/15. Production against production the same day (v0.8.5 at 16:50, v0.8.7 at 19:30): extraction 10.0/25.3/54.9 s -> 9.9/25.0/53.1 s at 5K/15K/30K, decode 63.7 -> 64.0 tok/s, 17K prefill 575 -> 608 tok/s, tool calls 18/18 and fields 106/108 both, forced tool calls 10/10 with and without thinking, gateway suites gw.py + gw2.py all pass — speed-neutral. Before that v0.8.5, stable 2026-12-04 — Qwen4 support, long-prompt admission and decode-headroom fixes, a slow SSD-cache read no longer freezes running requests, idle models stay wired, transformers 5.25; same mlx/mlx-vlm as v0.8.4; model_settings.json version 3 upstream, our version-1 file only logs a warning. Production against production on the M1 Max with gemma4-26b-qat + fp16: extraction 10.1/25.0/54.2 s vs 9.4/26.3/53.7 s on v0.8.4 at 5K/15K/30K, decode 63.5 vs 62.8 tok/s, 17K prefill 583 vs 557 tok/s, tool calls 18/18 — speed-neutral. Both local patches apply unchanged. Before that v0.8.4, stable 2026-11-26 — MLX 0.32.5 + mlx-vlm 0.8.1, NaN vision features are no longer cached (#5597), vision-cache and KV-cache keys carry the numerics revision; the rest of 0.8.3/0.8.4 is Inkling/Hy4/DeepSeek work. Sandbox on the M1 Max with gemma4-26b-qat, bf16: decode 60/45 tok/s short/17K, prefill 479 tok/s at 17K, extraction 11.8/32.7/68.3 s at 5K/15K/30K — same as v0.8.2. Native kernels must be rebuilt (make kernels, automatic). Before that v0.8.2, stable 2026-11-21 — speed-neutral on the M1 Max against v0.7.3 with gemma4-26b-qat, production against production: decode +2-4%, prefill 0-3% slower, long-document extraction within 3% at unchanged accuracy; a sandbox run without the SSD cache had suggested +5-8% prefill, which production did not confirm. New in the 0.8 line: tool-call parsing fixes, compiled-grammar cache capped at 1 GiB, reasoning_effort none/off = thinking off, five native kernel groups instead of four; a version-1 model_settings.json only logs a warning. The new scheduler default Concurrent Request Priority 'Balanced' changes nothing measurable for gemma4 here: a short request arriving 5 s into a 28K-token prefill still waits about 58 s for its first token, same as on v0.7.3. Before that v0.7.3, stable 2026-10-31 — back to stable-tag discipline after the v0.7.3rc1 RC exception of 2026-10-30 (after the v0.7.3.dev1 DEV-tag exception of 2026-10-24: +6-12% decode/prefill for gemma4 on M1 Max): Metal relaxed context-store timeout on pre-M5 Macs against 0000000e errors in long prefills, memory guard re-reads iogpu.wired_limit_mb, incomplete_tool_call error instead of raw text, per-model activation_fp16_enabled (M1/M2 "Float16 Activations", seeded via OMLX_ACTIVATION_FP16=1); v0.7.3 final adds the stuck-prefill-memory-guard fix and in-place batch KV cache updates) — bump deliberately + --apply, prefer STABLE tags (v0.6.0 made 'omlx serve' a pure multi-model --model-dir server — its serve subcommand DROPPED --model, which our wrapper never passed anyway — and added --memory-guard presets, our explicit --memory-guard-gb still wins; v0.6.3rc2 was the ONE deliberate RC exception 2026-08-21: oQ-quant support + Qwen ANE/CPU prefill groundwork for the planned Ornith-1.5 main switch; v0.6.4 pinned 2026-09-06 returns to stable-tag discipline — Qwen3.8-Flash-Next support + model-loading/continuous-batching fixes, tool_choice patch verified to still apply cleanly; v0.7.0 pinned 2026-10-10 — rebuilt memory guard (--memory-guard-gb unchanged), M1 Max native-decode threadgroup fix, mlx 0.32.2 + custom kernels built at pip install; expect one SSD-prefix-cache cold start per model after a bump)" ;;
    OMLX_PROJECT_DIR)            echo "Where ensure_omlx_project() clones+builds oMLX (git clone + pip install -e, one-time + on ref bump during --apply)" ;;
    OMLX_MODEL_DIR)              echo "--model-dir symlink farm (one <org>--<name> HF-repo entry per downloaded row) that makes every model — main AND embed/rerank — discoverable by the one resident oMLX process under its real HF repo name" ;;
    OMLX_MEMORY_GUARD_GB)        echo "oMLX's soft RAM ceiling (--memory-guard-gb) — matches the project's 30GB wired-memory hard rule. oMLX has no hard --max-kv-size-equivalent flag" ;;
    OMLX_SSD_CACHE_DIR)          echo "oMLX's paged-prefix SSD cache directory (--paged-ssd-cache-dir) — gives ~15x TTFT on repeated long prompts. Empty = disabled" ;;
    OMLX_SSD_CACHE_MAX_SIZE)     echo "Max size of the SSD paged-prefix cache (--paged-ssd-cache-max-size), e.g. 20GB" ;;
    OMLX_HOT_CACHE_MAX_SIZE)     echo "oMLX in-memory hot-cache max size (--hot-cache-max-size). Empty = oMLX default" ;;
    OMLX_NATIVE_KERNELS)         echo "1 = build oMLX's native Metal kernels (make kernels; needs full Xcode + 'xcodebuild -downloadComponent MetalToolchain' + cmake). Gives one shared Metal command queue for main+embed+rerank (no multi-model GPU hang, #4224). 0 = skip, delete built kernels → generic MLX paths" ;;
    OMLX_MAX_CONCURRENT_REQUESTS) echo "oMLX max concurrent in-flight requests (--max-concurrent-requests, continuous batching). Default 8" ;;
    OMLX_MAX_CONTEXT_WINDOW)     echo "Per-model context cap for the active main, pre-seeded into ~/.omlx/model_settings.json (NOT a CLI flag — oMLX has no --max-kv-size equivalent). Default 65536 (64K), preserving today's documented ceiling" ;;
    OMLX_ACTIVATION_FP16)        echo "1 = set activation_fp16_enabled for the active main in ~/.omlx/model_settings.json: oMLX recasts the checkpoint's bf16 scales/norms/embeddings to fp16 at load, because M1/M2 GPUs have no native bf16 (MLX emulates it). Only honoured while patches/omlx-fp16-keep-towers-bf16.patch is live — it keeps the vision tower in bf16 (unpatched, gemma4's vision pooler overflows fp16 and EVERY image request returns NaN, the 2026-11-02 incident). Measured on the M1 Max with gemma4-26b-qat on oMLX v0.8.4 2026-11-26: long-doc extraction 23-25% faster, prefill +29-33%, decode +5-7%, tool calls 18/18, images/prose unchanged. 0 = off (bf16). A change restarts oMLX on the next --apply. Not useful on M3+ (native bf16); cannot be combined with oMLX's MoE expert offload" ;;
    OMLX_BIND_HOST)              echo "--host oMLX binds. Default 127.0.0.1 (LiteLLM-only, matches every other backend in this repo). Set to 0.0.0.0 to also expose oMLX's own OpenAI/Anthropic/audio API + admin panel directly on the LAN (e.g. for a client that wants oMLX's native /v1/messages, not LiteLLM's translation) — do this ONLY after OMLX_API_KEY is set, since oMLX's inference routes have no auth at all otherwise" ;;
    OMLX_API_KEY)                echo "oMLX --api-key: required by every caller once set, INCLUDING LiteLLM's own local calls (render_litellm_config wires this same key into main/main-fast/embed/rerank's litellm_params automatically). Plaintext in this 644 conf — LAN-only, like VNC_PASSWORD/DASHBOARD_TOKEN. Empty = auto-generated on the next --apply; clear it + --apply to rotate" ;;
    GEMMA_TOP_K)                 echo "Gemma reference top_k for main/main-fast (default 64; Gemma's recommended sampling is temp 1.0 / top_p 0.95 / top_k 64). top_k is NOT a native OpenAI param so it rides in extra_body. 0/empty = off" ;;
    PRESET_ALIASES)              echo "1 = also expose the 'main-fast' preset alias (same loaded model as 'main' but thinking-OFF at the proxy — fast non-reasoning chat / tools / web / cron / email)" ;;
    LITELLM_PORT)                echo "Public gateway port apps use (/v1, /v1/messages). Default :11434 (the port Ollama-compatible clients expect)" ;;
    ALIAS_EMBED)                 echo "Catalog id of the embedding model (role=embed, engine omlx, served by the SAME process as main) -> LiteLLM alias 'embed'. empty = embeddings off" ;;
    ALIAS_RERANK)                echo "Catalog id of the reranker (role=rerank, engine omlx, served by the SAME process as main) -> LiteLLM alias 'rerank'. empty = rerank off" ;;
    INSTALL_IMAGES)              echo "1 = run the on-demand FLUX image-generation backend (mflux, MLX-native) exposed via LiteLLM as the 'image' alias for OpenWebUI's native Images feature. Opt-in (default 0) — NOT part of the model catalog (image generation doesn't fit the text/embed/rerank role system; see CLAUDE.md)" ;;
    IMAGES_PUBLIC_PORT)          echo "Public on-demand-proxy port for the images backend (default 5005)" ;;
    IMAGES_BACKEND_PORT)         echo "Internal port mflux-server.py binds (127.0.0.1 only, default 15005)" ;;
    IDLE_TIMEOUT_IMAGES)         echo "Seconds before the images backend sleeps (default 900); -1 = never sleep. Low idle cost either way — mflux-server.py holds no model in memory between requests" ;;
    STARTUP_TIMEOUT_IMAGES)      echo "Seconds the proxy waits for the images backend to report healthy after waking (default 60 — fast, since health is just 'is Flask up + is the quantized model on disk', not a model load)" ;;
    MFLUX_MODEL)                 echo "Image model for mflux (default flux2-klein-4b — FLUX.2 Klein 4B, ~7.75GB bf16, 30-40s per 1024px image on M1 Max, the practical FLUX.2 size for 32GB; mflux auto-selects its separate mflux-generate-flux2 CLI from the flux2- prefix). FLUX.1 alternatives: dev (gated on HF; 2026-07 measurements: 4-bit quality-safe at 28.35 of 32GB combined, 8-bit closer to bf16 but degrades main to 17 tok/s + ~3GB swap spike during generation) or schnell (ungated, faster, more artifacts). flux2-klein-9b is UNFIT for 32GB — measured 2026-08: ~29GB at fp16, 180-240s per image, bandwidth-bound (see CLAUDE.md)" ;;
    MFLUX_QUANTIZE)              echo "mflux quantization bits: 3,4,5,6, or 8 (default 4). Lower = smaller/faster/safer alongside main, higher = closer to full bf16 quality. See MFLUX_MODEL hint for the FLUX.1-dev 4 vs 8 bit measurements" ;;
    MFLUX_STEPS)                 echo "Inference steps per image; empty = model default (schnell=4, dev=20, flux2-klein=4)" ;;
    MFLUX_MODEL_DIR)             echo "Where ensure_mflux_model() saves the pre-quantized checkpoint (mflux-save, one-time during --apply). Subdirectory name is <MFLUX_MODEL>-q<MFLUX_QUANTIZE>" ;;
    INSTALL_VOICE)               echo "1 = run two on-demand voice backends exposed via LiteLLM as 'stt'/'tts' aliases for OpenWebUI's native voice input/output: Speech-to-Text via FluidAudio's macos-speech-server (Parakeet, Apple Neural Engine — measured zero GPU contention with the resident main LLM) and Text-to-Speech via macOS's own 'say' (faster and bug-free vs. macos-speech-server's bundled TTS, see CLAUDE.md). Opt-in (default 0) — NOT part of the model catalog, same reasoning as INSTALL_IMAGES" ;;
    VOICE_PROJECT_DIR)           echo "Where ensure_voice_project() clones+builds FluidAudio's macos-speech-server (git clone + swift build -c release, one-time during --apply, several minutes)" ;;
    VOICE_REPO_REF)              echo "Pinned macos-speech-server commit — full 40-char SHA so it stays fetchable (default = upstream HEAD as of 2026-12-07, 68d050a: verbose_json segments now carry the 'tokens' key that OpenAI client libraries require — always an empty list, Parakeet's token ids are not Whisper's; FluidAudio stays 0.17.7 via Package.resolved; test build in a separate clone 2026-12-19: DE/RU transcription unchanged. Before that bec2344, 2026-11-18: the stt 'language' form field is now honoured as a script filter — ISO 639-1 code of a loaded-model language such as de/ru/en, or omitted/'auto'; anything else, e.g. 'de-DE', is rejected with HTTP 400 instead of being ignored — and verbose_json reports the detected language; before that cce7baf, 2026-11-02: FluidAudio 0.17.7 + Parakeet Ultra, Qwen3 STT engine removed; includes the Wyoming close-on-EOF fix #42 and GET /health). Same pin discipline as OMLX_REPO_REF; bump deliberately + --apply. Any local patches/macos-speech-server-*.patch must still apply — if upstream merges an equivalent fix, retire the patch instead of fighting the conflict (done 2026-09-16 for Wyoming-languages, 2a03e7d, and 2026-10-30 for Wyoming close-on-EOF, #42)" ;;
    VOICE_STT_MODEL)             echo "Parakeet model for stt + the Wyoming/Home-Assistant STT: ultra (default since 2026-11-06 — post-trained v3, same 25 languages and speed, lower WER, ~630 MB downloaded on first start) | v3 (Parakeet TDT 0.6B v3, multilingual) | v2 (English-only). Upstream rejects any other value at startup, so setup.sh falls back to v3 with a warning" ;;
    VOICESTT_PUBLIC_PORT)        echo "Public on-demand-proxy port for the Speech-to-Text backend (default 5006)" ;;
    VOICESTT_BACKEND_PORT)       echo "Internal port the speech-server binary binds (127.0.0.1 only, default 15006)" ;;
    IDLE_TIMEOUT_VOICESTT)       echo "Seconds before the STT backend sleeps; default -1 = never sleep. Deliberately kept warm — this backend is shared by TWO independent on-demand proxies (com.local.voicestt.proxy for LiteLLM's 'stt' HTTP alias, com.local.voicewyoming.proxy for Home Assistant), and letting either one auto-sleep it would fight the other's wake cycle. Small footprint either way (~200MB Parakeet model)" ;;
    STARTUP_TIMEOUT_VOICESTT)    echo "Seconds the proxy waits for the STT backend to report healthy after waking (default 60)" ;;
    VOICETTS_PUBLIC_PORT)        echo "Public on-demand-proxy port for the Text-to-Speech backend (default 5007)" ;;
    VOICETTS_BACKEND_PORT)       echo "Internal port say-tts-server.py binds (127.0.0.1 only, default 15007)" ;;
    IDLE_TIMEOUT_VOICETTS)       echo "Seconds before the TTS backend sleeps (default 900); -1 = never sleep. Near-zero idle cost either way — say-tts-server.py holds no model in memory between requests" ;;
    STARTUP_TIMEOUT_VOICETTS)    echo "Seconds the proxy waits for the TTS backend to report healthy after waking (default 60 — fast, 'say' needs no model load)" ;;
    VOICE_TTS_DEFAULT_VOICE)     echo "macOS voice name passed to 'say' when a request omits 'voice' (default 'Katya (Enhanced)' — Russian, chosen 2026-07 in an A/B listening test). Also used as the Wyoming/Home-Assistant TTS voice (avspeech.default_voice in speech-server.yaml). NOT installed on a fresh macOS and has no headless install path — see CLAUDE.md/INTEGRATIONS.md for the one-time manual System Settings > Accessibility > VoiceOver > Open VoiceOver Utility > Speech > Voices step. Falls back to whatever 'say -v <name>' recognizes; already-installed voices (e.g. plain 'Milena') work with zero setup" ;;
    VOICE_WYOMING_PUBLIC_PORT)   echo "Public port for Home Assistant's native Wyoming-protocol voice integration (default 10300, the Wyoming ecosystem convention) — one port carries BOTH STT and TTS, auto-discovered by HA. Shares the SAME backend as 'stt' (com.local.voicestt.serve), just a second proxy in front of it" ;;
    VOICE_WYOMING_BACKEND_PORT)  echo "Internal Wyoming port the speech-server binary binds (127.0.0.1 only, default 15008)" ;;
    IDLE_TIMEOUT_IMMICH)         echo "Seconds before immich-ml backend is put to sleep" ;;
    IMMICH_COLIMA_CPU)           echo "vCPUs for the Colima VM that runs immich-ml (default 8 = every P-core on the M1 Max target hardware). Passed to 'colima start --cpu', and ALSO drives MACHINE_LEARNING_MODEL_INTRA_OP_THREADS on the container itself (ensure_immich_ml_container derives it from this same value — see CLAUDE.md for why a bare vCPU bump alone doesn't raise CPU utilization)" ;;
    IMMICH_COLIMA_MEMORY)        echo "RAM in GiB for the Colima VM that runs immich-ml (default 6, raised from colima's stock 2GB on 2026-07-29 — that default OOM-killed the ONNX worker mid-load once a larger CLIP model was selected; see CLAUDE.md). Passed to 'colima start --memory'" ;;
    IMMICH_ML_MODEL_REVISION)    echo "MACHINE_LEARNING_MODEL_REVISION for the immich-ml container (default 'v2' = Immich v3.3's re-exported, optimized models: faster and less RAM, CPU included; numerically equivalent to the old ones, so switching needs NO re-index; upstream will make v2 the default later). Empty = image default. A change recreates the container on the next --apply (models re-download into the immich-model-cache volume once)" ;;
    IMMICH_SESSION_USER)         echo "Dedicated, non-admin macOS account that auto-logs-in so Colima's own LaunchAgent (registered via 'brew services start colima') has a GUI/Aqua session to bootstrap into after a cold boot. Created + auto-login configured manually (sysadminctl), not by --apply — see CLAUDE.md. com.local.immich.ml's plist runs as this user (UserName), so it talks to THIS user's colima docker socket, not TARGET_USER's" ;;
    IMMICH_ML_IMAGE)             echo "Official Immich machine-learning image (ghcr.io/immich-app/immich-machine-learning). Replaces the old immich-ml-metal MLX fork — CPU-only on Apple Silicon (no Metal/Vulkan hwaccel tag exists for this image; confirmed with Immich maintainers), but the fork couldn't load Immich's multilingual (NLLB-CLIP) search models at all, so this is required for non-English Smart Search regardless of performance" ;;
    IMMICH_ML_IMAGE_TAG)         echo "Tag suffix for IMMICH_ML_IMAGE (default 'release' = latest stable, matching Immich's own compose convention). DELIBERATELY floating (the one unpinned tool): the ML image must track the Portainer-managed Immich SERVER version on the other host — a pin here would silently desync on the next server update. Re-pulled on every --apply AND by the weekly autoupdate (--update-immich-ml); the container is recreated only when the image ID actually changed. No -cuda/-rocm/-openvino/-armnn/-rknn variant applies on Apple Silicon — plain CPU" ;;
    IDLE_TIMEOUT_DOCLING)        echo "Seconds before docling-serve backend is put to sleep" ;;
    AUTOUPDATE_WEEKDAY)          echo "launchd weekday: 0=Sun 1=Mon … 6=Sat" ;;
    AUTO_ACCEPT)                 echo "1 = skip all 'press Enter to proceed' prompts in TUI" ;;
    INSTALL_TUI)                 echo "Install mactop + macmon (live TUI for GPU/ANE/CPU/power; needs sudo)" ;;
    WATCHDOG_PRESSURE_THRESHOLD) echo "warn | critical — when watchdog offloads optional services" ;;
    SILICON_SAMPLE_INTERVAL_MS)  echo "Silicon sampler cadence in ms (default 10000). macmon averages over the interval — match the MQTT/Prometheus cadence; longer = less load AND more representative values" ;;
    INSTALL_MQTT)                echo "1 = run the MQTT bridge (publishes runtime data + Home Assistant autodiscovery; lets HA switch the main model). Needs MQTT_HOST set" ;;
    MQTT_HOST)                   echo "MQTT broker host/IP for the bridge (e.g. mqtt.home.arpa). Empty = bridge idles" ;;
    MQTT_PORT)                   echo "MQTT broker port (default 1883, plain TCP — home network)" ;;
    MQTT_USER)                   echo "MQTT username (empty = anonymous). Stored plaintext in this 644 conf — use a dedicated low-privilege broker user" ;;
    MQTT_PASS)                   echo "MQTT password (empty = none). Plaintext in this 644 conf; avoid \$ and quote if it has spaces" ;;
    MQTT_TOPIC_PREFIX)           echo "Base topic for state/command (default 'macstudio' -> macstudio/state, macstudio/model/set)" ;;
    MQTT_DISCOVERY_PREFIX)       echo "Home Assistant MQTT discovery prefix (default 'homeassistant' — match HA's mqtt integration setting)" ;;
    MQTT_PUBLISH_INTERVAL_SEC)   echo "Seconds between fast telemetry publishes (power/status/model; default 10). Version/update checks run every 6 h" ;;
    INSTALL_DASHBOARD)           echo "1 = run the web dashboard (browser control of models / services / settings / logs / telemetry) on :8090. Token-protected; the SSH TUI stays fully authoritative" ;;
    DASHBOARD_PORT)              echo "Public port the web dashboard binds (default 8090)" ;;
    DASHBOARD_TOKEN)             echo "Web-dashboard access token (browser login + 'Authorization: Bearer' for curl). Plaintext in this 644 conf — LAN-only, like MQTT_PASS. Empty = auto-generated on the next --apply; clear it + --apply to rotate (logs out all browsers)" ;;
    INSTALL_REMOTE)              echo "1 = enable macOS built-in Screen Sharing (VNC on :5900) so you can control the headless desktop from a VNC client. Sets a legacy VNC password (VNC_PASSWORD). Also starts com.local.vncfilter on VNC_FILTER_PORT — connect Windows VNC clients (RealVNC/TightVNC) there, NOT :5900, for password-only login (macOS offers its Apple/ARD account auth FIRST on :5900, which prompts for a real macOS username+password instead). One-way: toggling to 0 does NOT disable Screen Sharing (turn it off in System Settings, or 'kickstart -deactivate')" ;;
    INSTALL_NOVNC)               echo "1 = also run the tiny browser VNC bridge (noVNC via websockify, ~30 MB) on NOVNC_PORT, so you can control the desktop from any browser at http://<mac>:<port>/vnc.html with NO client install. Needs INSTALL_REMOTE=1 (it bridges through VNC_FILTER_PORT, not :5900 directly — noVNC's Apple/ARD auth path needs WebCrypto, unavailable over plain HTTP). Uses the same VNC_PASSWORD" ;;
    NOVNC_PORT)                  echo "Public HTTP port the noVNC browser bridge binds (default 6080). Open http://<mac>:6080/vnc.html" ;;
    VNC_FILTER_PORT)             echo "Port for com.local.vncfilter (default 5901): a tiny proxy in front of :5900 that strips macOS' Apple/ARD auth offer from the RFB handshake, leaving only VNC-password auth. Point Windows VNC clients AND the noVNC bridge here instead of :5900 so both use the single shared VNC_PASSWORD" ;;
    VNC_PASSWORD)                echo "Screen Sharing / VNC password (max 8 chars — legacy VNC/DES limit). Plaintext in this 644 conf — LAN-only, like MQTT_PASS. Empty = auto-generated (8 random chars) on the next --apply; used by both the Windows VNC client and the browser (noVNC), both connecting via VNC_FILTER_PORT" ;;
    INSTALL_BESZEL)              echo "1 = run the Beszel monitoring agent (brew henrygd/beszel/beszel-agent) as a ROOT LaunchDaemon, so it reports to the hub from boot without anyone logged in (brew services would only run while TARGET_USER is logged in). Connects OUT to BESZEL_HUB_URL. Needs BESZEL_HUB_URL/KEY/TOKEN set" ;;
    BESZEL_HUB_URL)              echo "Beszel hub URL (e.g. http://vm.home.arpa:8090). Empty = agent refuses to start" ;;
    BESZEL_KEY)                  echo "The hub's public SSH key (ssh-ed25519 AAAA…), from the hub's 'Add system' dialog. Quote it — it contains a space" ;;
    BESZEL_GPU_COLLECTOR)        echo "Apple-Silicon GPU source for Beszel (agent env GPU_COLLECTOR): macmon (default; GPU usage/power/temp, brew macmon) or powermetrics (needs root — the agent is root). Empty = no GPU stats. Beszel has NO ANE metric" ;;
    BESZEL_TOKEN)                echo "Beszel universal/system token for self-registration. Plaintext in this 644 conf — LAN-only, like MQTT_PASS. After the first registration the agent keeps its fingerprint in /var/macstudio/beszel, so a disabled universal token does not break it" ;;
    BESZEL_LISTEN)               echo "Port the Beszel agent also listens on for the hub's SSH fallback (default 45876)" ;;
    INSTALL_PAPERLESS_OCR)       echo "1 = run the Apple-Vision searchable-PDF worker for paperless-ngx (gateway inbox + tag-triggered retro-fix). Opt-in (default 0): needs PAPERLESS_OCR_URL + _TOKEN" ;;
    PAPERLESS_OCR_URL)           echo "Base URL of your paperless-ngx (e.g. http://paperless.home.arpa:8000). Empty = worker idles" ;;
    PAPERLESS_OCR_TOKEN)         echo "paperless-ngx API token (Settings -> API token). Plaintext in this 644 conf — LAN-only, like MQTT_PASS. Empty = worker idles" ;;
    PAPERLESS_OCR_LANGS)         echo "Apple Vision recognition languages, comma-separated BCP-47 (e.g. ru-RU,en-US). Multiple allowed (unlike ocrmypdf-appleocr)" ;;
    PAPERLESS_OCR_RECMODE)       echo "Vision recognition level: accurate (default) or fast. NOT 'livetext' (VisionKit, crashes headless under launchd)" ;;
    PAPERLESS_OCR_FONT)          echo "Path to a Unicode/Cyrillic-capable TTF embedded for the invisible text layer (default: macOS 'Arial Unicode.ttf')" ;;
    PAPERLESS_OCR_DPI)           echo "Render DPI for OCR (default 300 = match a typical scanner; verified: 300 fixes small-text errors that 200 misses, same speed). Above the scan's native DPI only bloats the file — no quality gain" ;;
    PAPERLESS_OCR_JPEG_Q)        echo "JPEG quality (1-100) of the embedded page image in the output PDF (default 75)" ;;
    PAPERLESS_OCR_TEXT_MIN_CHARS) echo "Digital-born detection: a PDF with at least this many text chars/page is passed through UNTOUCHED (no re-OCR); below it = treated as a scan and OCR'd. Default 50" ;;
    PAPERLESS_OCR_SMART_NAME)    echo "1 = after OCR, ask the LLM for a short descriptive name from the text and use it as the paperless title AND the archived-original filename (instead of 'SCN_0001'). 0 = keep the scanner's filename. Adds one quick LLM call per document" ;;
    PAPERLESS_OCR_ARCHIVE_RETENTION_DAYS) echo "Delete archived original scans older than this many days (default 30; 0 = keep forever). The searchable copy already lives in paperless — this only trims the local pristine-scan safety net" ;;
    PAPERLESS_OCR_INBOX)         echo "Gateway watch folder: drop PDFs/images here -> OCR'd + uploaded to paperless" ;;
    PAPERLESS_OCR_ARCHIVE)       echo "Where pristine originals are kept after the gateway processes them" ;;
    PAPERLESS_OCR_ERRORS)        echo "Where the gateway moves files it failed to OCR/upload" ;;
    PAPERLESS_OCR_TRIGGER_TAG)   echo "Retro-fix trigger: existing paperless docs with this tag get re-OCR'd with Apple Vision — but SKIPPED if they already have a text layer (safe to mass-tag). Use the -force tag to re-OCR anyway" ;;
    PAPERLESS_OCR_TRIGGER_FORCE_TAG) echo "Retro-fix FORCE trigger (Apple Vision): re-OCR even if the doc already has text — the only way to replace an existing (e.g. Tesseract mojibake) layer. Default ocr:apple-force" ;;
    PAPERLESS_OCR_VLM_FORCE_TAG) echo "Retro-fix FORCE trigger (Gemma-4 VLM): re-OCR with the VLM even if the doc already has text (handwriting/math). Default ocr:vlm-force" ;;
    PAPERLESS_OCR_DONE_TAG)      echo "Tag applied to the new searchable copy after retro-fix" ;;
    PAPERLESS_OCR_SUPERSEDED_TAG) echo "Tag applied to the OLD document after a retro-fix copy is created" ;;
    PAPERLESS_OCR_DELETE_ORIGINAL) echo "1 = delete the old paperless doc after retro-fix (default 0 = keep it, tagged superseded)" ;;
    PAPERLESS_OCR_POLL_SEC)      echo "Retro-fix poll interval in seconds (gateway polls every min(10,this))" ;;
    PAPERLESS_OCR_STABLE_SEC)    echo "Gateway waits until an inbox file is unmodified AND not held open (SMB) for this many seconds before OCR — prevents processing half-scanned files. Raise if your scanner pauses long between pages (default 90)" ;;
    PAPERLESS_OCR_SMB_SHARE)     echo "1 = --apply enables macOS File Sharing (smbd) and shares the inbox folder over SMB (no guest) so a network scanner can drop files in. Default 0 (off). Toggling back to 0 does NOT remove the share (do that with 'sudo sharing -r <name>')" ;;
    PAPERLESS_OCR_SMB_NAME)      echo "SMB share name for the inbox folder (Windows: \\\\<mac>\\<name>). Default 'inbox'" ;;
    PAPERLESS_OCR_DUPLEX_SUBDIR) echo "Inbox subfolder for double-sided jobs: scan the fronts, flip, scan the backs — ALL files here form ONE document (jam-split fragments just add up); fronts/backs are split by page count (for simplex ADFs). Default 'duplex'" ;;
    PAPERLESS_OCR_DUPLEX_TIMEOUT_SEC) echo "If a SINGLE file waits alone in the duplex folder this long, treat it as single-sided (the backs pass never came). Default 1800 (30 min)" ;;
    PAPERLESS_OCR_DUPLEX_REVERSE) echo "1 = reverse the backs (as a whole) when interleaving (normal after flipping the stack). Set 0 if pages come out mis-ordered" ;;
    PAPERLESS_OCR_DUPLEX_AUTO)   echo "1 = the unambiguous duplex case (exactly 2 files, equal page counts) merges by itself after the quiet time; 0 = every duplex job waits for a dashboard confirmation. Anything ambiguous (3+ files, unequal counts) ALWAYS waits in the dashboard with a proposal" ;;
    PAPERLESS_OCR_DUPLEX_DROP_BLANK_BACKS) echo "1 = drop blank back pages when interleaving a duplex job (single-sided sheets in a double-sided stack). Threshold: PAPERLESS_OCR_BLANK_MAX_DARK" ;;
    PAPERLESS_OCR_BLANK_MAX_DARK) echo "Fraction of dark pixels (50 dpi, 5% margin cut) BELOW which a back page counts as blank. Default 0.0003 (=0.03%): a short 10-pt line measures ~0.0005, a full line ~0.0025, dust/speckle ~0.0001. Keep it LOW — a kept blank page is harmless, a dropped signature is not" ;;
    PAPERLESS_OCR_JOB_QUIET_SEC) echo "Quiet time after the NEWEST file in a duplex/stapel job folder before the job runs automatically — long enough to clear a paper jam and re-scan the rest. A dashboard confirmation ignores it. Default 180" ;;
    PAPERLESS_OCR_BATCH_SUBDIR)  echo "Inbox subfolder for single-sided multi-file jobs (e.g. a jam-split scan): every file here is concatenated into ONE document after the quiet time. Default 'stapel'" ;;
    PAPERLESS_OCR_PAGE_CHECK)    echo "1 = after OCR compare the page numbers printed on the pages ('Seite 3 von 18', 'Page 3 of 18', footer numbers) with the physical order; a mis-assembled or truncated scan is uploaded TAGGED (see _CHECK_TAG), never blocked" ;;
    PAPERLESS_OCR_CHECK_TAG)     echo "Paperless tag put on documents the page-number check flagged (open the doc, check order/completeness, remove the tag). Default scan:check" ;;
    PAPERLESS_OCR_ANALYZE_MODEL) echo "Gateway alias for the page editor's KI-Vorschlag text call (document boundaries + positions of pages without a printed number). Default main-fast" ;;
    PAPERLESS_OCR_ANALYZE_RECMODE) echo "Apple Vision level for the KI-Vorschlag orientation/number pass: accurate (default, all languages, ~1 s per orientation and page) or fast (en/fr/it/de/es/pt ONLY — falls back to accurate when LANGS has e.g. ru-RU)" ;;
    PAPERLESS_OCR_ANALYZE_DPI)   echo "Render DPI for the KI-Vorschlag pass (default 150 — enough for page numbers and orientation, 4x cheaper than the 300-dpi OCR)" ;;
    PAPERLESS_OCR_ANALYZE_LLM)   echo "1 = the KI-Vorschlag also asks the LLM for document boundaries and the place of unnumbered pages (one call, ~7 s for 28 pages); 0 = Vision only (orientation + printed page numbers)" ;;
    PAPERLESS_OCR_VLM_AUTO)      echo "1 = auto-fallback to the vision LLM when Apple Vision reads suspiciously little (handwriting/forms). 0 = only the '$(config_default PAPERLESS_OCR_VLM_TAG)' tag / '_vlm' filename force it. Benchmark: Vision wins on print, VLM on handwriting/math, VLMs loop on dense tables (docs/ocr-benchmark.md)" ;;
    PAPERLESS_OCR_VLM_MODEL)     echo "Gateway model alias for the VLM fallback route (default main-fast = Gemma-4, thinking-off). Reads handwriting/math; no per-word boxes (full-page invisible layer)" ;;
    PAPERLESS_OCR_VLM_URL)       echo "LiteLLM gateway chat-completions URL for the VLM route (default http://127.0.0.1:11434/v1/chat/completions). Empty = VLM route off" ;;
    PAPERLESS_OCR_VLM_TAG)       echo "Retro-fix tag that routes a doc to the Gemma-4 VLM (default ocr:vlm) — but SKIPPED if it already has text; use ocr:vlm-force to re-OCR anyway. Inbox files: '_vlm' in the filename picks the VLM route" ;;
    PAPERLESS_OCR_VLM_MIN_CHARS) echo "Auto-fallback threshold: if Apple Vision yields fewer than this many text chars/page, re-OCR with the VLM (default 80). Raise if blank/near-blank scans wrongly trigger the VLM" ;;
    PAPERLESS_OCR_VLM_MAX_TOKENS) echo "Max tokens for the VLM transcription per page (default 4000)" ;;
    PAPERLESS_OCR_VLM_TIMEOUT_SEC) echo "HTTP timeout (seconds) for a VLM page request (default 300; a big model can be slow)" ;;
    PAPERLESS_OCR_PICTURE_DETECT) echo "1 = when Apple Vision reads (almost) nothing, one VLM call checks whether the page is a picture (drawing/painting, photo, graphic). A picture gets a short title, an invisible 'Bildbeschreibung' text layer and a tag; documents (handwriting) take the VLM route as before. 0 = off" ;;
    PAPERLESS_OCR_PICTURE_TAG_PREFIX) echo "Tag prefix for detected pictures (default bild: -> bild:zeichnung, bild:foto, bild:grafik). Map them to a document type / person with a paperless workflow" ;;
    INSTALL_MEETINGS)            echo "1 = meeting recorder: records the USB mic (MEETINGS_DEVICE) whenever it is plugged in, transcribes it live with the stt backend (needs INSTALL_VOICE=1) and serves the transcripts on MEETINGS_PORT. Opt-in (default 0). One-time: click Allow on the microphone prompt on the Mac screen (VNC) after the first --apply" ;;
    MEETINGS_PORT)               echo "Web page + API of the meeting recorder (default 8765): http://<mac>:8765/. LAN, no login — like the gateway" ;;
    MEETINGS_DATA_DIR)           echo "Where audio chunks, transcripts and meeting audio live (default /Users/Shared/meetings — shared by TARGET_USER and MEETINGS_SESSION_USER)" ;;
    MEETINGS_SESSION_USER)       echo "Auto-login account whose GUI session runs the capture agent (default colima-svc, same account as IMMICH_SESSION_USER). macOS only grants microphone access to a GUI session, never over SSH or to a LaunchDaemon" ;;
    MEETINGS_DEVICE)             echo "Part of the audio input's name to record from (default ReSpeaker; see: ffmpeg -f avfoundation -list_devices true -i '')" ;;
    MEETINGS_LANGUAGE)           echo "Default transcription language: a two-letter code of Parakeet's 25 languages (en, de, ru, …) or auto. Changeable on the web page (default auto)" ;;
    MEETINGS_CHUNK_SEC)          echo "Length of the recorded chunks = delay of the live text in seconds (default 10). Shorter = faster live text, more cut words between chunks (the final pass fixes those)" ;;
    MEETINGS_REFINE_SEC)         echo "Live text comes as a quick draft per chunk (grey on the page); every this many seconds of speech the drafts are transcribed again as one block with full context and replaced (default 60; 0 = drafts only). The final pass still re-does the whole meeting" ;;
    MEETINGS_GAP_MIN)            echo "A meeting ends after this many minutes without speech (default 10); the next speech starts a new one" ;;
    MEETINGS_FINAL_PASS)         echo "1 = after a meeting ends, transcribe its whole audio once more in one piece (replaces the text, so corrections/translation/summary are redone). Default 0: the refined blocks already end in pauses and are the final text" ;;
    MEETINGS_AI)                 echo "1 = AI layer through the local gateway (needs INSTALL_MLX): corrects misheard words (changes marked on the page, original kept), translates (MEETINGS_TRANSLATE), writes a live summary and checks the user's own goals/questions (default 1)" ;;
    MEETINGS_AI_MODEL)           echo "Gateway alias for the AI layer (default main-fast = the main model without thinking)" ;;
    MEETINGS_AI_CONTEXT)         echo "What the meetings are about, one phrase — steers corrections and summaries (e.g. 'a paediatric nephrology study meeting'). Empty = 'a work meeting'" ;;
    MEETINGS_TRANSLATE)          echo "Two-letter language for the live translation column + the second summary (e.g. ru, de). Empty = no translation" ;;
    MEETINGS_MCP)                echo "1 = MCP endpoint http://<mac>:MEETINGS_PORT/mcp for agents on the LAN (token below): list meetings, anonymised briefs, project overview, questions — never transcripts, names become roles, private matters are left out. Opt-in (default 0). The web page has no login on purpose (LAN only)" ;;
    MEETINGS_MCP_TOKEN)          echo "Bearer token for the MCP endpoint. Empty = auto-generated on the next --apply when MEETINGS_MCP=1. Plaintext in this 644 conf — LAN-only, like DASHBOARD_TOKEN" ;;
    MEETINGS_MCP_REDACT)         echo "Extra words the MCP answers must never contain, comma-separated (e.g. names of patients, partners or places). Speaker names and names the AI finds are redacted automatically" ;;
    MEETINGS_SUMMARY_MIN)        echo "Minutes between live summary updates while a meeting runs (default 5); a final one is written at the end" ;;
    MEETINGS_SPEAKERS)           echo "1 = label who speaks (Speaker 1, 2, …) with FluidAudio's offline diarization on the Neural Engine — re-run over the whole meeting after every refine and at the end (measured ~90x real time). Builds the fluidaudiocli once from the FluidAudio version the stt server uses. 0 = no labels (default 1)" ;;
    MEETINGS_AUDIO_RETENTION_DAYS) echo "Delete a meeting's audio.flac after this many days (default 30; 0 = keep forever). Transcripts are kept" ;;
    MEETINGS_KEEP_STEREO)        echo "1 = calls from the capture apps also keep both channels separately (stereo.flac in the meeting folder: left = microphone, right = call audio) — to tune the echo suppression and re-mix later. Deleted with the meeting and after MEETINGS_AUDIO_RETENTION_DAYS like audio.flac; not downloadable. Set 0 once the echo handling is reliable (default 1)" ;;
    MEETINGS_ROOM_CAPTURE)       echo "1 = also record the USB room microphone (MEETINGS_DEVICE) on this Mac whenever it is plugged in (capture agent in the auto-login session). 0 = never touch any microphone here: meetings come only from the capture apps on PCs/Macs (/api/ingest) — e.g. when the USB mic serves something else (default 1)" ;;
    INSTALL_VOICETODO)           echo "1 = voice to-do list: keeps one Apple Reminders list (VOICETODO_LIST) sorted by urgency/effort with the local LLM — tasks come from Home Assistant (Voice PE, HA app) over a LAN API, and entries made by Siri/typing are assessed afterwards. Needs INSTALL_MLX, iCloud Reminders switched on in VOICETODO_SESSION_USER's account and one Allow click (VNC) for VoiceTodo.app" ;;
    VOICETODO_PORT)              echo "LAN API of the voice to-do service (default 8766): POST /api/command|add|done|undo, GET /api/next|list|health. LAN, no login — like the gateway" ;;
    VOICETODO_BRIDGE_PORT)       echo "Loopback port of the EventKit bridge VoiceTodo.app (default 18766; 127.0.0.1 only)" ;;
    VOICETODO_DATA_DIR)          echo "State of the voice to-do service (default /Users/Shared/voicetodo — shared by TARGET_USER and VOICETODO_SESSION_USER)" ;;
    VOICETODO_SESSION_USER)      echo "Auto-login account signed in to the iCloud account that owns the list (default colima-svc). macOS only grants Reminders access to a GUI session of that user" ;;
    VOICETODO_LIST)              echo "Name of the Reminders list to keep sorted (default Дела). Create and share it on the iPhone; the service never creates it" ;;
    VOICETODO_AI_MODEL)          echo "Gateway alias for the assessment (default main-fast = the main model without thinking)" ;;
    VOICETODO_QUICK_MIN)         echo "Tasks estimated at up to this many minutes get a ⚡ in front of the title (default 15)" ;;
    VOICETODO_ASSIGNEE_TAG)      echo "1 = when a sentence names who should do it, the title ends with '→ Name' (Apple's own 'assign' can't be set through EventKit). 0 = off (default 1)" ;;
    VOICETODO_LISTEN)            echo "1 = living-room listener: wake word on the USB mic (VOICETODO_DEVICE) → spoken command → answer on this Mac's speakers. Needs a second Allow click (microphone) for VoiceTodo.app. Nothing is recorded or stored (default 0)" ;;
    VOICETODO_DEVICE)            echo "Part of the USB microphone's name (default ReSpeaker; see: ffmpeg -f avfoundation -list_devices true -i '')" ;;
    VOICETODO_WAKEWORD)          echo "Wake word: okay_nabu, hey_jarvis, hey_mycroft or alexa (microWakeWord models, CPU). Pick a different one than a Voice PE in the same room (default okay_nabu)" ;;
    VOICETODO_WAKE_CUTOFF)       echo "Wake word threshold 0-1; higher = fewer false triggers, may miss quiet speech. Empty = the model's own value" ;;
    VOICETODO_TV_SECTOR)         echo "After 'learn the TV direction' (POST /api/calibrate-tv), wake words from the TV ± this many degrees are ignored (default 30)" ;;
    VOICETODO_DIR_TOL)           echo "During a command, speech more than this many degrees away from the wake-word speaker is checked against the speaker's voice; another voice there (TV, someone else) counts as a pause, so the command ends; 0 = off (default 50)" ;;
    VOICETODO_VOICE_SAME)        echo "Voice check: speaker-embedding similarity at or above this = the same person (who just moved); lower = more of the own voice kept, more TV let through; 0 = no voice check, then only the learned TV direction cuts (default 0.25)" ;;
    VOICETODO_HA_URL)            echo "Home Assistant base URL for home questions (car, energy, appliances, weather), e.g. http://homeassistant.home.arpa:8123. Read only: states of the entities listed in VOICETODO_DATA_DIR/ha-entities.txt; the only service call is weather.get_forecasts (response only). Empty = no home questions" ;;
    VOICETODO_HA_TOKEN)          echo "Long-lived access token of a NON-admin Home Assistant user made for the assistant (Profile -> Security). Created by you in HA, never by setup.sh" ;;
    VOICETODO_SEARCH_URL)        echo "Own SearXNG base URL (JSON format enabled) for current facts in general questions, e.g. http://vm.home.arpa:8888. Only the short search query leaves the house, every one is logged (web search: ...). Empty = no web search" ;;
    VOICETODO_CHAT_MODEL)        echo "Gateway model for general questions. Empty = VOICETODO_AI_MODEL (main-fast: about 3 s, now and then a wrong fact); main = thinking, about 4-6 s longer per answer, more reliable facts" ;;
    VOICETODO_AUDIO_OUT)         echo "Output device for the spoken answers (say -a; list: say -a '?'; the short beep plays on the system default output). Default 'Mac Studio Speakers'; empty = system default" ;;
    VOICETODO_VOICE)             echo "Voice for the spoken answers. Empty = VOICE_TTS_DEFAULT_VOICE" ;;
    VOICETODO_VOICE_DE)          echo "Voice for answers in German (the Russian voice mangles whole German sentences; German words inside Russian answers are written in Cyrillic instead). Must be installed: say -v '?' | grep de_DE. Empty = always VOICETODO_VOICE" ;;
    VOICETODO_PAUSE_IN_CALLS)    echo "1 = ignore the wake word while a capture app records a call (meeting recorder), so nothing of a call ends up in iCloud (default 1)" ;;
    VOICETODO_CALENDARS)         echo "Calendars read for 'what is planned this weekend / next week' (comma-separated names, see /health). Empty = all except subscribed ones (holidays); '-' = no calendar (default empty)" ;;
    VOICETODO_PAPERLESS)         echo "1 = answer questions from the paperless-ngx documents ('сколько стоил матрас') through the document search index (needs INSTALL_DOCSEARCH); answers are spoken aloud in the room. 0 = off (default 1)" ;;
    VOICETODO_BEEP)              echo "Sound after the wake word: a name from /System/Library/Sounds (Glass, Ping, Hero, Submarine, Funk, Tink, …) or a full path (default Glass)" ;;
    VOICETODO_BEEP_END)          echo "Sound when the recording ends (the command was heard), same naming as VOICETODO_BEEP; empty = none (default Pop)" ;;
    VOICETODO_BEEP_VOLUME)       echo "afplay volume of both sounds, 1 = normal, 5 = much louder (default 5)" ;;
    VOICETODO_OUTPUT_VOLUME)     echo "Speaker volume 0-100 the listener sets (and unmutes) at start until one is set by voice ('сделай громче', 'громкость на семьдесят', 'Lautstärke auf 50'); the voice value is kept in VOICETODO_DATA_DIR/run/volume and wins from then on (default 60; empty and nothing said = never touch)" ;;
    VOICETODO_USB_CONTROL)       echo "1 = use the array's USB controls: direction (TV filter), LED ring (green = speak now), USB reset when the mic stops delivering audio. 0 = audio only (default 1)" ;;
    VOICETODO_NUMBERING)         echo "1 = strict order: 'NN ' in front of every open title, renumbered on every change (sort the list by title). 0 = order by priority only (default 0)" ;;
    INSTALL_DOCSEARCH)           echo "1 = own search index over the paperless-ngx documents (read only, PAPERLESS_OCR_URL/_TOKEN): hybrid vector + keyword search with rerank, LLM-enriched passages, change detection every minute. Search page, API and MCP (Open WebUI) on DOCSEARCH_PORT with DOCSEARCH_TOKEN. Needs INSTALL_MLX (embed/rerank/main-fast)" ;;
    DOCSEARCH_PORT)              echo "Port of the document search: page /, API /api/*, MCP /mcp, /health (default 8767)" ;;
    DOCSEARCH_DATA_DIR)          echo "Index of the document search, SQLite (default /Users/Shared/docsearch, owner TARGET_USER, mode 700)" ;;
    DOCSEARCH_TOKEN)             echo "Bearer token for the search page, /api/* and /mcp. Empty = generated on --apply" ;;
    DOCSEARCH_WORK_HOURS)        echo "Hours in which the LLM enrichment and big re-index runs may use the GPU, e.g. 9-19. Outside them only new documents are indexed (no LLM, at most 20 an hour) (default 9-19)" ;;
    DOCSEARCH_ENRICH)            echo "1 = the local model writes a card per document and a context sentence per passage (inside DOCSEARCH_WORK_HOURS) - better results. 0 = search on the raw text only, no background LLM work (default 1)" ;;
    DOCSEARCH_EXCLUDE_TAGS)      echo "Comma-separated paperless tags whose documents stay out of the index. Empty = PAPERLESS_OCR_SUPERSEDED_TAG (ocr:superseded)" ;;
    *)                           echo "" ;;
  esac
}

# --- Colors -----------------------------------------------------------------
if [ -t 1 ]; then
  C_DIM='\033[2m'; C_BOLD='\033[1m'
  C_RED='\033[0;31m'; C_GRN='\033[0;32m'; C_YEL='\033[0;33m'; C_BLU='\033[0;34m'
  C_RST='\033[0m'
else
  C_DIM=; C_BOLD=; C_RED=; C_GRN=; C_YEL=; C_BLU=; C_RST=
fi

# --- Logging & prompts ------------------------------------------------------
log()  { printf "${C_BLU}[setup]${C_RST} %s\n" "$*"; }
ok()   { printf "${C_GRN}[ ok ]${C_RST} %s\n" "$*"; }
warn() { APPLY_WARN_COUNT=$(( ${APPLY_WARN_COUNT:-0} + 1 )); printf "${C_YEL}[warn]${C_RST} %s\n" "$*" >&2; }
err()  { printf "${C_RED}[err ]${C_RST} %s\n" "$*" >&2; }
dbg()  { [ "${VERBOSE:-0}" = 1 ] && printf "${C_DIM}[dbg ]${C_RST} %s\n" "$*" >&2; return 0; }

INTERACTIVE=1
VERBOSE=0
DEBUG=0

confirm() {
  # confirm "Do the thing?"  → returns 0 (yes) or 1 (no)
  local prompt="$1"
  if [ "$INTERACTIVE" = 0 ] || [ "${AUTO_ACCEPT:-0}" = 1 ]; then
    return 0
  fi
  local ans
  read -r -p "$prompt [Y/n] " ans
  case "${ans:-y}" in
    y|Y|yes|YES) return 0 ;;
    *)           return 1 ;;
  esac
}

need_root() {
  # No-op: argv dispatch at the bottom of the file already self-elevates.
  # Kept as a documentation shim in case someone calls a function directly.
  [ "$(id -u)" -eq 0 ] || { err "must run as root"; exit 1; }
}

# --- Hash helpers -----------------------------------------------------------
hash_file() {
  if [ -f "$1" ]; then /usr/bin/shasum -a 256 "$1" | awk '{print $1}'; else echo missing; fi
}

install_if_different() {
  # install_if_different <src> <dst> <mode> [<owner>]
  local src=$1 dst=$2 mode=$3 owner=${4:-root:wheel}
  if [ "$(hash_file "$src")" = "$(hash_file "$dst")" ]; then
    dbg "unchanged: $dst"
    return 1   # no change
  fi
  dbg "installing: $src → $dst (mode $mode, owner $owner)"
  /bin/mkdir -p "$(dirname "$dst")"
  /usr/bin/install -m "$mode" -o "${owner%:*}" -g "${owner#*:}" "$src" "$dst"
  return 0     # changed
}

render_template() {
  # render_template <src> <dst> <mode> [<owner>]
  # Substitutes @KEY@ from env. Writes to dst only if content changed.
  #
  # Uses bash parameter expansion, NOT one big `sed` program: macOS/BSD sed has
  # a ~2 KB compiled-program limit and once enough @KEY@ rules accumulate it
  # silently fails ("unterminated substitute pattern") and emits NOTHING — which
  # would then overwrite every rendered plist with an empty file (= "daemons
  # won't load"). Literal bash replace has no length limit and needs no
  # delimiter/metachar escaping. A guard below also refuses to ever write an
  # empty file over a non-empty template.
  local src=$1 dst=$2 mode=$3 owner=${4:-root:wheel}
  local tmp content val k
  tmp=$(/usr/bin/mktemp -t macstudio-render)
  # $(...) strips trailing newlines; the printf-x trick preserves them.
  content=$(/bin/cat "$src"; printf 'x'); content=${content%x}
  for k in "${CONFIG_KEYS[@]}" TOTAL_RAM_GB IDLE_MIN_IMMICH IDLE_MIN_DOCLING AUTOUPDATE_HUMAN MOTD_SERVICES; do
    val=${!k:-}
    content=${content//"@${k}@"/$val}
  done
  printf '%s' "$content" >"$tmp"
  if [ ! -s "$tmp" ] && [ -s "$src" ]; then
    warn "render produced empty output for $dst — keeping existing file (not overwriting)"
    /bin/rm -f "$tmp"
    return 1
  fi
  if [ "$(hash_file "$tmp")" = "$(hash_file "$dst")" ]; then
    dbg "template unchanged: $dst"
    rm -f "$tmp"
    return 1   # no change
  fi
  dbg "rendering template: $src → $dst (mode $mode, owner $owner)"
  /bin/mkdir -p "$(dirname "$dst")"
  /bin/chmod "$mode" "$tmp"
  /usr/sbin/chown "$owner" "$tmp" 2>/dev/null || true
  /bin/mv -f "$tmp" "$dst"
  return 0     # changed
}

# --- Config file management -------------------------------------------------
# Shell-quote a value so `. macstudio.conf` survives spaces and shell
# metacharacters (& $ ` " ' etc.) in free-form values like MQTT_PASS — every
# wrapper sources this file (some under `set -e`), so an unquoted `&`/space
# would be parsed as a command and abort the daemon. `printf %q` is a bash
# builtin (3.2+) that emits reusable shell input: simple values stay bare (so
# numbers/paths/ids still parse), only specials get escaped. Empty -> ''.
conf_quote() {
  if [ -z "$1" ]; then printf "''"; else printf '%q' "$1"; fi
}

# --- Input validation helpers ----------------------------------------------
# Guard a numeric config value against arithmetic / array-subscript code
# injection. bash evaluates `a[$(cmd)]` recursively inside $(( )) AND inside an
# array subscript, so a config value like 'a[$(id>/tmp/x)]' reaching an
# arithmetic context (e.g. $(( IDLE_TIMEOUT_IMMICH / 60 ))) executes as root.
# Any value with a non-digit char is reset to the fallback (default 0).
sanitize_uint() {
  # Two `local` statements on purpose: bash expands every word of ONE `local`
  # before assigning any, so `local name=$1 val=${!name}` read the CALLER's
  # (unset) $name and every value silently became the fallback 0 — which
  # rendered the autoupdate plist as Sun 00:00 and the motd idle times as 0m.
  local name=$1 fallback=${2:-0}
  local val=${!name:-}
  case "$val" in
    ''|*[!0-9]*) printf -v "$name" '%s' "$fallback" ;;
  esac
}

# Like sanitize_uint but allows a single leading '-' (e.g. IDLE_TIMEOUT_* use
# -1 = "never sleep"). Still rejects anything else, so no $(...)/[...] survives.
sanitize_int() {
  local name=$1 fallback=${2:-0}   # two statements — see sanitize_uint
  local val=${!name:-}
  case "$val" in
    ''|-|*[!0-9-]*|?*-*) printf -v "$name" '%s' "$fallback" ;;
  esac
}

# A catalog id must be a plain slug — this is also what makes a stored id safe
# to use as a literal (not a regex) and safe as a shell/awk field value.
valid_catalog_id() {
  case "$1" in
    ''|*[!A-Za-z0-9._-]*) return 1 ;;
    *) return 0 ;;
  esac
}

# A free-form catalog field must not contain the TSV delimiter or a newline,
# which would shift/duplicate columns or inject rows.
valid_catalog_field() {
  case "$1" in
    *"|"*|*$'\n'*|*$'\r'*) return 1 ;;
    *) return 0 ;;
  esac
}

write_default_config() {
  /bin/mkdir -p "$(dirname "$CONF_FILE")"
  {
    echo "# /usr/local/etc/macstudio.conf — managed by setup.sh"
    echo "# Edit via: sudo bash setup.sh → menu 2, or sudo bash setup.sh --apply"
    echo "# Free-form edits are respected; unknown keys are preserved."
    echo
    for k in "${CONFIG_KEYS[@]}"; do
      printf '%s=%s\n' "$k" "$(conf_quote "$(config_default "$k")")"
    done
  } >"$CONF_FILE"
  /bin/chmod 644 "$CONF_FILE"
}

# motd_services — the gate-aware service lines for /etc/motd (@MOTD_SERVICES@).
# Same INSTALL_* gates as ACTIVE_LABELS below; only enabled pieces are listed.
# Printed as indented "Label    item · item" lines, wrapped at ~66 columns.
motd_services() {
  local od=() web=() other=()
  [ "${INSTALL_IMAGES:-0}" = 1 ] && od+=("images :${IMAGES_PUBLIC_PORT:-5005}")
  if [ "${INSTALL_VOICE:-0}" = 1 ]; then
    od+=("stt :${VOICESTT_PUBLIC_PORT:-5006}" "tts :${VOICETTS_PUBLIC_PORT:-5007}" "wyoming :${VOICE_WYOMING_PUBLIC_PORT:-10300}")
  fi
  [ "${INSTALL_IMMICH:-0}" = 1 ] && od+=("immich-ml :${ML_PUBLIC_PORT:-3003}")
  [ "${INSTALL_DOCLING:-1}" = 1 ] && od+=("docling :${DOCLING_PUBLIC_PORT:-5001}")
  # The dashboard gets its full URL (not just the port): the Paperless-OCR MOTD block links
  # into it, and it is the one web UI people actually open from the banner.
  [ "${INSTALL_DASHBOARD:-1}" = 1 ] && web+=("dashboard http://$(/bin/hostname 2>/dev/null || echo localhost):${DASHBOARD_PORT:-8090}")
  [ "${INSTALL_MEETINGS:-0}" = 1 ] && web+=("meetings :${MEETINGS_PORT:-8765}")
  [ "${INSTALL_VOICETODO:-0}" = 1 ] && web+=("voice to-do :${VOICETODO_PORT:-8766}")
  [ "${INSTALL_DOCSEARCH:-0}" = 1 ] && web+=("docsearch :${DOCSEARCH_PORT:-8767}")
  if [ "${INSTALL_REMOTE:-1}" = 1 ]; then
    web+=("VNC :5900")
    [ "${INSTALL_NOVNC:-1}" = 1 ] && web+=("noVNC :${NOVNC_PORT:-6080}")
  fi
  [ "${INSTALL_PAPERLESS_OCR:-0}" = 1 ] && other+=("paperless-ocr")
  [ "${INSTALL_MQTT:-0}" = 1 ] && other+=("MQTT → HA")
  [ "${INSTALL_BESZEL:-0}" = 1 ] && other+=("beszel-agent :${BESZEL_LISTEN:-45876}")
  [ "${INSTALL_EXPORTERS:-0}" = 1 ] && other+=("exporters :${NODE_EXPORTER_PORT:-9100}/${SILICON_EXPORTER_PORT:-9101}/${ONDEMAND_EXPORTER_PORT:-9103}")
  local first=1
  _motd_line() {   # _motd_line <label> <items...>
    local label=$1; shift
    [ "$#" -gt 0 ] || return 0
    local line pad item
    pad=$(printf '  %-11s' "$label")
    line=$pad
    for item in "$@"; do
      if [ "$line" = "$pad" ]; then line="$line$item"
      elif [ $(( ${#line} + ${#item} + 3 )) -gt 66 ]; then
        [ "$first" = 1 ] || printf '
'; first=0; printf '%s' "$line"
        line="$(printf '  %-11s' '')$item"
      else line="$line · $item"; fi
    done
    [ "$first" = 1 ] || printf '
'; first=0; printf '%s' "$line"
  }
  _motd_line "On-demand" "${od[@]}"
  _motd_line "Web" "${web[@]}"
  _motd_line "Other" "${other[@]}"
}

load_config() {
  if [ ! -f "$CONF_FILE" ]; then
    dbg "config missing, writing defaults to $CONF_FILE"
    write_default_config
  else
    dbg "loading config from $CONF_FILE"
  fi
  # Fill in any missing keys from defaults without clobbering user values.
  local missing=()
  for k in "${CONFIG_KEYS[@]}"; do
    if ! /usr/bin/grep -qE "^${k}=" "$CONF_FILE"; then
      missing+=("$k")
    fi
  done
  if [ "${#missing[@]}" -gt 0 ]; then
    dbg "added missing config keys: ${missing[*]}"
    {
      echo ""
      echo "# keys added on $(date '+%F')"
      for k in "${missing[@]}"; do
        printf '%s=%s\n' "$k" "$(conf_quote "$(config_default "$k")")"
      done
    } >>"$CONF_FILE"
  fi
  # shellcheck disable=SC1090
  . "$CONF_FILE"
  # Export every key so render_template can reference them as env vars.
  for k in "${CONFIG_KEYS[@]}"; do export "$k"; done
  # Sanitize every config value consumed in an arithmetic / array-subscript
  # context below BEFORE it is evaluated — closes the root code-injection path
  # (see sanitize_uint). A hand-edited or dashboard-set non-numeric value is
  # coerced to a safe integer rather than executed.
  sanitize_int  IDLE_TIMEOUT_IMMICH 0    # -1 = never sleep (valid)
  sanitize_int  IDLE_TIMEOUT_DOCLING 0
  sanitize_uint AUTOUPDATE_WEEKDAY 0
  sanitize_uint AUTOUPDATE_HOUR 0
  sanitize_uint AUTOUPDATE_MINUTE 0
  # Derived convenience vars for motd and the like
  local bytes mb
  bytes=$(/usr/sbin/sysctl -n hw.memsize 2>/dev/null || echo 0)
  mb=$(( bytes / 1024 / 1024 ))
  export TOTAL_RAM_GB=$(( (mb + 512) / 1024 ))
  export IDLE_MIN_IMMICH=$(( IDLE_TIMEOUT_IMMICH / 60 ))
  export IDLE_MIN_DOCLING=$(( IDLE_TIMEOUT_DOCLING / 60 ))
  local dow_names=(Sun Mon Tue Wed Thu Fri Sat)
  export AUTOUPDATE_HUMAN="$(printf '%s %02d:%02d' "${dow_names[$AUTOUPDATE_WEEKDAY]:-?}" "$AUTOUPDATE_HOUR" "$AUTOUPDATE_MINUTE")"
  export MOTD_SERVICES="$(motd_services)"
  # Compute ACTIVE_LABELS — the subset of ALL_LABELS the current config says
  # should be installed. Used by status/service-control menus. ALL_LABELS is
  # still the authoritative list for plist cleanup on toggle-off.
  ACTIVE_LABELS=()
  local _lbl
  for _lbl in "${ALL_LABELS[@]}"; do
    case "$_lbl" in
      com.local.omlx.main)
        [ "${INSTALL_MLX:-1}" = 1 ] || continue ;;
      com.local.litellm.*)
        [ "${INSTALL_MLX:-1}" = 1 ] || continue ;;
      com.local.images.*)
        [ "${INSTALL_IMAGES:-0}" = 1 ] || continue ;;
      com.local.voicestt.*|com.local.voicetts.*|com.local.voicewyoming.*)
        [ "${INSTALL_VOICE:-0}" = 1 ] || continue ;;
      com.local.immich.*)  [ "${INSTALL_IMMICH:-0}"  = 1 ] || continue ;;
      com.local.docling.*) [ "${INSTALL_DOCLING:-1}" = 1 ] || continue ;;
      com.local.node.exporter|com.local.silicon.exporter|com.local.ondemand.exporter)
        [ "${INSTALL_EXPORTERS:-0}" = 1 ] || continue ;;
      com.local.llm.watchdog)
        [ "${INSTALL_WATCHDOG:-1}" = 1 ] || continue ;;
      com.local.mqtt.bridge)
        [ "${INSTALL_MQTT:-0}" = 1 ] || continue ;;
      com.local.dashboard)
        [ "${INSTALL_DASHBOARD:-1}" = 1 ] || continue ;;
      com.local.vncfilter)
        [ "${INSTALL_REMOTE:-1}" = 1 ] || continue ;;
      com.local.novnc)
        { [ "${INSTALL_NOVNC:-1}" = 1 ] && [ "${INSTALL_REMOTE:-1}" = 1 ]; } || continue ;;
      com.local.paperless.ocr)
        [ "${INSTALL_PAPERLESS_OCR:-0}" = 1 ] || continue ;;
      com.local.beszel.agent)
        [ "${INSTALL_BESZEL:-0}" = 1 ] || continue ;;
      com.local.meetings)
        [ "${INSTALL_MEETINGS:-0}" = 1 ] || continue ;;
      com.local.voicetodo)
        [ "${INSTALL_VOICETODO:-0}" = 1 ] || continue ;;
      com.local.docsearch)
        [ "${INSTALL_DOCSEARCH:-0}" = 1 ] || continue ;;
    esac
    ACTIVE_LABELS+=("$_lbl")
  done
}

save_config_key() {
  # save_config_key KEY VALUE — edit the single line in-place. The value is
  # single-quoted (conf_quote) so it survives sourcing; a plain bash read loop
  # rewrites the matching line so arbitrary metacharacters in VALUE are never
  # interpreted (awk -v would mangle backslashes / C-escapes).
  local key=$1 value=$2 qv
  qv=$(conf_quote "$value")
  if /usr/bin/grep -qE "^${key}=" "$CONF_FILE"; then
    local tmp line; tmp=$(/usr/bin/mktemp)
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in
        "$key="*) printf '%s=%s\n' "$key" "$qv" ;;
        *)        printf '%s\n' "$line" ;;
      esac
    done <"$CONF_FILE" >"$tmp"
    /bin/mv -f "$tmp" "$CONF_FILE"
  else
    printf '%s=%s\n' "$key" "$qv" >>"$CONF_FILE"
  fi
  /bin/chmod 644 "$CONF_FILE"
}

# --- label → log file mapping ---------------------------------------------
label_log() {
  case "$1" in
    com.local.omlx.main)         echo "$LOG_DIR/omlx-main.log" ;;
    com.local.litellm.proxy)     echo "$LOG_DIR/litellm.log" ;;
    com.local.images.proxy)      echo "$LOG_DIR/images-proxy.log" ;;
    com.local.images.serve)      echo "$LOG_DIR/images-serve.log" ;;
    com.local.voicestt.proxy)    echo "$LOG_DIR/voicestt-proxy.log" ;;
    com.local.voicestt.serve)    echo "$LOG_DIR/voicestt-serve.log" ;;
    com.local.voicetts.proxy)    echo "$LOG_DIR/voicetts-proxy.log" ;;
    com.local.voicetts.serve)    echo "$LOG_DIR/voicetts-serve.log" ;;
    com.local.voicewyoming.proxy) echo "$LOG_DIR/voicewyoming-proxy.log" ;;
    com.local.immich.proxy)      echo "$LOG_DIR/immich-proxy.log" ;;
    com.local.immich.ml)         echo "$LOG_DIR/immich-ml.log" ;;
    com.local.docling.proxy)     echo "$LOG_DIR/docling-proxy.log" ;;
    com.local.docling.serve)     echo "$LOG_DIR/docling-serve.log" ;;
    com.local.node.exporter)     echo "$LOG_DIR/node-exporter.log" ;;
    com.local.silicon.exporter)  echo "$LOG_DIR/silicon-exporter.log" ;;
    com.local.ondemand.exporter) echo "$LOG_DIR/ondemand-exporter.log" ;;
    com.local.llm.watchdog)      echo "$LOG_DIR/watchdog.log" ;;
    com.local.preventsleep)      echo "$LOG_DIR/preventsleep.log" ;;
    com.local.iogpu.wiredlimit)  echo "$LOG_DIR/iogpu-wired-limit.log" ;;
    com.local.weekly.autoupdate) echo "$LOG_DIR/autoupdate.log" ;;
    com.local.mqtt.bridge)       echo "$LOG_DIR/mqtt-bridge.log" ;;
    com.local.dashboard)         echo "$LOG_DIR/dashboard.log" ;;
    com.local.vncfilter)         echo "$LOG_DIR/vncfilter.log" ;;
    com.local.novnc)             echo "$LOG_DIR/novnc.log" ;;
    com.local.paperless.ocr)     echo "$LOG_DIR/paperless-ocr.log" ;;
    com.local.beszel.agent)      echo "$LOG_DIR/beszel-agent.log" ;;
    com.local.meetings)          echo "$LOG_DIR/meetings.log" ;;
    com.local.voicetodo)         echo "$LOG_DIR/voicetodo.log" ;;
    com.local.docsearch)         echo "$LOG_DIR/docsearch.log" ;;
    *) echo "$LOG_DIR/${1#com.local.}.log" ;;
  esac
}

# --- launchctl helpers ------------------------------------------------------
daemon_pid() {
  /bin/launchctl print "system/$1" 2>/dev/null \
    | awk '/^[[:space:]]*pid[[:space:]]*=/{print $3; exit}'
}
daemon_loaded()  { /bin/launchctl print "system/$1" >/dev/null 2>&1; }
daemon_running() { local p; p=$(daemon_pid "$1"); [ -n "$p" ] && [ "$p" != 0 ]; }
label_disabled() {
  # launchctl print-disabled prints `"<label>" => disabled` / `=> enabled`
  # (NOT a `true`/`false` boolean — verified on-device).
  /bin/launchctl print-disabled system 2>/dev/null \
    | /usr/bin/grep -qE "\"$1\"[[:space:]]*=>[[:space:]]*disabled"
}

bootstrap_plist() {
  local label=$1 plist="$PLIST_DIR/$1.plist"
  daemon_loaded "$label" && return 0
  /bin/launchctl bootstrap system "$plist" 2>/dev/null \
    && ok "bootstrapped $label" \
    || warn "bootstrap failed: $label"
}

bootout_plist() {
  local label=$1 i=0
  daemon_loaded "$label" || return 0
  /bin/launchctl bootout "system/$label" 2>/dev/null || true
  # bootout can return while the job is still being torn down (seen 2026-12-09 right after a
  # code-update kickstart of com.local.meetings): bootstrap_plist then still saw it "loaded",
  # silently skipped, and the daemon was gone afterwards. Wait until it really is unloaded.
  while daemon_loaded "$label" && [ "$i" -lt 40 ]; do sleep 0.25; i=$((i + 1)); done
  daemon_loaded "$label" && warn "$label still loaded 10 s after bootout"
  return 0
}

disable_plist() {
  # Persistent override — survives reboot AND a later --apply/bootstrap.
  # KeepAlive/RunAtLoad in the plist cannot override this; only enable_plist can.
  local label=$1
  /bin/launchctl disable "system/$label" 2>/dev/null || true
}

enable_plist() {
  local label=$1
  /bin/launchctl enable "system/$label" 2>/dev/null || true
}

reload_plist_if_changed() {
  # reload_plist_if_changed <label> <"changed"|"unchanged">
  local label=$1 status=$2
  case "$status" in
    changed)
      if daemon_loaded "$label"; then bootout_plist "$label"; fi
      bootstrap_plist "$label"
      ;;
    unchanged)
      if ! daemon_loaded "$label"; then bootstrap_plist "$label"; fi
      ;;
  esac
}

# ===========================================================================
# Idempotent "apply" functions — each is safe to re-run
# ===========================================================================

ensure_dirs() {
  /bin/mkdir -p "$LOG_DIR" "$LIBEXEC_DIR" "$SBIN_DIR" "$BIN_DIR" "$PLIST_DIR" \
                "$(dirname "$CONF_FILE")"
  /bin/chmod 775 "$LOG_DIR"
  # Daemons run as TARGET_USER, or — just com.local.immich.ml — as
  # IMMICH_SESSION_USER (a separate, non-admin account; see
  # ensure_immich_ml_container()) via plist UserName; launchd opens
  # StandardOutPath/StandardErrorPath as that user, so the log dir must be
  # writable by it. Without this, the daemon fails init with EX_CONFIG. Group
  # is "staff" (every macOS user account's default group, admin or not) rather
  # than "admin" so a non-admin session user can still create its log file.
  /usr/sbin/chown -R "${TARGET_USER:-mac}:staff" "$LOG_DIR" 2>/dev/null || true
  # chmod on the dir above only affects the dir itself, not files already
  # inside it — a log file created before a daemon's UserName changed (e.g.
  # immich-ml.log from back when com.local.immich.ml ran as TARGET_USER) can
  # be left at 644, which blocks the new UserName from opening it for
  # StandardOutPath/StandardErrorPath and fails the whole spawn with
  # EX_CONFIG before the program even starts (confirmed live 2026-07-27).
  # Group-writable (staff) so any daemon's UserName can append to its own log,
  # but NOT world-readable — dashboard job logs can capture --apply output.
  /usr/bin/find "$LOG_DIR" -type f -exec /bin/chmod 660 {} + 2>/dev/null || true
}

ensure_xcode_clt() {
  # A fresh macOS has /usr/bin/git as a stub that pops a GUI prompt. The
  # softwareupdate flow below is the documented headless install path.
  if /usr/bin/xcode-select -p >/dev/null 2>&1; then
    ok "Xcode Command Line Tools present"
    return 0
  fi
  log "Xcode Command Line Tools missing — installing headlessly (several minutes)"
  /usr/bin/touch /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
  local label
  label=$(/usr/sbin/softwareupdate -l 2>/dev/null \
    | /usr/bin/grep -E 'Label:.*Command Line Tools for Xcode' \
    | /usr/bin/sed -E 's/.*Label: //; s/ *$//' \
    | /usr/bin/head -1)
  if [ -z "$label" ]; then
    warn "softwareupdate did not advertise a Command Line Tools package"
    warn "fallback: run  xcode-select --install  at the GUI and re-run setup.sh"
    /bin/rm -f /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
    return 1
  fi
  /usr/sbin/softwareupdate -i "$label" --verbose >/dev/null 2>&1 \
    || warn "softwareupdate -i '$label' exited non-zero"
  /bin/rm -f /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
  if /usr/bin/xcode-select -p >/dev/null 2>&1; then
    ok "Xcode Command Line Tools installed: $label"
  else
    warn "Xcode Command Line Tools install did not complete"
    return 1
  fi
}

ensure_homebrew() {
  if command -v brew >/dev/null 2>&1 || [ -x /opt/homebrew/bin/brew ]; then
    ok "homebrew present"
    return 0
  fi
  log "homebrew missing — running official installer non-interactively"
  # Homebrew's installer aborts if invoked as root, so it must run as
  # TARGET_USER. NONINTERACTIVE=1 stops the "Press RETURN to continue"
  # prompt, but the installer still shells out to sudo for chown /opt/homebrew
  # and writing /etc/paths.d/homebrew. Grant passwordless sudo *for the
  # duration of this install only*, then revoke.
  # Refuse to build a NOPASSWD sudoers line from an unvalidated username.
  if ! valid_catalog_id "${TARGET_USER:-}" || ! /usr/bin/id -u "${TARGET_USER}" >/dev/null 2>&1; then
    warn "homebrew bootstrap: TARGET_USER '${TARGET_USER:-}' is not a safe, existing account — install brew manually"
    return 1
  fi
  local sudoers_tmp=/etc/sudoers.d/99-macstudio-bootstrap
  # ALWAYS remove the temporary blanket-sudo grant, even on Ctrl-C / kill during
  # the multi-minute brew install — otherwise NOPASSWD:ALL is left behind.
  trap '/bin/rm -f "$sudoers_tmp"' EXIT INT TERM
  ( /usr/bin/umask 377; /bin/cat >"$sudoers_tmp" <<EOF
${TARGET_USER} ALL=(ALL) NOPASSWD: ALL
EOF
  )
  /usr/sbin/chown root:wheel "$sudoers_tmp"
  /bin/chmod 440 "$sudoers_tmp"
  if ! /usr/sbin/visudo -cf "$sudoers_tmp" >/dev/null 2>&1; then
    warn "bootstrap sudoers failed visudo check — aborting brew install"
    /bin/rm -f "$sudoers_tmp"; trap - EXIT INT TERM
    return 1
  fi
  local rc=0
  /usr/bin/sudo -u "$TARGET_USER" -H \
    /usr/bin/env NONINTERACTIVE=1 CI=1 \
    /bin/bash -c "$(/usr/bin/curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)" \
    >/dev/null 2>&1 || rc=$?
  /bin/rm -f "$sudoers_tmp"
  trap - EXIT INT TERM
  if [ "$rc" -ne 0 ] || [ ! -x /opt/homebrew/bin/brew ]; then
    warn "homebrew install failed (rc=$rc). Install manually, then re-run:"
    warn '  /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
    return 1
  fi
  # Persist brew shellenv in TARGET_USER's .zprofile for future SSH logins.
  local zprofile="$TARGET_HOME/.zprofile"
  if [ ! -f "$zprofile" ] || ! /usr/bin/grep -q 'brew shellenv' "$zprofile"; then
    {
      [ -f "$zprofile" ] && echo ''
      echo '# Added by macstudio-llm setup.sh'
      echo 'eval "$(/opt/homebrew/bin/brew shellenv zsh)"'
    } >> "$zprofile"
    /usr/sbin/chown "$TARGET_USER:staff" "$zprofile"
  fi
  ok "homebrew installed"
}

brew_() { sudo -u "$TARGET_USER" -H /opt/homebrew/bin/brew "$@"; }

ensure_formula() {
  local f=$1
  if brew_ list --formula "$f" >/dev/null 2>&1; then
    ok "brew: $f present"
  else
    log "brew install $f"
    brew_ install "$f" || warn "brew install $f failed"
  fi
}

ensure_formulas() {
  # The MLX stack is the primary backend and runs from Python venvs, not a brew formula.
  [ "${INSTALL_EXPORTERS:-0}" = 1 ] && ensure_formula node_exporter
  [ "${INSTALL_TUI:-1}" = 1 ] && ensure_formula mactop
  # macmon doubles as the silicon-exporter's sampler (sys power, temps, real
  # GPU usage), so the exporters need it even when the TUI tools are off — and so
  # does the Beszel agent (BESZEL_GPU_COLLECTOR=macmon).
  if [ "${INSTALL_TUI:-1}" = 1 ] || [ "${INSTALL_EXPORTERS:-0}" = 1 ] || [ "${INSTALL_BESZEL:-0}" = 1 ]; then
    ensure_formula macmon
  fi
  # Optional for the TTS backend: only needed if a client requests a
  # response_format afconvert can't produce (mp3/opus/aac/flac) — wav/aiff
  # work with zero extra dependencies. say-tts-server.py degrades gracefully
  # (501 with a clear message) if this is missing.
  # The meeting recorder captures and concatenates audio with ffmpeg.
  if [ "${INSTALL_VOICE:-0}" = 1 ] || [ "${INSTALL_MEETINGS:-0}" = 1 ]; then
    ensure_formula ffmpeg
  fi
  # The voice to-do listener reads the USB mic with ffmpeg and the array's direction /
  # LED ring through libusb (pyusb).
  if [ "${INSTALL_VOICETODO:-0}" = 1 ] && [ "${VOICETODO_LISTEN:-0}" = 1 ]; then
    ensure_formula ffmpeg
    ensure_formula libusb
  fi
  # oMLX ≥ v0.7.1 builds its native Metal kernels via `make kernels` (CMake +
  # nanobind), no longer during `pip install -e` — see ensure_omlx_kernels().
  [ "${INSTALL_MLX:-1}" = 1 ] && ensure_formula cmake
  # Official Immich-ML image runs under Colima (Docker on a Lima/Virtualization.framework
  # VM) rather than a python venv — see ensure_immich_ml_container().
  if [ "${INSTALL_IMMICH:-0}" = 1 ]; then
    ensure_formula colima
    ensure_formula docker
    ensure_formula docker-compose
  fi
  # Beszel agent comes from the vendor's own tap. Newer brew refuses formulae from
  # untrusted third-party taps until `brew trust` — best-effort, older brew lacks it.
  if [ "${INSTALL_BESZEL:-0}" = 1 ]; then
    brew_ tap | /usr/bin/grep -qx henrygd/beszel || brew_ tap henrygd/beszel || warn "brew tap henrygd/beszel failed"
    brew_ trust henrygd/beszel/beszel-agent >/dev/null 2>&1 || true
    ensure_formula henrygd/beszel/beszel-agent
  fi
}

ensure_modern_python() {
  # The MLX stack (omlx, litellm) and docling-serve all need
  # Python ≥ 3.10; macOS ships /usr/bin/python3 at 3.9. Install python@3.12
  # via brew so those venvs have a compatible interpreter. Skip only if both
  # the MLX stack and docling are off.
  [ "${INSTALL_MLX:-1}" = 1 ] || [ "${INSTALL_DOCLING:-1}" = 1 ] || return 0
  if [ -x /opt/homebrew/bin/python3.12 ]; then
    ok "python@3.12 present (needed by MLX/docling venvs)"
    return 0
  fi
  ensure_formula python@3.12
}

ensure_immich_ml_container() {
  # Official ghcr.io/immich-app/immich-machine-learning image, run via Colima
  # (Docker on a Lima/Virtualization.framework VM) — replaces the old
  # immich-ml-metal MLX fork. Two independent reasons, not just one:
  #   1. The fork's own README calls it "experimental... not production
  #      software", "architected and largely written by Claude", tested only in
  #      one person's setup.
  #   2. Decisive regardless of (1): Immich's multilingual Smart Search models
  #      (e.g. nllb-clip-large-siglip__mrl, needed for German/Russian search)
  #      use an NLLB text encoder with no mlx-community port and no open_clip
  #      equivalent — the fork's model loader (mlx-community port / HF
  #      conversion / open_clip fallback) cannot load them at all.
  # CPU-only on Apple Silicon either way — Immich ships -cuda/-rocm/-openvino/
  # -armnn/-rknn image tags but no Metal/Vulkan one, and a maintainer confirmed
  # macOS Docker can't pass Metal hwaccel into the Linux VM regardless (see
  # CLAUDE.md). One-time bulk re-index of an existing library is expected to
  # run against the -cuda tag on other hardware (e.g. WSL2 with an NVIDIA GPU,
  # via Immich's Remote Machine Learning setting) — same image/model, so
  # switching the Remote ML URL back to this Mac afterwards needs no re-index.
  #
  # Runs as IMMICH_SESSION_USER (a dedicated, non-admin, auto-login account —
  # deliberately NOT TARGET_USER): Colima's own background VM-manager
  # registers itself as a LaunchAgent (via `brew services`, in that account's
  # ~/Library/LaunchAgents), which needs a real GUI/Aqua session to bootstrap
  # after a cold boot. Empirically confirmed 2026-07: a plain SSH session —
  # even a password-auth one that unlocks FileVault — does NOT create the
  # launchd `gui/<uid>` domain a LaunchAgent lives in; a manual
  # `launchctl bootstrap gui/<uid>` over SSH fails outright with "Domain does
  # not support specified action". Auto-login is what supplies that session.
  # com.local.immich.ml's plist (daemons/com.local.immich.ml.plist) runs as
  # IMMICH_SESSION_USER for the same reason: it needs that account's colima
  # docker socket, not TARGET_USER's — but it's still a plain root-bootstrapped
  # LaunchDaemon like every other backend (UserName just picks who the process
  # runs as; no session is needed to spawn it). No ondemand-proxy.py or
  # launchd-domain changes needed anywhere else in this repo.
  [ "${INSTALL_IMMICH:-0}" = 1 ] || return 0
  local session_user="${IMMICH_SESSION_USER:-colima-svc}"
  local ref="${IMMICH_ML_IMAGE:-ghcr.io/immich-app/immich-machine-learning}:${IMMICH_ML_IMAGE_TAG:-release}"
  local docker=/opt/homebrew/bin/docker
  local colima=/opt/homebrew/bin/colima
  local brew=/opt/homebrew/bin/brew
  # colima does NOT register a "colima" docker CLI context on this macOS/colima
  # combination (verified live 2026-07-27: `docker context ls` only ever showed
  # "default", pointing at /var/run/docker.sock, which is never populated) — its
  # actual socket lives per-user at ~/.colima/default/docker.sock regardless.
  # DOCKER_HOST sidesteps context resolution entirely rather than depending on
  # colima registering one. `local -x` so it doesn't leak into the rest of
  # apply_everything once this function returns.
  local -x DOCKER_HOST="unix:///Users/$session_user/.colima/default/docker.sock"

  if ! /usr/bin/id -u "$session_user" >/dev/null 2>&1; then
    warn "IMMICH_SESSION_USER '$session_user' does not exist yet — create it + enable auto-login first (see CLAUDE.md), then re-run --apply"
    return 1
  fi
  if [ ! -x "$colima" ] || [ ! -x "$docker" ]; then
    warn "colima/docker not installed yet (ensure_formulas runs before this step on a normal --apply)"
    return 1
  fi

  # Colima's stock VM defaults (2 vCPU / 2GiB RAM) are too small for immich-ml —
  # confirmed live 2026-07-29: loading OCR + face + CLIP models concurrently (and
  # especially a larger CLIP model like SigLIP2) OOM-kills the ONNX worker inside
  # the VM (see CLAUDE.md). Resize to IMMICH_COLIMA_CPU/_MEMORY if the instance
  # doesn't already match — colima's own documented resize path is stop, then
  # start with new --cpu/--memory (confirmed live on colima 0.10.3). No jq here;
  # colima's --json output is a stable single-line flat object, so plain sed
  # extraction keeps this bash-3.2-safe like the rest of the file.
  local want_cpu="${IMMICH_COLIMA_CPU:-4}"
  local want_mem_gb="${IMMICH_COLIMA_MEMORY:-6}"
  local colima_info
  colima_info=$(/usr/bin/sudo -u "$session_user" -H "$colima" list --json 2>/dev/null | /usr/bin/grep '"name":"default"' || true)
  if [ -z "$colima_info" ]; then
    log "immich-ml: no Colima instance yet — creating at ${want_cpu} vCPU / ${want_mem_gb}GiB"
    /usr/bin/sudo -u "$session_user" -H "$colima" start --cpu "$want_cpu" --memory "$want_mem_gb" >/dev/null 2>&1 \
      || warn "colima start --cpu $want_cpu --memory $want_mem_gb failed (no GUI/Aqua session yet? will retry on next --apply)"
  else
    local cur_cpu cur_mem_bytes cur_mem_gb
    cur_cpu=$(echo "$colima_info" | /usr/bin/sed -n 's/.*"cpus":\([0-9]*\).*/\1/p')
    cur_mem_bytes=$(echo "$colima_info" | /usr/bin/sed -n 's/.*"memory":\([0-9]*\).*/\1/p')
    cur_mem_gb=$(( ${cur_mem_bytes:-0} / 1073741824 ))
    if [ -z "$cur_cpu" ] || [ -z "$cur_mem_bytes" ]; then
      # Parsing the running size failed (colima output format changed, or the
      # instance isn't ready). Do NOT treat that as "size differs" — that would
      # stop+start (restart) the VM on EVERY --apply, taking immich-ml down for
      # minutes each time. Skip the resize check this run instead.
      warn "immich-ml: couldn't read current Colima size — skipping resize check this run"
    elif [ "$cur_cpu" != "$want_cpu" ] || [ "$cur_mem_gb" != "$want_mem_gb" ]; then
      log "immich-ml: resizing Colima ${cur_cpu:-?} vCPU / ${cur_mem_gb:-?}GiB -> ${want_cpu} vCPU / ${want_mem_gb}GiB"
      /usr/bin/sudo -u "$session_user" -H "$colima" stop >/dev/null 2>&1
      /usr/bin/sudo -u "$session_user" -H "$colima" start --cpu "$want_cpu" --memory "$want_mem_gb" >/dev/null 2>&1 \
        || warn "colima resize to --cpu $want_cpu --memory $want_mem_gb failed"
    fi
  fi

  # Colima's OWN launchd registration — not something this project renders/owns
  # (see comment above): `brew services start colima` writes
  # ~/Library/LaunchAgents/homebrew.mxcl.colima.plist (RunAtLoad, `colima start
  # -f`), and auto-login loads it into gui/<uid> on every boot. Relying on
  # `brew services start` alone failed in three ways — found 2026-11-21, when
  # the VM had been down for six days after a reboot although the session user
  # WAS logged in, and --apply only said "no GUI/Aqua session yet?":
  #   1. The agent logs to <brew prefix>/var/log/colima.log. That directory
  #      belongs to the Homebrew owner; the non-admin session user cannot create
  #      a file there, so launchd fails the job with exit 78 (EX_CONFIG, "spawn
  #      failed") before colima even runs. Create the file, hand it over.
  #   2. `brew services` run by a non-owner dies on a Homebrew API lock it may
  #      not write ("Permission denied … locks/…download.lock") unless
  #      auto-update is off — and through sudo it talks to the user/<uid>
  #      domain, not the gui/<uid> one the agent lives in.
  #   3. An EXISTING but stopped instance was never started; only a missing one
  #      was (above).
  # So: register the agent once via brew, keep its log writable, and start a
  # stopped VM through launchd in the session user's own gui domain. A plain
  # `colima start` is the fallback while that domain does not exist yet.
  local suid; suid=$(/usr/bin/id -u "$session_user")
  local agent_label="homebrew.mxcl.colima"
  local agent_plist="/Users/$session_user/Library/LaunchAgents/$agent_label.plist"
  if [ ! -f "$agent_plist" ]; then
    /usr/bin/sudo -u "$session_user" -H /usr/bin/env HOMEBREW_NO_AUTO_UPDATE=1 HOMEBREW_NO_ENV_HINTS=1 \
        "$brew" services start colima >/dev/null 2>&1 \
      || warn "immich-ml: could not register the Colima LaunchAgent (brew services start colima as $session_user) — Colima will not start by itself after a reboot"
  fi
  local agent_log=""
  [ -f "$agent_plist" ] && agent_log=$(/usr/bin/plutil -extract StandardOutPath raw -o - "$agent_plist" 2>/dev/null || true)
  [ -n "$agent_log" ] || agent_log="/opt/homebrew/var/log/colima.log"
  if [ ! -f "$agent_log" ] || [ "$(/usr/bin/stat -f %Su "$agent_log" 2>/dev/null)" != "$session_user" ]; then
    if /usr/bin/touch "$agent_log" 2>/dev/null && /usr/sbin/chown "$session_user" "$agent_log" 2>/dev/null; then
      ok "immich-ml: $agent_log is now writable by $session_user (without it launchd fails the Colima LaunchAgent with exit 78)"
    else
      warn "immich-ml: could not create $agent_log for $session_user — the Colima LaunchAgent will fail with exit 78 at the next boot"
    fi
  fi

  # _colima_docker_up <seconds> — wait until dockerd inside the VM answers.
  local waited=0
  _colima_docker_up() {
    local limit=$1 n=0
    while ! /usr/bin/sudo -u "$session_user" -H /usr/bin/env "DOCKER_HOST=$DOCKER_HOST" "$docker" info >/dev/null 2>&1; do
      [ $n -ge "$limit" ] && return 1
      /bin/sleep 1; n=$((n+1)); waited=$((waited+1))
    done
    return 0
  }

  # A cold VM boot needs 15-30 s before dockerd answers; a running one answers
  # at once, so only a start we triggered ourselves gets the long wait.
  local colima_started=0
  if /usr/bin/sudo -u "$session_user" -H "$colima" status >/dev/null 2>&1; then
    _colima_docker_up 20 || true
  elif /bin/launchctl print "gui/$suid" >/dev/null 2>&1 && [ -f "$agent_plist" ]; then
    colima_started=1
    log "immich-ml: Colima is not running — starting it through its LaunchAgent (gui/$suid/$agent_label)"
    /bin/launchctl print "gui/$suid/$agent_label" >/dev/null 2>&1 \
      || /bin/launchctl bootstrap "gui/$suid" "$agent_plist" >/dev/null 2>&1
    /bin/launchctl kickstart "gui/$suid/$agent_label" >/dev/null 2>&1
    if ! _colima_docker_up 45; then
      # The agent's foreground `colima start -f` outlives its VM after a manual
      # `colima stop`: launchd still sees a running job, so the plain kickstart
      # above was a no-op. The VM is down either way — restart the job.
      log "immich-ml: still down — restarting the LaunchAgent (its process can outlive a stopped VM)"
      /bin/launchctl kickstart -k "gui/$suid/$agent_label" >/dev/null 2>&1
      _colima_docker_up 90 || true
    fi
  else
    colima_started=1
    log "immich-ml: Colima is not running and $session_user has no GUI session — trying a plain colima start"
    /usr/bin/sudo -u "$session_user" -H "$colima" start --cpu "$want_cpu" --memory "$want_mem_gb" >/dev/null 2>&1
    _colima_docker_up 90 || true
  fi
  if ! /usr/bin/sudo -u "$session_user" -H /usr/bin/env "DOCKER_HOST=$DOCKER_HOST" "$docker" info >/dev/null 2>&1; then
    if ! /bin/launchctl print "gui/$suid" >/dev/null 2>&1; then
      warn "colima/docker not reachable as $session_user: that account has no GUI session (auto-login off or not logged in yet) — image pull/container setup deferred to the next --apply"
    else
      local agent_exit
      agent_exit=$(/bin/launchctl print "gui/$suid/$agent_label" 2>/dev/null | /usr/bin/sed -n 's/^[[:space:]]*last exit code = //p' | /usr/bin/head -1)
      warn "colima/docker not reachable as $session_user although that account is logged in (LaunchAgent last exit: ${agent_exit:-unknown}; see $agent_log and: sudo -u $session_user -H colima status) — image pull/container setup deferred to the next --apply"
    fi
    return 0
  fi
  [ "$colima_started" = 1 ] && ok "immich-ml: Colima is up (docker answered after ${waited}s)"

  # Immich's image hardcodes MACHINE_LEARNING_MODEL_INTRA_OP_THREADS=2
  # regardless of how many vCPUs the container sees (confirmed against
  # docs.immich.app; immich-app/immich#23452 closed as "working as
  # designed") — so a single ONNX inference call stays capped at 2 threads
  # no matter how big the Colima VM is, unless this is set explicitly.
  # Derived from want_cpu (not a separate config key) so bumping
  # IMMICH_COLIMA_CPU later can't silently leave this thread cap behind —
  # the VM's only workload is this one container, so using every vCPU here
  # is safe. See CLAUDE.md.
  local want_intra="$want_cpu"
  # Immich v3.3.0 re-exported the SAME models in an optimized format (faster,
  # less RAM, CPU included); numerically equivalent, so switching needs no
  # re-index. Opt-in via this env until upstream makes it the default. Empty =
  # leave the image's own default.
  local want_rev="${IMMICH_ML_MODEL_REVISION-v2}"

  local -a dk=(/usr/bin/sudo -u "$session_user" -H /usr/bin/env "DOCKER_HOST=$DOCKER_HOST" "$docker")

  # IMMICH_ML_IMAGE_TAG is a FLOATING tag ('release'), so comparing the tag
  # string never notices a new upstream image — confirmed live 2026-10-30: the
  # container still ran v3.0.3 (pulled 2026-07) while upstream was at v3.3.5.
  # Pull every run and compare image IDs instead. A failed pull (offline,
  # registry hiccup) keeps whatever image is already local — --apply must not
  # break on a network blip.
  # One retry: the first pull right after a VM start died once with "failed to
  # copy: failed to send write: EOF" (2026-11-21) and went through seconds later.
  log "immich-ml: checking $ref for a newer image"
  if ! "${dk[@]}" pull "$ref" >"$LOG_DIR/immich-pull.log" 2>&1; then
    /bin/sleep 10
    "${dk[@]}" pull "$ref" >>"$LOG_DIR/immich-pull.log" 2>&1 \
      || warn "docker pull $ref failed twice (keeping the local image); see $LOG_DIR/immich-pull.log"
  fi
  local want_id
  want_id=$("${dk[@]}" image inspect --format '{{.Id}}' "$ref" 2>/dev/null || true)
  if [ -z "$want_id" ]; then
    warn "immich-ml: image $ref not available locally; see $LOG_DIR/immich-pull.log"
    return 1
  fi

  local changed=0
  local have_id have_env have_intra have_rev
  have_id=$("${dk[@]}" inspect --format '{{.Image}}' immich_machine_learning 2>/dev/null || true)
  have_env=$("${dk[@]}" inspect --format '{{range .Config.Env}}{{println .}}{{end}}' immich_machine_learning 2>/dev/null || true)
  have_intra=$(echo "$have_env" | /usr/bin/sed -n 's/^MACHINE_LEARNING_MODEL_INTRA_OP_THREADS=//p')
  have_rev=$(echo "$have_env" | /usr/bin/sed -n 's/^MACHINE_LEARNING_MODEL_REVISION=//p')

  local need_recreate=0
  [ "$have_id" != "$want_id" ] && need_recreate=1
  [ "$have_intra" != "$want_intra" ] && need_recreate=1
  [ "$have_rev" != "$want_rev" ] && need_recreate=1

  if [ "$need_recreate" = 1 ]; then
    [ -n "$have_id" ] && "${dk[@]}" rm -f immich_machine_learning >/dev/null 2>&1
    local -a rev_env=()
    [ -n "$want_rev" ] && rev_env=(-e "MACHINE_LEARNING_MODEL_REVISION=$want_rev")
    log "immich-ml: creating container (127.0.0.1:${ML_BACKEND_PORT:-13003} -> 3003, intra-op-threads=$want_intra, model-revision=${want_rev:-image default})"
    if ! "${dk[@]}" create --name immich_machine_learning \
          -p "127.0.0.1:${ML_BACKEND_PORT:-13003}:3003" \
          -v immich-model-cache:/cache \
          -e "MACHINE_LEARNING_MODEL_INTRA_OP_THREADS=$want_intra" \
          ${rev_env[@]+"${rev_env[@]}"} \
          "$ref" >/dev/null 2>>"$LOG_DIR/immich-pull.log"; then
      warn "docker create immich_machine_learning failed; see $LOG_DIR/immich-pull.log"
      return 1
    fi
    # Old image layers are only dangling once no container references them —
    # without this every upstream release would pile up in the VM's disk.
    "${dk[@]}" image prune -f >/dev/null 2>&1 || true
    changed=1
  fi

  if [ "$changed" = 1 ] && daemon_running com.local.immich.ml; then
    /bin/launchctl kickstart -k system/com.local.immich.ml >/dev/null 2>&1 \
      && ok "restarted com.local.immich.ml to pick up the new image"
  fi
  ok "immich-ml container ready ($ref, as $session_user) — pick a multilingual model (e.g. nllb-clip-large-siglip__mrl) in Immich's admin Smart Search settings for German/Russian"
}

# docling + docling-serve, bumped together and deliberately (never by the weekly
# autoupdate). 2.97.0/1.21.0 (2026-06) -> 2.158.0/1.42.0 on 2026-12-10: the old
# venv carried starlette 0.52.1 (2026-06 advisories: form-limit DoS, Host-header
# poisoning) on a LAN port without auth; 1.42 brings starlette >= 1.3.1.
DOCLING_PIN=2.158.0
DOCLING_SERVE_PIN=1.42.0

# "<docling> <docling-serve>" as installed in the venv under $1 (empty if unreadable).
_docling_versions() {
  /usr/bin/sudo -u "$TARGET_USER" -H "$1/.venv/bin/python" -B -c \
    'import importlib.metadata as M; print(M.version("docling"), M.version("docling-serve"))' 2>/dev/null
}

# Builds $1/.venv from scratch with the pinned versions. A venv cannot be moved
# (console-script shebangs and pyvenv.cfg carry its absolute path), so it is
# always built at its final place.
_docling_build_venv() {
  local pydir=$1
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$pydir"
  /usr/bin/sudo -u "$TARGET_USER" -H /opt/homebrew/bin/python3.12 -m venv "$pydir/.venv" || return 1
  /usr/bin/sudo -u "$TARGET_USER" -H "$pydir/.venv/bin/pip" install --upgrade pip wheel >/dev/null 2>&1 \
    || warn "pip upgrade inside venv returned non-zero"
  log "pip install 'docling[ocrmac,vlm,htmlrender,easyocr]==$DOCLING_PIN' 'docling-serve[ui]==$DOCLING_SERVE_PIN' — this downloads torch/transformers/easyocr"
  if ! /usr/bin/sudo -u "$TARGET_USER" -H "$pydir/.venv/bin/pip" install \
        "docling[ocrmac,vlm,htmlrender,easyocr]==$DOCLING_PIN" "docling-serve[ui]==$DOCLING_SERVE_PIN" \
        >/var/log/macstudio/docling-venv-install.log 2>&1; then
    warn "docling pip install failed; see /var/log/macstudio/docling-venv-install.log"
    return 1
  fi
  if [ ! -x "$pydir/.venv/bin/docling-serve" ]; then
    warn "docling pip install succeeded but .venv/bin/docling-serve is missing"
    return 1
  fi
}

ensure_docling_venv() {
  [ "${INSTALL_DOCLING:-1}" = 1 ] || return 0
  local pydir="${DOCLING_PROJECT_DIR:-$TARGET_HOME/projects/docling-serve}"
  local want="$DOCLING_PIN $DOCLING_SERVE_PIN" have=""
  if [ -x "$pydir/.venv/bin/docling-serve" ]; then
    have=$(_docling_versions "$pydir")
    if [ "$have" = "$want" ]; then
      ok "docling-serve venv present at $pydir (docling $DOCLING_PIN, docling-serve $DOCLING_SERVE_PIN)"
      return 0
    fi
  fi
  if [ ! -x /opt/homebrew/bin/python3.12 ]; then
    warn "docling-serve needs python@3.12, which is not installed yet."
    warn "Re-run 'sudo bash setup.sh --apply' after Homebrew is available."
    return 1
  fi
  # A pin bump (or a half-built venv): the old venv steps aside, stays usable
  # as a fallback and is removed only once the new one is complete. The
  # on-demand backend is stopped first so nothing runs from a moving tree;
  # the proxy wakes it again on the next request.
  if [ -d "$pydir/.venv" ]; then
    log "docling venv: ${have:-unreadable} -> $want — rebuilding (~2 GB of wheels; several minutes)"
    /bin/launchctl stop com.local.docling.serve >/dev/null 2>&1 || true
    /bin/rm -rf "$pydir/.venv.old"
    /bin/mv "$pydir/.venv" "$pydir/.venv.old"
  else
    log "Building docling-serve venv at $pydir (~2 GB of wheels; several minutes)"
  fi
  if _docling_build_venv "$pydir" && [ "$(_docling_versions "$pydir")" = "$want" ]; then
    /bin/rm -rf "$pydir/.venv.old"
    ok "docling-serve venv built at $pydir (docling $DOCLING_PIN, docling-serve $DOCLING_SERVE_PIN; the first backend wake fetches its models from HuggingFace)"
    return 0
  fi
  /bin/rm -rf "$pydir/.venv"
  if [ -d "$pydir/.venv.old" ]; then
    /bin/mv "$pydir/.venv.old" "$pydir/.venv"
    warn "docling venv rebuild failed — kept the previous one (${have:-unknown versions})"
  else
    warn "docling venv build failed"
  fi
  return 1
}

ensure_paperless_ocr_venv() {
  # Small venv for the Apple-Vision searchable-PDF worker (com.local.paperless.ocr).
  # ocrmac drives Apple Vision; pymupdf builds the invisible Unicode text layer;
  # requests talks to paperless-ngx. No brew deps (pymupdf bundles its rendering).
  [ "${INSTALL_PAPERLESS_OCR:-0}" = 1 ] || return 0
  local venv="${VENV_DIR:-/Users/mac/.macstudio-venvs}/paperlessocr"
  if [ -x "$venv/bin/python" ] && "$venv/bin/python" -c 'import ocrmac, fitz, requests, fontTools' >/dev/null 2>&1; then
    ok "paperless-ocr venv present at $venv"
    return 0
  fi
  if [ ! -x /opt/homebrew/bin/python3.12 ]; then
    warn "paperless-ocr needs python@3.12, which is not installed yet."
    warn "Re-run 'sudo bash setup.sh --apply' after Homebrew is available."
    return 1
  fi
  log "Building paperless-ocr venv at $venv (ocrmac + pymupdf + requests)"
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$venv"
  if [ ! -x "$venv/bin/python" ]; then
    /usr/bin/sudo -u "$TARGET_USER" -H /opt/homebrew/bin/python3.12 -m venv "$venv"
  fi
  /usr/bin/sudo -u "$TARGET_USER" -H "$venv/bin/pip" install --upgrade pip wheel >/dev/null 2>&1 \
    || warn "pip upgrade inside paperless-ocr venv returned non-zero"
  # Pinned to the known-good live versions (2026-08 review); rebuild-protection
  # only — this builder skips whenever the imports above already succeed.
  if ! /usr/bin/sudo -u "$TARGET_USER" -H "$venv/bin/pip" install \
        'ocrmac==1.0.1' 'pymupdf==1.28.0' 'requests==2.34.2' 'fonttools==4.63.0' \
        >/var/log/macstudio/paperless-ocr-venv-install.log 2>&1; then
    warn "paperless-ocr pip install failed; see /var/log/macstudio/paperless-ocr-venv-install.log"
    return 1
  fi
  if "$venv/bin/python" -c 'import ocrmac, fitz, requests, fontTools' >/dev/null 2>&1; then
    ok "paperless-ocr venv built at $venv"
  else
    warn "paperless-ocr pip install succeeded but ocrmac/pymupdf/requests won't import"
    return 1
  fi
}

ensure_paperless_ocr_dirs() {
  # Create the worker's inbox/originals/errors/duplex dirs owned by TARGET_USER, and once
  # repair ownership/mode of any files already inside. The daemon runs as ROOT (see the
  # plist), so before the accompanying paperless-ocr.py fix it wrote archived originals as
  # root:wheel with the SMB source's mode (often 0600) — un-downloadable/-deletable over SMB
  # by the mac user. This hands the whole tree back to TARGET_USER (dirs traversable, files
  # readable), mirroring the repo's "644 + chown TARGET_USER" convention. Idempotent.
  [ "${INSTALL_PAPERLESS_OCR:-0}" = 1 ] || return 0
  local inbox archive errors base
  inbox="${PAPERLESS_OCR_INBOX:-$TARGET_HOME/paperless-ocr/inbox}"
  archive="${PAPERLESS_OCR_ARCHIVE:-$TARGET_HOME/paperless-ocr/originals}"
  errors="${PAPERLESS_OCR_ERRORS:-$TARGET_HOME/paperless-ocr/errors}"
  base="$(dirname "$inbox")"
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$inbox" "$inbox/${PAPERLESS_OCR_DUPLEX_SUBDIR:-duplex}" \
    "$inbox/${PAPERLESS_OCR_BATCH_SUBDIR:-stapel}" "$archive" "$errors" 2>/dev/null || true
  # The recursive chown/chmod is a ONE-TIME repair of files a previous root-owned
  # daemon left un-downloadable over SMB (see comment above); paperless-ocr.py now
  # writes them correctly. Recursing over the whole (potentially thousands-of-files)
  # archive on EVERY --apply is wasteful, so gate it behind a sentinel.
  local sentinel="$base/.macstudio-perms-ok"
  if [ ! -e "$sentinel" ]; then
    # Hand the whole tree to the user; a+rX = files readable, dirs traversable (no exec on files).
    /usr/sbin/chown -R "$TARGET_USER" "$base" 2>/dev/null || true
    /bin/chmod -R a+rX "$base" 2>/dev/null || true
    /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/touch "$sentinel" 2>/dev/null || true
    ok "paperless-ocr dirs owned by $TARGET_USER + readable ($base) [one-time repair]"
  else
    dbg "paperless-ocr perms already repaired ($sentinel)"
  fi
}

ensure_paperless_ocr_share() {
  # Opt-in: enable macOS File Sharing (smbd) and share the inbox folder over SMB so a
  # network scanner (e.g. Canon MAXIFY) can drop files straight into the gateway. Only
  # ADDS the share; never removes it (toggling SMB_SHARE=0 leaves it — remove manually
  # with `sudo sharing -r <name>`). Idempotent.
  { [ "${INSTALL_PAPERLESS_OCR:-0}" = 1 ] && [ "${PAPERLESS_OCR_SMB_SHARE:-0}" = 1 ]; } || return 0
  local inbox name
  inbox="${PAPERLESS_OCR_INBOX:-$TARGET_HOME/paperless-ocr/inbox}"
  name="${PAPERLESS_OCR_SMB_NAME:-inbox}"
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$inbox" 2>/dev/null || true
  # Enable + start the SMB service (harmless if already on).
  /bin/launchctl enable system/com.apple.smbd 2>/dev/null || true
  /bin/launchctl bootstrap system /System/Library/LaunchDaemons/com.apple.smbd.plist 2>/dev/null || true
  if /usr/sbin/sharing -l 2>/dev/null | grep -qF "$inbox"; then
    ok "SMB share for inbox already present ($inbox)"
  elif /usr/sbin/sharing -a "$inbox" -S "$name" -n "$name" -s 001 -g 000 >/dev/null 2>&1; then
    ok "SMB share '$name' → $inbox (SMB only, no guest)"
  else
    warn "could not add SMB share; run manually: sudo /usr/sbin/sharing -a '$inbox' -S $name -s 001 -g 000"
  fi
}

# --- Remote desktop: Screen Sharing (VNC) + browser bridge (noVNC) ---------
ensure_vnc_password() {
  # Generate the Screen Sharing / VNC password ONCE (empty = not yet generated).
  # Legacy VNC (DES) caps the password at 8 chars, so we generate exactly 8.
  # Plaintext in the 644 conf on purpose (LAN-only), like DASHBOARD_TOKEN/MQTT_PASS.
  # Idempotent: an existing password is never touched (rotate by clearing it + --apply,
  # then re-run so ensure_screensharing_enabled pushes the new one into ARD).
  [ "${INSTALL_REMOTE:-1}" = 1 ] || return 0
  if [ -n "${VNC_PASSWORD:-}" ]; then
    ok "VNC password present"
    return 0
  fi
  local p
  p=$(/usr/bin/openssl rand -base64 12 2>/dev/null | /usr/bin/tr -dc 'A-Za-z0-9' | /usr/bin/cut -c1-8)
  if [ -z "$p" ] || [ "${#p}" -lt 8 ]; then
    warn "openssl rand failed — VNC password NOT generated (Screen Sharing enable will be skipped)"
    return 0
  fi
  save_config_key VNC_PASSWORD "$p"
  export VNC_PASSWORD="$p"
  # Don't echo the secret — --apply output can be captured to a log
  # (dashboard jobs). It's stored in the conf; read it there.
  ok "VNC password generated (stored in $CONF_FILE)"
}

ensure_screensharing_enabled() {
  # Opt-in: turn on macOS' built-in Screen Sharing (VNC on :5900) and set a legacy
  # VNC password so non-Apple VNC clients (Windows RealVNC/TightVNC) — and the noVNC
  # browser bridge — can authenticate. One-way like the SMB share: toggling
  # INSTALL_REMOTE=0 does NOT disable it (turn it off in System Settings > General >
  # Sharing, or run `.../kickstart -deactivate -configure -access -off`).
  # Idempotent AND session-safe: the full kickstart below uses `-restart -agent`,
  # which restarts the ARD agent and drops any live VNC session — so it only runs
  # on FIRST enable. To rotate the VNC password afterwards, disable Screen Sharing
  # first (System Settings, or `kickstart -deactivate`), then re-run --apply.
  [ "${INSTALL_REMOTE:-1}" = 1 ] || return 0
  local ks=/System/Library/CoreServices/RemoteManagement/ARDAgent.app/Contents/Resources/kickstart
  if [ ! -x "$ks" ]; then
    warn "ARD kickstart not found at $ks — cannot enable Screen Sharing automatically."
    warn "  Enable it manually: System Settings > General > Sharing > Screen Sharing."
    return 1
  fi
  if [ -z "${VNC_PASSWORD:-}" ]; then
    warn "VNC_PASSWORD empty — skipping Screen Sharing enable (set it in menu 4 + --apply)."
    return 0
  fi
  # Already enabled? Don't re-push — the -restart below would kill live sessions.
  if /bin/launchctl print system/com.apple.screensharing >/dev/null 2>&1; then
    ok "Screen Sharing already enabled — not re-pushing (would drop live VNC sessions)"
    return 0
  fi
  if "$ks" -activate -configure -access -on \
        -clientopts -setvnclegacy -vnclegacy yes -setvncpw -vncpw "$VNC_PASSWORD" \
        -restart -agent -privs -all >/dev/null 2>&1; then
    ok "Screen Sharing (VNC :5900) enabled with legacy VNC password"
  else
    warn "kickstart returned non-zero enabling Screen Sharing; verify in System Settings > Sharing"
  fi
}

ensure_novnc_venv() {
  # Tiny venv for the browser VNC bridge (com.local.novnc): just websockify, which
  # proxies the browser's WebSocket connection to the local VNC server on :5900.
  { [ "${INSTALL_NOVNC:-1}" = 1 ] && [ "${INSTALL_REMOTE:-1}" = 1 ]; } || return 0
  local venv="${VENV_DIR:-/Users/mac/.macstudio-venvs}/novnc"
  if [ -x "$venv/bin/python" ] && "$venv/bin/python" -c 'import websockify' >/dev/null 2>&1; then
    ok "novnc venv present at $venv"
    return 0
  fi
  if [ ! -x /opt/homebrew/bin/python3.12 ]; then
    warn "novnc bridge needs python@3.12, which is not installed yet."
    warn "Re-run 'sudo bash setup.sh --apply' after Homebrew is available."
    return 1
  fi
  log "Building novnc venv at $venv (websockify)"
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$venv"
  if [ ! -x "$venv/bin/python" ]; then
    /usr/bin/sudo -u "$TARGET_USER" -H /opt/homebrew/bin/python3.12 -m venv "$venv"
  fi
  /usr/bin/sudo -u "$TARGET_USER" -H "$venv/bin/pip" install --upgrade pip wheel >/dev/null 2>&1 \
    || warn "pip upgrade inside novnc venv returned non-zero"
  # websockify pinned to the known-good live version (2026-08 review).
  if ! /usr/bin/sudo -u "$TARGET_USER" -H "$venv/bin/pip" install \
        'websockify==0.13.0' >/var/log/macstudio/novnc-venv-install.log 2>&1; then
    warn "novnc pip install failed; see /var/log/macstudio/novnc-venv-install.log"
    return 1
  fi
  if "$venv/bin/python" -c 'import websockify' >/dev/null 2>&1; then
    ok "novnc venv built at $venv"
  else
    warn "novnc pip install succeeded but websockify won't import"
    return 1
  fi
}

ensure_novnc_assets() {
  # Download the noVNC HTML5 client (static files) — websockify serves these as
  # its --web root so the browser gets a full VNC UI at /vnc.html. Pinned release,
  # fetched at --apply time (not vendored in git). Idempotent via a version stamp
  # ($dir/.novnc-version): a bare "vnc.html exists" check would make a version
  # bump here a silent no-op on live installs. On upgrade the new tree is staged
  # in a temp dir and swapped in whole, so a failed download never leaves a
  # half-extracted web root (websockify reads these per-request; no restart needed).
  { [ "${INSTALL_NOVNC:-1}" = 1 ] && [ "${INSTALL_REMOTE:-1}" = 1 ]; } || return 0
  local ver=1.7.0 dir=/usr/local/share/novnc
  if [ -f "$dir/vnc.html" ] && [ "$(/bin/cat "$dir/.novnc-version" 2>/dev/null)" = "$ver" ]; then
    ok "noVNC web assets present at $dir (v$ver)"
    return 0
  fi
  log "Downloading noVNC $ver web assets -> $dir"
  local tgz tmpdir; tgz=$(/usr/bin/mktemp); tmpdir=$(/usr/bin/mktemp -d)
  if ! /usr/bin/curl -fsSL "https://github.com/novnc/noVNC/archive/refs/tags/v${ver}.tar.gz" -o "$tgz"; then
    warn "could not download noVNC $ver (browser VNC stays on the previous version or 404s). Check network; re-run --apply."
    /bin/rm -f "$tgz"; /bin/rm -rf "$tmpdir"; return 1
  fi
  if /usr/bin/tar -xzf "$tgz" -C "$tmpdir" --strip-components=1 >/dev/null 2>&1 \
      && [ -f "$tmpdir/vnc.html" ]; then
    printf '%s' "$ver" > "$tmpdir/.novnc-version"
    /bin/chmod -R a+rX "$tmpdir"
    /bin/rm -rf "$dir"
    /bin/mkdir -p "$(/usr/bin/dirname "$dir")"
    /bin/mv "$tmpdir" "$dir"
    ok "noVNC $ver extracted to $dir"
  else
    warn "noVNC tarball extraction failed"
    /bin/rm -f "$tgz"; /bin/rm -rf "$tmpdir"; return 1
  fi
  /bin/rm -f "$tgz"
}

# --- MLX stack: venvs, model catalog, LiteLLM routing ----------------------
CATALOG_DIR=/usr/local/etc/macstudio-models
CATALOG_FILE="$CATALOG_DIR/catalog.tsv"
LITELLM_CONFIG_FILE=/usr/local/etc/litellm.config.yaml
# Set by ensure_python_venvs when the litellm pin changed the installed version;
# render_litellm_config then restarts the gateway once, with the config that
# version needs (see both functions).
LITELLM_VENV_BUMPED=""

# catalog_field <id> <column-number> — print a single field from the live
# catalog, skipping comment lines. Columns (schema v7):
#   1 id  2 hf_repo  3 role  4 engine  5 quant  6 gb  7 gated
#   8 reasoning_parser  9 tool_parser  10 max_kv_size  11 max_num_seqs
#   12 rating  13 notes  14 temperature  15 top_p  16 frequency_penalty
#   17 presence_penalty
catalog_field() {
  [ -f "$CATALOG_FILE" ] || return 0
  /usr/bin/awk -F'|' -v id="$1" -v n="$2" '!/^#/ && $1==id {print $n; exit}' "$CATALOG_FILE"
}
catalog_repo()   { catalog_field "$1" 2; }
catalog_role()   { catalog_field "$1" 3; }
catalog_engine() { catalog_field "$1" 4; }
catalog_gb()     { catalog_field "$1" 6; }

# ensure_omlx_model_dir — build/refresh the --model-dir symlink farm. EVERY
# omlx-engine catalog row that's fully downloaded gets an entry named after
# its HF repo in oMLX's own org--name encoding ("mlx-community--gemma-4-…",
# "BAAI--bge-m3") — served names are ALWAYS real HF repo names, never
# self-generated ids (user rule, 2026-08-16; previously "mlx-<catalog-id>").
# The farm is still required despite HF-cache auto-discovery being on:
# model_discovery.py's _is_hf_cache_mlx_compatible() heuristic (alpha-stage)
# silently skips raw BAAI/* checkpoints in the cache, and a repo's cache can
# be split across snapshots (the farm entry unions them). For repos the cache
# scan DOES also find (mlx-community/*), the farm entry carries the IDENTICAL
# id, so oMLX's discovery merge dedupes them into ONE served entry (verified
# in model_discovery.py: duplicate model_ids are dropped with a log line) —
# no more double-listed gemma. Symlinking ALL downloaded rows (not just the
# currently active ALIAS_MAIN/EMBED/RERANK) is what lets set_model_alias
# switch embed/rerank to an already-downloaded model WITHOUT restarting.
# After building, stale entries (old-scheme names, removed/undownloaded rows)
# are pruned — but ONLY if they contain no regular files: symlinks are ours
# to delete, real weights never are (a hand-placed 24.6GB Ornith nest was
# found here 2026-08-16 whose HF-cache entries were empty stubs — pruning
# real files would have destroyed the only copy). The ONE regular file that
# IS ours: a chat_template.jinja byte-identical to a vendored overlay (see
# _omlx_template_overlay_for below) — _omlx_is_our_overlay() exempts exactly
# that; any other real file still protects the entry.
ensure_omlx_model_dir() {
  [ "${INSTALL_MLX:-1}" = 1 ] || return 0
  local root="${OMLX_MODEL_DIR:-$TARGET_HOME/.cache/omlx-models}"
  local hf="${HF_CACHE_DIR:-$TARGET_HOME/.cache/huggingface}"
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$root"
  [ -f "$CATALOG_FILE" ] || return 0
  local id repo role engine rest any=0 expected=" "
  while IFS='|' read -r id repo role engine rest; do
    case "$id" in ''|\#*) continue ;; esac
    [ "$engine" = omlx ] || continue
    [ "$(model_status "$repo")" = ok ] || continue
    _omlx_symlink_one "$id" "$repo" "$root" "$hf" && any=1
    expected="$expected${repo//\//--} "
  done <"$CATALOG_FILE"
  [ "$any" = 1 ] || dbg "no downloaded omlx-engine catalog rows yet"
  # Prune farm entries we no longer own (old mlx-<catalog-id> names, rows that
  # were removed or whose download vanished). Safety rule: an entry containing
  # ANY regular file is never touched — our entries are pure symlink dirs, so
  # real files mean a human put weights here (warn instead; see header comment).
  local entry name
  for entry in "$root"/*/; do
    [ -d "$entry" ] || continue
    name=$(/usr/bin/basename "$entry")
    case "$expected" in *" $name "*) continue ;; esac
    # `find -type f` does not follow symlinks, so a pure-symlink entry reports
    # nothing. Our own chat-template overlay IS a regular file — exempt it only
    # when it hashes to a vendored template; a foreign chat_template.jinja
    # still counts as "real files".
    if /usr/bin/find "$entry" -type f ! -name chat_template.jinja 2>/dev/null | /usr/bin/grep -q . \
       || { [ -f "$entry/chat_template.jinja" ] && [ ! -L "$entry/chat_template.jinja" ] \
            && ! _omlx_is_our_overlay "$entry/chat_template.jinja"; }; then
      warn "omlx model-dir: NOT pruning '$name' — contains real files (not our symlinks); remove manually if unwanted"
      continue
    fi
    /usr/bin/sudo -u "$TARGET_USER" -H /bin/rm -rf "$entry"
    ok "omlx model-dir: pruned stale entry '$name'"
  done
  # A changed chat template only takes effect at model load (the tokenizer is
  # read once), so restart the daemon when _omlx_symlink_one() saw the
  # effective template content change — first overlay, edited vendored file,
  # or a retired overlay falling back to the HF snapshot. Not on plain re-runs.
  if [ "${OMLX_TEMPLATE_CHANGED:-0}" = 1 ]; then
    if daemon_running com.local.omlx.main; then
      /bin/launchctl kickstart -k system/com.local.omlx.main >/dev/null 2>&1 \
        && ok "restarted com.local.omlx.main to load the changed chat template"
    fi
    OMLX_TEMPLATE_CHANGED=0
  fi
}

# _omlx_template_overlay_for <served-name> — path of a repo-vendored chat
# template that REPLACES the HF snapshot's chat_template.jinja in this farm
# entry, or empty for "use the snapshot's own". Why this exists (2026-09-23):
# oMLX renders prompts with the tokenizer's chat_template.jinja found in the
# model dir (engine/vlm.py — no template override of its own, and the
# mlx-community tokenizer_config.json embeds none), and the mlx-community
# Gemma 4 QAT repos still ship their 2026-06-05 template. Google's canonical
# 2026-07-09 revision (google/gemma-4-26B-A4B-it@4d7ae49, 18683 B, sha256
# ae53464b…c6d4 — byte-identical to the 31B-synced copy in
# mlx-community/gemma-4-26B-A4B-it-qat-OptiQ-4bit, so one file serves every
# size) fixes multi-turn tool-call loops (turn-tag balance, thought channel
# re-opened after tool responses), null/missing-key handling and the OpenAI
# image_url/input_audio aliases — Google quotes up to +10% tool-call accuracy.
# The community PR updating the repo (mlx-community #2, 2026-07-18) is
# unmerged. The FARM is the right layer: model_discovery.py registers
# --model-dir entries FIRST and drops the HF-cache duplicate of the same id
# (live omlx-main.log: "Duplicate model_id … keeping version from
# …/omlx-models/…"), so this copy is what actually loads while the HF cache
# stays pristine and the served name is unchanged. Wire-compat verified
# against v0.6.4 source (re-checked live on v0.7.0, whose Gemma 4 path
# renders through the tokenizer's chat template = this overlay): enable_thinking semantics are identical to the old
# template (main/main-fast pinning unaffected); tools still render into the
# system turn (the tool_choice patch appends to the LAST USER turn); the new
# template's raise_exception on string-typed tool_calls[].function.arguments
# is defused by api/utils.py::_try_parse_json(), which dict-ifies OpenAI-wire
# arguments before rendering. RETIRE an entry once its upstream repo ships the
# canonical template (delete the case line + the vendored file; the next
# --apply re-symlinks the snapshot file and the hash change restarts the daemon).
_omlx_template_overlay_for() {
  case "$1" in
    mlx-community--gemma-4-26B-A4B-it-qat-4bit|mlx-community--gemma-4-12B-it-qat-4bit|\
    mlx-community--gemma-4-E4B-it-qat-4bit|mlx-community--gemma-4-E2B-it-qat-4bit)
      echo "$REPO_DIR/patches/chat-templates/gemma-4-canonical-2026-07-09.jinja" ;;
    *) echo "" ;;
  esac
}

# _omlx_is_our_overlay <file> — true when <file> is byte-identical to one of
# the vendored templates (prune safety rule, see ensure_omlx_model_dir).
_omlx_is_our_overlay() {
  local f=$1 t h
  [ -f "$f" ] || return 1
  h=$(hash_file "$f")
  for t in "$REPO_DIR"/patches/chat-templates/*.jinja; do
    [ -f "$t" ] || continue
    [ "$h" = "$(hash_file "$t")" ] && return 0
  done
  return 1
}

# _omlx_symlink_one <catalog-id> <hf-repo> <model-dir-root> <hf-cache-dir>
# Wipes and rebuilds ONE <org>--<name> dir from the UNION of every snapshot
# directory under the repo's HF-cache entry — not just what refs/main points
# at — because a repo's cache CAN be split across snapshots (observed for
# BAAI/bge-m3 in the sandboxed eval: one snapshot had config.json+tokenizer
# files, a DIFFERENT one had only model.safetensors). Wipe+recreate (not
# incremental) so an edited `repo` column never leaves stale symlinks behind.
_omlx_symlink_one() {
  local id=$1 repo=$2 root=$3 hf=$4
  local snaproot="$hf/hub/models--${repo//\//--}/snapshots"
  [ -d "$snaproot" ] || return 1
  local served="${repo//\//--}"
  local target="$root/$served"
  # Hash the EFFECTIVE chat template as the running daemon last loaded it
  # (hash_file follows the symlink) BEFORE the wipe — "missing" for a brand-new
  # entry, which no daemon can have loaded yet, so no restart is owed then.
  local tpl_before; tpl_before=$(hash_file "$target/chat_template.jinja")
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/rm -rf "$target"
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$target"
  local snap f base n
  for snap in "$snaproot"/*/; do
    [ -d "$snap" ] || continue
    for f in "$snap"*; do
      [ -e "$f" ] || continue
      base=$(basename "$f")
      [ -e "$target/$base" ] || /usr/bin/sudo -u "$TARGET_USER" -H /bin/ln -s "$f" "$target/$base"
    done
  done
  # Chat-template overlay (see _omlx_template_overlay_for): swap the snapshot
  # symlink for a real 644 copy of the vendored canonical template.
  local overlay; overlay=$(_omlx_template_overlay_for "$served")
  if [ -n "$overlay" ]; then
    if [ -f "$overlay" ]; then
      /bin/rm -f "$target/chat_template.jinja"
      /usr/bin/sudo -u "$TARGET_USER" -H /bin/cp "$overlay" "$target/chat_template.jinja"
      /bin/chmod 644 "$target/chat_template.jinja"
    else
      warn "omlx model-dir: overlay $(basename "$overlay") missing from the repo — $served keeps the HF snapshot's chat_template.jinja"
    fi
  fi
  if [ "$tpl_before" != missing ] && [ "$tpl_before" != "$(hash_file "$target/chat_template.jinja")" ]; then
    OMLX_TEMPLATE_CHANGED=1
    local tpl_src="HF snapshot"
    [ -n "$overlay" ] && tpl_src="overlay $(basename "$overlay")"
    ok "omlx model-dir: $served chat_template.jinja changed -> $tpl_src (daemon restart pending)"
  fi
  n=$(/usr/bin/find "$target" -type l 2>/dev/null | /usr/bin/wc -l | /usr/bin/tr -d ' ')
  ok "omlx model-dir: $served ($id, $n files${overlay:+ + chat-template overlay})"
}

# ensure_omlx_settings — pre-seed OMLX_MAX_CONTEXT_WINDOW for the ACTIVE main
# model into oMLX's PER-MODEL settings store: ~/.omlx/model_settings.json
# (NOT ~/.omlx/settings.json, the separate GLOBAL server-config file oMLX
# itself unconditionally rewrites from its own defaults on every daemon
# start — confirmed live 2026-07-13 that writing our key into THAT file gets
# silently discarded on the next restart, and the resulting hash mismatch
# forced a restart on every single --apply. model_settings.json is loaded
# once at startup and only ever rewritten by oMLX's own admin API, so it's
# safe for us to own via a targeted merge). Shape confirmed by reading
# omlx/model_settings.py: {"version": 1, "models": {"<model_id>": {...}}} —
# keyed by the resolved model id, which is the SAME <org>--<name> HF-repo
# served-name the --model-dir symlink farm uses (and that oMLX's own HF-cache
# discovery produces for the same repo). A legacy "mlx-<catalog-id>" key from
# the pre-2026-08-16 naming scheme is dropped on write. oMLX has no
# --max-kv-size CLI equivalent, only --memory-guard-gb (soft RAM ceiling) +
# this per-model cap.
# Also seeds activation_fp16_enabled from OMLX_ACTIVATION_FP16 (1 = set true,
# 0 = remove the key → oMLX default off). M1/M2 have no native bf16, so MLX
# emulates it; oMLX >= v0.7.3rc1 can recast a checkpoint's bf16 leaves
# (scales/norms/embeddings — 1370 tensors on gemma4-26b-qat) to fp16 at load.
# A/B on the M1 Max 2026-10-30 (gemma4-26b-qat): prefill +27-32%, paperless-
# like extraction 23-24% faster at 5K/15K/30K tokens, decode +5%, tool calls
# 18/18 both ways, no fp16-overflow symptoms in 22 RU/DE prose prompts.
# Unpatched it breaks IMAGES (2026-11-02): every image request yields NaN logits
# (<pad> tokens, content null, finish_reason length). Cause found 2026-11-26: gemma4's
# vision pooler scales by sqrt(1152) to 72-80k, above fp16's 65504.
# patches/omlx-fp16-keep-towers-bf16.patch keeps the towers in bf16 — fp16 is only
# seeded while that patch is live (_omlx_fp16_patched), otherwise it stays off.
# A change of the flag still clears $OMLX_SSD_CACHE_DIR/vision_features (belt and
# braces: since v0.8.4 + the patch the cache keys carry the numerics revision).
ensure_omlx_settings() {
  [ "${INSTALL_MLX:-1}" = 1 ] || return 0
  [ -n "${OMLX_MAX_CONTEXT_WINDOW:-}" ] || return 0
  local id="${ALIAS_MAIN:-}"
  [ -n "$id" ] || return 0
  local repo; repo=$(catalog_repo "$id")
  [ -n "$repo" ] || { dbg "omlx settings: '$id' has no catalog repo yet"; return 0; }
  local served="${repo//\//--}"
  local dir="${TARGET_HOME:-/Users/mac}/.omlx"
  local file="$dir/model_settings.json"
  local fp16="${OMLX_ACTIVATION_FP16:-0}"
  if [ "$fp16" = 1 ] && ! _omlx_fp16_patched; then
    warn "OMLX_ACTIVATION_FP16=1 ignored: the oMLX fp16 tower patch is not live (images would return NaN) — staying on bf16"
    fp16=0
  fi
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$dir"
  local before; before=$(hash_file "$file")
  local tmp; tmp=$(/usr/bin/mktemp)
  /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/env \
    OMLX_SETTINGS_FILE="$file" OMLX_MODEL_KEY="$served" OMLX_CTX="$OMLX_MAX_CONTEXT_WINDOW" \
    OMLX_LEGACY_KEY="mlx-$id" OMLX_FP16="$fp16" \
    /usr/bin/python3 - >"$tmp" <<'PY'
import json, os
path, key, ctx = os.environ["OMLX_SETTINGS_FILE"], os.environ["OMLX_MODEL_KEY"], int(os.environ["OMLX_CTX"])
try:
    with open(path) as f: data = json.load(f)
except (OSError, ValueError):
    data = {}
data.setdefault("version", 1)
data.setdefault("models", {})
legacy = os.environ.get("OMLX_LEGACY_KEY", "")
if legacy and legacy != key:
    data["models"].pop(legacy, None)
data["models"].setdefault(key, {})
data["models"][key]["max_context_window"] = ctx
if os.environ.get("OMLX_FP16", "1") == "1":
    data["models"][key]["activation_fp16_enabled"] = True
else:
    data["models"][key].pop("activation_fp16_enabled", None)
print(json.dumps(data, indent=2))
PY
  local rc=$?
  # Guard against an empty/failed render overwriting a good settings file (e.g.
  # a non-numeric OMLX_CTX makes int() raise → empty $tmp). Same empty-guard
  # render_template uses. Without this, mv -f would clobber model_settings.json
  # AND then restart the daemon.
  if [ "$rc" -ne 0 ] || [ ! -s "$tmp" ]; then
    /bin/rm -f "$tmp"
    warn "omlx settings generator failed (rc=$rc) — leaving $file unchanged"
    return 0
  fi
  if [ "$before" != "$(hash_file "$tmp")" ]; then
    # Before v0.8.4 oMLX's vision-feature SSD cache was not keyed on the activation
    # dtype — NaN features from an unpatched fp16 run kept breaking images after a
    # switch. Kept as a cheap guard.
    local fp16_was fp16_now
    fp16_was=$(/usr/bin/grep -c '"activation_fp16_enabled": true' "$file" 2>/dev/null || true)
    fp16_now=$(/usr/bin/grep -c '"activation_fp16_enabled": true' "$tmp" || true)
    /bin/mv -f "$tmp" "$file"
    /bin/chmod 644 "$file"
    /usr/sbin/chown "$TARGET_USER" "$file" 2>/dev/null || true
    ok "omlx per-model settings: $served max_context_window=$OMLX_MAX_CONTEXT_WINDOW activation_fp16=$fp16 -> $file"
    if [ "${fp16_was:-0}" != "${fp16_now:-0}" ] && [ -n "${OMLX_SSD_CACHE_DIR:-}" ] \
       && [ -d "$OMLX_SSD_CACHE_DIR/vision_features" ]; then
      /bin/rm -rf "$OMLX_SSD_CACHE_DIR/vision_features"/*
      ok "activation dtype changed — cleared oMLX vision-feature cache"
    fi
    if daemon_running com.local.omlx.main; then
      /bin/launchctl kickstart -k system/com.local.omlx.main >/dev/null 2>&1 \
        && ok "restarted com.local.omlx.main to apply the new per-model settings"
    fi
  else
    /bin/rm -f "$tmp"
    dbg "omlx settings up to date"
  fi
}

ensure_omlx_api_key() {
  # Generate oMLX's --api-key ONCE (empty = not yet generated). Same
  # idempotent-token pattern as ensure_dashboard_token/ensure_vnc_password.
  # Needed before OMLX_BIND_HOST is ever set to anything but 127.0.0.1 —
  # oMLX's inference routes (chat/embeddings/rerank/audio/messages) have NO
  # auth at all when unset (confirmed live: unauthenticated /v1/models
  # succeeded). Once set, EVERY caller must present it, including LiteLLM's
  # own local calls — render_litellm_config() wires the same value into
  # main/main-fast/embed/rerank's litellm_params, so this must run before
  # render_litellm_config in apply_everything.
  [ "${INSTALL_MLX:-1}" = 1 ] || return 0
  if [ -n "${OMLX_API_KEY:-}" ]; then
    ok "omlx api key present"
    return 0
  fi
  local k
  k=$(/usr/bin/openssl rand -hex 16 2>/dev/null)
  if [ -z "$k" ]; then
    warn "openssl rand failed — OMLX_API_KEY NOT generated (leaving oMLX unauthenticated)"
    return 0
  fi
  save_config_key OMLX_API_KEY "$k"
  export OMLX_API_KEY="$k"
  ok "omlx api key generated (also in $CONF_FILE)"
}

# model_local_dir <hf_repo> — the HF hub snapshot dir for a repo, or empty.
model_local_dir() {
  local repo=$1
  local hub="${HF_CACHE_DIR:-/Users/mac/.cache/huggingface}/hub"
  local safe="models--${repo//\//--}"
  echo "$hub/$safe"
}

# model_status <hf_repo> — ok | partial | none  (derived, never stored).
model_status() {
  local repo=$1 d; d=$(model_local_dir "$repo")
  if [ -d "$d/snapshots" ] && \
     /usr/bin/find "$d/snapshots" -maxdepth 2 -name '*.safetensors' 2>/dev/null | /usr/bin/grep -q . ; then
    # A completed download leaves no *.incomplete blobs behind.
    if /usr/bin/find "$d/blobs" -name '*.incomplete' 2>/dev/null | /usr/bin/grep -q . ; then
      echo partial
    else
      echo ok
    fi
  elif [ -d "$d" ]; then
    echo partial
  else
    echo none
  fi
}

# _omlx_metal_toolchain — prints the TOOLCHAINS value `make kernels` needs
# (empty = none needed); returns 1 when there is no usable Metal compiler.
# mlx's CMake runs `xcrun -sdk macosx metal`, i.e. Xcode's own `metal` stub.
# After a reboot / macOS update that stub can lose the downloaded
# MetalToolchain ("cannot execute tool 'metal' due to missing Metal
# Toolchain") although the component is still installed and a plain
# `xcrun metal` keeps working — hit 2026-11-21 on macOS 27.2. Naming the
# toolchain via TOOLCHAINS makes the -sdk lookup find it again. Probe the
# SAME call the build makes: `make kernels` deletes the old .so files first,
# so a build that fails halfway leaves the daemon without native kernels.
_omlx_metal_toolchain() {
  if /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/xcrun -sdk macosx metal --version >/dev/null 2>&1; then
    return 0
  fi
  local id
  id=$(/usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/xcodebuild -showComponent MetalToolchain 2>/dev/null \
        | /usr/bin/awk -F': ' '/^Toolchain Identifier:/{print $2; exit}')
  [ -n "$id" ] || return 1
  /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/env TOOLCHAINS="$id" \
    /usr/bin/xcrun -sdk macosx metal --version >/dev/null 2>&1 || return 1
  printf '%s' "$id"
}

# _omlx_patch_state <dir> — hash of the oMLX checkout's local modifications
# (= the applied patches); ensure_omlx_project restarts the daemon only when
# this changes.
_omlx_patch_state() {
  /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$1" diff --no-color 2>/dev/null \
    | /usr/bin/shasum -a 256 | /usr/bin/awk '{print $1}'
}

# _omlx_fp16_patched [dir] — true when patches/omlx-fp16-keep-towers-bf16.patch
# is live in the oMLX checkout (towers stay bf16 + own cache numerics revision).
_omlx_fp16_patched() {
  local dir="${1:-${OMLX_PROJECT_DIR:-$TARGET_HOME/projects/omlx}}"
  /usr/bin/grep -q '^_FP16_RECAST_SKIP_PREFIXES = ("vision_tower\.", "audio_tower\.")' \
      "$dir/omlx/utils/model_loading.py" 2>/dev/null \
    && /usr/bin/grep -q 'fp16-recast-{recast}' "$dir/omlx/cache/paged_ssd_cache.py" 2>/dev/null
}

ensure_omlx_project() {
  # Clones + builds oMLX (github.com/jundot/omlx) — main AND embed/rerank in
  # ONE process. Alpha-stage, not on PyPI:
  # installed from source via `pip install -e .`. Git checkout lives at
  # OMLX_PROJECT_DIR (~/projects/omlx — same convention as
  # ensure_voice_project); the venv it installs INTO is the SHARED
  # $VENV_DIR/omlx (matches litellm/mflux — every wrapper execs
  # "$VENV_DIR/<name>/bin/...", zero special-casing needed).
  #
  # OMLX_REPO_REF is a PINNED TAG (v0.8.7), not a floating branch: we
  # `fetch` + explicit `checkout "$ref"` every run — a no-op when already on
  # that tag.
  [ "${INSTALL_MLX:-1}" = 1 ] || return 0
  local dir="${OMLX_PROJECT_DIR:-$TARGET_HOME/projects/omlx}"
  local repo="${OMLX_REPO:-https://github.com/jundot/omlx}"
  local ref="${OMLX_REPO_REF:-v0.8.7}"
  local vdir="${VENV_DIR:-/Users/mac/.macstudio-venvs}/omlx"
  local changed=0

  if [ ! -x /opt/homebrew/bin/python3.12 ]; then
    warn "oMLX needs python@3.12, which is not installed yet."
    warn "Re-run 'sudo bash setup.sh --apply' after Homebrew is available."
    return 1
  fi

  # Hash the local patch state (`git diff` of the checkout) as the RUNNING
  # daemon currently has it — i.e. WITH the local patches — before the reset
  # further down wipes it. Comparing against the post-`git apply` state then
  # only differs on a real change (fresh clone, ref bump, edited patch file).
  # Taking this after the reset would compare clean-vs-patched every time and
  # restart the daemon (30-60 s model reload) on every single --apply. A diff
  # hash, not one file's hash: the patches touch several files.
  local srv_before=""
  [ -d "$dir/.git" ] && srv_before=$(_omlx_patch_state "$dir")

  if [ ! -d "$dir/.git" ]; then
    if [ ! -x /usr/bin/git ]; then
      warn "git not found; cannot clone omlx"
      return 1
    fi
    log "cloning oMLX ($repo@$ref) -> $dir"
    /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$(dirname "$dir")"
    if ! /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git clone --branch "$ref" \
          "$repo" "$dir" >"$LOG_DIR/omlx-clone.log" 2>&1; then
      warn "git clone of omlx failed; see $LOG_DIR/omlx-clone.log"
      return 1
    fi
    changed=1
  else
    local head_before; head_before=$(/usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" rev-parse HEAD 2>/dev/null)
    # Reset tracked files FIRST so the local tool_choice patch below can't block
    # the checkout (same discipline as ensure_voice_project's Wyoming patch —
    # the patch is re-applied right after, so this stays idempotent).
    /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" checkout -- . >/dev/null 2>&1 || true
    /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" fetch --tags origin "$ref" \
      >"$LOG_DIR/omlx-clone.log" 2>&1 \
      || warn "git fetch for omlx failed (continuing with existing checkout); see $LOG_DIR/omlx-clone.log"
    /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" checkout "$ref" \
      >>"$LOG_DIR/omlx-clone.log" 2>&1 \
      || warn "git checkout $ref for omlx failed; see $LOG_DIR/omlx-clone.log"
    [ "$head_before" != "$(/usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" rev-parse HEAD 2>/dev/null)" ] && changed=1
  fi

  # Local patch: oMLX inspects `tool_choice` at exactly ONE place
  # (server.py: `tools_disabled = request.tool_choice == "none"`), so
  # "required"/"any" and the named-function object are silently downgraded to
  # "auto". Gemma 4 then answers short prompts in prose and returns NO tool
  # call, which breaks every client that hard-requires one — measured
  # 2026-08-19 against paperless-ngx v3 AI suggestions (llama-index
  # `chat_with_tools(tool_required=True)` → `ValueError: Expected at least one
  # tool call`, surfaced in the UI as a misleading 400 "Invalid AI
  # configuration"). The patch prompt-injects a MUST-call instruction (same
  # degrade idea as oMLX's own `response_format` fallback) — since 2026-09-16
  # into the LAST USER turn via a new `_inject_tool_instruction` helper, NOT
  # the system turn: Gemma 4 on oMLX v0.6.4 provably ignores the instruction in
  # the system turn (0/8 forced calls at temperature 0, even when the client
  # itself put it there) but follows it in the user turn (6/6 incl. a
  # paperless-like classification tool, thinking on/off). Touches only
  # create_chat_completion — NOT create_response. Verified: required + named
  # tool_choice emit tool_calls, while bare (no tool_choice) and `none` keep
  # their previous behaviour.
  # Rewritten 2026-10-24 for v0.7.x, which moved tool resolution into
  # `_resolve_template_tools()`: the old hunk still passed `git apply --check`
  # but landed in create_response (Responses API) — forced calls silently went
  # 0/6. The new patch adds `_forced_tool_instruction()` and calls it right
  # after `_resolve_template_tools(request, …)`; the awk check below makes a
  # mis-placed hunk loud instead of silent.
  # Re-based 2026-12-19 for v0.8.7: the v0.8.5 hunk no longer applied (v0.8.6
  # resolves the template tools BEFORE the response_format/json-instruction
  # block). The call now sits right after that block, just before "Resolve
  # template defaults…" — the same position relative to the prompt build as
  # before; the helpers are unchanged.
  # Upstream fixed the identical gap for the Anthropic endpoint (jundot/omlx#1258,
  # closed completed 2026-07-07) but never for OpenAI chat — retire this patch
  # if that lands. oMLX is installed editable (`pip install -e`), so a source
  # patch needs no reinstall, only a daemon restart (handled via `changed`).
  local omlx_patch="$REPO_DIR/patches/omlx-honor-tool-choice.patch"
  if [ -f "$omlx_patch" ] && [ -f "$dir/omlx/server.py" ]; then
    if /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" apply "$omlx_patch" \
          >"$LOG_DIR/omlx-patch.log" 2>&1; then
      ok "applied oMLX tool_choice patch"
    else
      warn "failed to apply oMLX tool_choice patch; see $LOG_DIR/omlx-patch.log (continuing unpatched — clients that force a tool call, e.g. paperless-ngx AI suggestions, will fail)"
    fi
    if ! /usr/bin/awk '/^(async )?def /{inf=($0 ~ /^async def create_chat_completion\(/)}
                       inf && /_forced_tool_instruction\(/{f=1} END{exit !f}' "$dir/omlx/server.py"; then
      warn "oMLX tool_choice patch did NOT land in create_chat_completion — forced tool calls (paperless-ngx AI suggestions) will fail; the patch needs re-basing onto $ref"
    fi
  fi

  # Local patch 2 (2026-11-26): keep the vision/audio towers in bf16 under
  # oMLX's fp16 activation recast (OMLX_ACTIVATION_FP16=1). Gemma 4's vision
  # pooler multiplies the pooled encoder output by sqrt(hidden_size) (x33.9)
  # before standardizing it — 72-80k on ordinary images, above fp16's 65504 —
  # so a full recast turned every image into inf/NaN features and the answer
  # into <pad> tokens (measured layer by layer: the encoder peaks at ~2.7k, the
  # pooler is the ONLY overflow). The patch also gives such a recast its own
  # cache numerics revision ("fp16-recast-towers-bf16"): KV blocks from an
  # unpatched fp16 image prefill are NaN and WERE reused from the paged SSD
  # cache after the fix (measured), the new revision makes them unreachable.
  # _omlx_fp16_patched gates ensure_omlx_settings: without the patch, fp16
  # stays off even when OMLX_ACTIVATION_FP16=1.
  local fp16_patch="$REPO_DIR/patches/omlx-fp16-keep-towers-bf16.patch"
  if [ -f "$fp16_patch" ] && [ -f "$dir/omlx/utils/model_loading.py" ]; then
    if /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" apply "$fp16_patch" \
          >>"$LOG_DIR/omlx-patch.log" 2>&1; then
      ok "applied oMLX fp16 tower patch"
    else
      warn "failed to apply oMLX fp16 tower patch; see $LOG_DIR/omlx-patch.log (fp16 activations stay off — images would break)"
    fi
    _omlx_fp16_patched "$dir" \
      || warn "oMLX fp16 tower patch did NOT land — OMLX_ACTIVATION_FP16 is ignored (bf16) until it is re-based onto $ref"
  fi
  [ -d "$dir/.git" ] && [ "$srv_before" != "$(_omlx_patch_state "$dir")" ] && changed=1

  local pyproject="$dir/pyproject.toml"
  if [ ! -f "$pyproject" ]; then
    warn "omlx checkout has no pyproject.toml at $pyproject — unexpected repo layout"
    return 1
  fi
  local stamp="$vdir/.pyproject.sha256"
  local want_hash; want_hash=$(hash_file "$pyproject")
  if [ ! -x "$vdir/bin/python" ]; then
    log "building omlx venv at $vdir (python@3.12)"
    /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$(dirname "$vdir")"
    /usr/bin/sudo -u "$TARGET_USER" -H /opt/homebrew/bin/python3.12 -m venv "$vdir"
    changed=1
  fi
  if [ "$want_hash" != "$(/bin/cat "$stamp" 2>/dev/null)" ]; then
    /usr/bin/sudo -u "$TARGET_USER" -H "$vdir/bin/pip" install --upgrade pip wheel >/dev/null 2>&1 \
      || warn "pip upgrade inside omlx venv returned non-zero"
    log "pip install -e '$dir' (omlx, editable — resolves pinned mlx/mlx-lm/mlx-vlm/mlx-embeddings commits from pyproject.toml; several minutes)"
    if ! /usr/bin/sudo -u "$TARGET_USER" -H "$vdir/bin/pip" install -e "$dir" \
          >"$LOG_DIR/omlx-venv-install.log" 2>&1; then
      warn "omlx pip install failed; see $LOG_DIR/omlx-venv-install.log"
      return 1
    fi
    /usr/bin/sudo -u "$TARGET_USER" -H /bin/sh -c "printf '%s' '$want_hash' > '$stamp'"
    changed=1
  fi

  # Native Metal kernels. Since v0.7.1 `pip install -e` no longer builds them —
  # only upstream's `make kernels` does (CMake + nanobind + the Metal compiler,
  # i.e. full Xcode plus `xcodebuild -downloadComponent MetalToolchain`; the
  # CommandLineTools alone have no `metal`). Without them oMLX falls back to
  # generic MLX paths AND gives every loaded model its own Metal command queue,
  # which upstream warns can hang the GPU when several models are busy (#4224)
  # — exactly our main+embed+rerank-in-one-process setup. The built .so/.metallib
  # files are untracked, so they survive the `git checkout -- .` above; the stamp
  # (HEAD sha) rebuilds them only on a ref bump or when the status probe reports
  # a kernel missing.
  local kstamp="$vdir/.kernels.stamp"
  local khead; khead=$(/usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" rev-parse HEAD 2>/dev/null)
  if [ "${OMLX_NATIVE_KERNELS:-1}" = 1 ]; then
    local kprobe="from omlx.custom_kernels import native_kernel_status as s; import sys; sys.exit(0 if all(v['available'] for v in s().values()) else 1)"
    local ktc=""
    if [ "$khead" = "$(/bin/cat "$kstamp" 2>/dev/null)" ] \
       && /usr/bin/sudo -u "$TARGET_USER" -H "$vdir/bin/python" -c "$kprobe" >/dev/null 2>&1; then
      ok "oMLX native kernels present"
    elif ! ktc=$(_omlx_metal_toolchain); then
      warn "oMLX native kernels skipped: no Metal compiler. Install Xcode (App Store), then 'sudo xcodebuild -license accept' and 'sudo xcodebuild -downloadComponent MetalToolchain', and re-run --apply"
    elif [ ! -x /opt/homebrew/bin/cmake ]; then
      warn "oMLX native kernels skipped: cmake missing (brew install cmake), then re-run --apply"
    else
      [ -n "$ktc" ] && log "the Xcode metal stub lost the Metal toolchain — building with TOOLCHAINS=$ktc"
      log "building oMLX native kernels (make kernels; a few minutes)"
      if /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/env PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
            ${ktc:+TOOLCHAINS="$ktc"} \
            /usr/bin/make -C "$dir" kernels PYTHON="$vdir/bin/python" >"$LOG_DIR/omlx-kernels.log" 2>&1; then
        /usr/bin/sudo -u "$TARGET_USER" -H /bin/sh -c "printf '%s' '$khead' > '$kstamp'"
        ok "oMLX native kernels built"
        changed=1
      else
        warn "oMLX native kernel build failed; see $LOG_DIR/omlx-kernels.log (continuing on generic MLX paths)"
      fi
    fi
  elif /bin/ls "$dir"/omlx/custom_kernels/*/*.so >/dev/null 2>&1; then
    /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/make -C "$dir" clean-kernels >/dev/null 2>&1
    /bin/rm -f "$kstamp"
    ok "removed oMLX native kernels (OMLX_NATIVE_KERNELS=0)"
    changed=1
  fi

  if [ -x "$vdir/bin/omlx" ]; then
    ok "omlx venv ready at $vdir (pinned $ref)"
  else
    warn "omlx pip install succeeded but $vdir/bin/omlx is missing — check the console-script name (pyproject.toml [project.scripts]) hasn't changed upstream"
    return 1
  fi

  if [ "$changed" = 1 ] && daemon_running com.local.omlx.main; then
    /bin/launchctl kickstart -k system/com.local.omlx.main >/dev/null 2>&1 \
      && ok "restarted com.local.omlx.main to pick up the updated checkout/venv"
  fi
}

ensure_python_venvs() {
  [ "${INSTALL_MLX:-1}" = 1 ] || return 0
  if [ ! -x /opt/homebrew/bin/python3.12 ]; then
    warn "MLX stack needs python@3.12, which is not installed yet."
    warn "Re-run 'sudo bash setup.sh --apply' after Homebrew is available."
    return 1
  fi
  local vdir="${VENV_DIR:-/Users/mac/.macstudio-venvs}"
  # HF cache + venv root owned by the user the daemons run as.
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$vdir" "${HF_CACHE_DIR:-$TARGET_HOME/.cache/huggingface}"

  # _venv_ok <name> <check-token> — token is "bin:<console-script>" (what the
  # wrapper actually execs) or "mod:<python-module>" (for module-run servers).
  _venv_ok() {
    local v="$vdir/$1" tok=$2
    case "$tok" in
      bin:*) [ -x "$v/bin/${tok#bin:}" ] ;;
      mod:*) [ -x "$v/bin/python" ] && \
             /usr/bin/sudo -u "$TARGET_USER" -H "$v/bin/python" -c "import ${tok#mod:}" >/dev/null 2>&1 ;;
      *)     return 1 ;;
    esac
  }

  # _venv_pins_ok <name> <pip-spec…> — every exact "pkg==ver" spec must match the
  # installed version (extras like [proxy] are stripped for the pip-show lookup;
  # unpinned specs are skipped). This is what makes a pin bump in this file take
  # effect on the next --apply: _venv_ok alone only proves the console script
  # exists, so version drift would otherwise persist until a full venv rebuild.
  _venv_pins_ok() {
    local v="$vdir/$1" spec base want have; shift
    for spec in "$@"; do
      case "$spec" in *==*) ;; *) continue ;; esac
      base=${spec%%==*}; base=${base%%\[*}
      want=${spec##*==}
      have=$(/usr/bin/sudo -u "$TARGET_USER" -H "$v/bin/pip" show "$base" 2>/dev/null \
               | /usr/bin/awk '/^Version:/{print $2; exit}')
      [ "$have" = "$want" ] || return 1
    done
    return 0
  }

  # _ensure_venv <name> <check-token> <pip-args…>
  _ensure_venv() {
    local name=$1 tok=$2; shift 2
    local v="$vdir/$name"
    if _venv_ok "$name" "$tok"; then
      if _venv_pins_ok "$name" "$@"; then
        ok "venv '$name' present ($v)"
        return 0
      fi
      log "venv '$name' present but a pinned version drifted — installing pinned versions into the existing venv (no rebuild)"
    else
      log "building venv '$name' at $v (downloads wheels; several minutes)"
    fi
    if [ ! -x "$v/bin/python" ]; then
      /usr/bin/sudo -u "$TARGET_USER" -H /opt/homebrew/bin/python3.12 -m venv "$v"
    fi
    /usr/bin/sudo -u "$TARGET_USER" -H "$v/bin/pip" install --upgrade pip wheel >/dev/null 2>&1 \
      || warn "pip upgrade in venv '$name' returned non-zero"
    if ! /usr/bin/sudo -u "$TARGET_USER" -H "$v/bin/pip" install "$@" \
          >"$LOG_DIR/${name}-venv-install.log" 2>&1; then
      warn "pip install for venv '$name' failed; see $LOG_DIR/${name}-venv-install.log"
      return 1
    fi
    if _venv_ok "$name" "$tok" && _venv_pins_ok "$name" "$@"; then
      ok "venv '$name' built"
    else
      warn "venv '$name' pip succeeded but check '$tok' (or a version pin) failed"
      return 1
    fi
  }

  # litellm is PINNED exactly (2026-08 review): three serious 2026 proxy CVEs
  # (worst: pre-auth SQLi, CVSS 9.3, fixed in 1.83.7) plus a real PyPI
  # supply-chain incident (compromised 1.82.7/1.82.8 live for ~40 min on
  # 2026-03-24) make an unpinned gateway venv the stack's biggest exposure —
  # a fresh install/rebuild would blindly pull that day's latest. Bump
  # deliberately, then re-verify the rerank alias (LiteLLM's Infinity
  # transformer shapes are this repo's historical breakage point) and the
  # thinking-toggle extra_body passthrough. The text/embed/rerank engine is
  # oMLX (venv 'omlx', cloned+editable-installed by ensure_omlx_project()
  # below — alpha-stage/not-on-PyPI, so it needs its own git-clone flow, not
  # this generic pip-spec helper). NOTE: 1.96.1 is yanked on PyPI ("half
  # published", now a 404) — always verify a pin is live+unyanked before
  # bumping; 1.102.4 verified on PyPI at the 2026-10-10 bump (stable/1.102.x
  # maintenance: dependency refresh + spend-logged-once fix #44508, unyanked,
  # cp310-abi3 macOS-arm64 wheel; 1.102.2 on 2026-09-30 bound UI/CLI session
  # tokens to their own AES-GCM context; 1.102.1 on 2026-09-23 was
  # Anthropic/type fixes). No CVE open against 1.102.x — every
  # 2026 LiteLLM CVE is fixed at <= 1.84 — and 1.102.0's ~300 changes touch
  # guardrails/budgets/MCP/sidecars, nothing in the openai/infinity provider
  # paths we use; 1.103.x/1.104.x are new minors, not taken until there is a reason.
  # 2026-11-21: the 1.102.x line got its last release on 2026-10-08, so the
  # pin moves to upstream's LTS line — 1.108.14 (LTS), the one line upstream
  # labels long-term support and keeps patching (15 releases 11-04 … 11-20;
  # carries the fixes for GHSA-2rwg and GHSA-4xm2, neither of which reached
  # this DB-less, non-Azure setup). Take LTS patch releases from now on; a new
  # minor only when a new LTS line is announced. ONE breaking change on the
  # way: 1.108 refuses to start without a master-key decision — see
  # render_litellm_config. Verified against the live config in a second venv on
  # another port before the bump: thinking pins, forced/named tool calls,
  # vision, embed, rerank (Infinity provider + return_documents:false still
  # needed and working), /v1/messages, streaming with usage, stt, tts, image.
  # 2026-11-26: 1.108.14 -> 1.108.19 (LTS patches: streamed usage kept when
  # data-less SSE lines precede it, /v1/messages field mapping, provider fixes;
  # 1.108.15's 401 for keyless deployments does not hit us — every route sets
  # api_key). Same second-venv test on :11435 against the live config: all pass.
  # 2026-11-30: 1.108.19 -> 1.108.21 (LTS patches: .20 restores the 400 for a
  # non-string tool_call_id on /v1/messages — a regression of .19 — plus /audit
  # and Responses-stream billing fixes; .21 stops failed requests being logged
  # as zero-cost spend rows). Second-venv test on :11435: gw.py + gw2.py all pass.
  # 2026-12-06: 1.108.21 -> 1.108.26 (LTS patches .22-.26: Bedrock/Vertex/Gemini/
  # Copilot/Anthropic-provider fixes, streamed /v1/messages first byte no longer
  # delayed, "bearer" scheme case-insensitive; nothing in our openai/infinity
  # routes). Second-venv test on :11435: gw.py + gw2.py all pass. Check the port
  # is FREE before such a test (lsof -ti tcp:11435): a forgotten test proxy from
  # the previous round answered the first run instead of the new version.
  # 2026-12-19: 1.108.26 -> 1.108.33 (LTS patches .27-.33: .30 adds meteorjson
  # to the [proxy] extra — our pin installs it; .32 /v1/messages fix; .33 checks
  # that Content-Type matches the body — every client of ours sends
  # application/json, and a JSON body posted as form data got the same 400 on
  # 1.108.26 already). Second-venv test on :11435: gw.py + gw2.py --image all pass.
  # 2026-12-27: 1.108.33 -> 1.108.35 (LTS patches .34/.35: guardrails on
  # /v1/messages, SSO/JWT first sign-in matching, bundled PgBouncer, Docker base
  # images — none of it is used here; no advisory open against .33). The reason
  # for this round is the SECOND pin, starlette: pip only installs what a spec
  # asks for, so the venv still carried starlette 1.2.1 from an earlier resolve
  # (litellm[proxy] allows >=1.0.1,<2.0) — GHSA-82w8-qh3p-5jfq (high, fixed in
  # 1.3.1: request.form() size limits ignored for urlencoded bodies = memory DoS
  # by any unauthenticated LAN client of :11434) and GHSA-jp82-jpqv-5vv3. 1.10.0
  # is the version the docling venv has run since 2026-12-10 and is clean in
  # OSV; 1.11.0-1.11.2 were three releases in two days (12-18/19), not taken.
  # Tested in a copy of the production venv (pip freeze -> same two specs) on
  # :11435: gw.py + gw2.py --image all pass.
  # The proxy daemon loads litellm at start, so a pin bump must restart it —
  # but NOT here: a new LiteLLM can need a config key the file on disk does not
  # carry yet, and restarting now would crash-loop the gateway until
  # render_litellm_config (a few steps further down in apply_everything)
  # rewrites that file. Record the bump; render_litellm_config restarts once.
  local _litellm_before=""
  [ -x "$vdir/litellm/bin/pip" ] && _litellm_before=$(/usr/bin/sudo -u "$TARGET_USER" -H \
      "$vdir/litellm/bin/pip" show litellm 2>/dev/null | /usr/bin/awk '/^Version:/{print $2; exit}')
  _ensure_venv litellm bin:litellm       'litellm[proxy]==1.108.35' 'starlette==1.10.0'
  local _litellm_after=""
  [ -x "$vdir/litellm/bin/pip" ] && _litellm_after=$(/usr/bin/sudo -u "$TARGET_USER" -H \
      "$vdir/litellm/bin/pip" show litellm 2>/dev/null | /usr/bin/awk '/^Version:/{print $2; exit}')
  if [ -n "$_litellm_before" ] && [ "$_litellm_before" != "$_litellm_after" ]; then
    LITELLM_VENV_BUMPED="$_litellm_before -> $_litellm_after"
  fi

  # FLUX image generation: mflux (MLX-native, no PyTorch/ComfyUI) + flask for the
  # thin OpenAI-compatible front end in mflux-server.py. On-demand, catalog-
  # independent (see CLAUDE.md) — only built when INSTALL_IMAGES=1. Pinned
  # (2026-08): upstream moved to a community org (mflux-community/mflux, PyPI
  # name unchanged) and is adding model families + deprecating CLI flags fast —
  # exactly the churn a per-request shell-out server must not absorb silently.
  # 0.19.1 -> 0.20.0 on 2026-09-23: no breaking CLI changes, mflux-generate-flux2
  # unchanged; 0.19.2's `--steps`-default fix for custom checkpoints is moot here
  # (mflux-server.py always passes --steps explicitly); 0.20.0's new Qwen-Image-2.1
  # CLI is NOT usable on this 32GB Mac (see CLAUDE.md). 0.20.0 -> 0.22.0 on
  # 2026-10-10: 0.21.0 renamed only the --metadata flag family (unused here,
  # old names kept as aliases) and now refuses checkpoints whose weight names
  # don't match the model; 0.22.0's "re-save" note covers FLUX.1/FIBO/Qwen-Image
  # checkpoints, not FLUX.2 Klein; --low-ram now frees the Klein transformer
  # before VAE decode. 0.22.0 -> 0.24.0 on 2026-10-30: Pillow>=13 (security
  # fix), Python>=3.11 (we use 3.12), 0.23.0 loads built-in models from a pinned
  # HF commit (moot: we load our local pre-quantized checkpoint), VAE decode now
  # in bf16 row strips (~1.6GB instead of 7-14GB at 1024px). New flux2-klein
  # flags --small-decoder/--small-text-encoder deliberately NOT used yet (A/B
  # first). Our flags (--model/--prompt/--steps/--seed/--height/--width/
  # --output/--low-ram) are unchanged. huggingface_hub 1.22.0
  # satisfies mflux's >=1.1.6,<2.0. 0.24.0 -> 0.25.0 on 2026-12-19: `-q` now
  # pulls pre-quantized mflux-community repos (moot: we pass a local checkpoint
  # via --model), SIGTERM stops a generation cleanly (exit 143 within 5 s),
  # mlx 0.32.2 -> 0.32.5. Side-venv test with our checkpoint and flags: same
  # image for the same seed (tiny detail differences), 15 s at 512px and 41 s
  # at 1024px, exactly like 0.24.0.
  if [ "${INSTALL_IMAGES:-0}" = 1 ]; then
    _ensure_venv mflux bin:mflux-generate 'mflux==0.25.0' 'flask==3.1.3' 'huggingface_hub[cli]==1.22.0'
  fi
}

ensure_mflux_model() {
  # Proactively runs mflux-save once so the FIRST real image request is normal
  # speed (model load + generate), not a one-shot conversion+generate that can
  # take 15+ minutes and blow past client timeouts. Idempotent — skips if the
  # target directory already exists. Catalog-independent by design (see
  # CLAUDE.md: image generation doesn't fit the text/embed/rerank role system).
  [ "${INSTALL_IMAGES:-0}" = 1 ] || return 0
  local vdir="${VENV_DIR:-/Users/mac/.macstudio-venvs}"
  if [ ! -x "$vdir/mflux/bin/mflux-save" ]; then
    warn "mflux venv missing — ensure_python_venvs should have built it; check $LOG_DIR/mflux-venv-install.log"
    return 1
  fi
  local model="${MFLUX_MODEL:-dev}" quant="${MFLUX_QUANTIZE:-8}"
  local model_dir="${MFLUX_MODEL_DIR:-/Users/mac/.cache/mflux-models}"
  local target="$model_dir/${model}-q${quant}"
  if [ -d "$target" ]; then
    ok "mflux model present ($target)"
    return 0
  fi
  /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$model_dir"
  log "quantizing mflux model '$model' to ${quant}-bit -> $target (one-time: downloads the full checkpoint + quantizes, several minutes)"
  local logf="$LOG_DIR/mflux-save.log"
  # HF_HUB_DISABLE_XET: hit live 2026-08 downloading FLUX.2-klein-9B — this venv's
  # huggingface_hub/hf-xet pairing crashes on that repo's Xet-backed file metadata
  # ("Unable to parse string as hex hash value"), independent of any gating/auth
  # issue. Forcing the plain-HTTP fallback sidesteps it; only costs download speed
  # on this one-time, one-off transfer, not generation performance.
  if /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/env HF_HOME="${HF_CACHE_DIR:-$TARGET_HOME/.cache/huggingface}" \
        HF_HUB_DISABLE_XET=1 \
        "$vdir/mflux/bin/mflux-save" --model "$model" --path "$target" --quantize "$quant" \
        >"$logf" 2>&1; then
    ok "mflux model saved -> $target"
  else
    warn "mflux-save failed for model='$model' quantize='$quant'; see $logf"
    if /usr/bin/grep -qiE '401|403|gated|gating|awaiting|access to|authenticated|restricted' "$logf" 2>/dev/null; then
      # Each mflux model name maps to its own HF repo (and its own, separate gate/ACL —
      # e.g. FLUX.1-dev access does NOT imply FLUX.2-klein-9B access) — pull the actual
      # gated repo URL out of the error itself rather than hardcoding one model's page.
      local gated_url
      gated_url="$(/usr/bin/grep -oE 'https://huggingface\.co/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+' "$logf" 2>/dev/null | head -1)"
      warn "  '$model' looks gated: request/accept access at ${gated_url:-https://huggingface.co (search for its model page)}"
      warn "  then log in as $TARGET_USER via 'hf auth login --token' (or pick an ungated model, e.g. MFLUX_MODEL=schnell)"
    fi
    return 1
  fi
}

ensure_voice_project() {
  # Clones+builds FluidAudio's macos-speech-server (Swift) for Speech-to-Text
  # (Parakeet, Apple Neural Engine — measured zero GPU contention with the
  # resident main LLM, see CLAUDE.md). First "clone an external git repo and
  # build it" pattern in this repo — immich-ml/docling-serve are pip-based or
  # user-provided, not a fresh git clone, so there's no prior helper to reuse.
  # Only STT is served from here: TTS goes through wrappers/start-voicetts.sh
  # (plain `say`) instead of this project's bundled avspeech TTS engine — see
  # that wrapper's comment for why (faster, and avoids a real sentence-
  # boundary silence-dropping bug).
  [ "${INSTALL_VOICE:-0}" = 1 ] || return 0
  local dir="${VOICE_PROJECT_DIR:-/Users/mac/projects/macos-speech-server}"
  local ref="${VOICE_REPO_REF:-68d050ad27baf47dc32530dbc94b414ee30e0025}"
  local port="${VOICESTT_BACKEND_PORT:-15006}"
  local wport="${VOICE_WYOMING_BACKEND_PORT:-15008}"

  if [ ! -d "$dir/.git" ]; then
    if [ ! -x /usr/bin/git ]; then
      warn "git not found; cannot clone macos-speech-server"
      return 1
    fi
    log "cloning macos-speech-server -> $dir"
    /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$(dirname "$dir")"
    if ! /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git clone --depth 1 \
          https://github.com/dokterbob/macos-speech-server "$dir" \
          >"$LOG_DIR/voicestt-clone.log" 2>&1; then
      warn "git clone of macos-speech-server failed; see $LOG_DIR/voicestt-clone.log"
      return 1
    fi
  fi

  # Pin the checkout at VOICE_REPO_REF — same discipline as OMLX_REPO_REF
  # (previously this tracked the default branch via `git pull`, making --apply
  # network-dependent and able to break the local Wyoming patch below on any
  # upstream push). Tracked files are reset FIRST so an already-applied patch
  # can't block the checkout; the patch is re-applied right below, so this
  # stays idempotent. When already on the pin (the common case) this needs no
  # network at all. The targeted fetch requires a full 40-char SHA (GitHub
  # only serves reachable-SHA fetches by full object name).
  /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" checkout -- . >/dev/null 2>&1 || true
  local cur; cur=$(/usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" rev-parse HEAD 2>/dev/null || echo none)
  if [ "$cur" != "$ref" ]; then
    /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" fetch --depth 1 origin "$ref" \
        >>"$LOG_DIR/voicestt-clone.log" 2>&1 \
      || /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" fetch origin \
        >>"$LOG_DIR/voicestt-clone.log" 2>&1 || true
    if /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" checkout --detach "$ref" \
          >>"$LOG_DIR/voicestt-clone.log" 2>&1; then
      ok "macos-speech-server pinned at ${ref:0:12} (VOICE_REPO_REF)"
    else
      warn "could not check out VOICE_REPO_REF=${ref:0:12} (continuing with existing checkout ${cur:0:12}); see $LOG_DIR/voicestt-clone.log"
    fi
  fi

  # Local patches (patches/macos-speech-server-*.patch, applied in filename
  # order). Reset to a clean upstream tree first so re-applying is idempotent
  # across repeated --apply runs (a raw `git apply` on an already-patched tree
  # would fail).
  # - (RETIRED 2026-09-16) ...-wyoming-languages.patch: upstream used to
  #   hardcode "en" as the ONLY language advertised over Wyoming, for both
  #   Parakeet's ASR model (actually multilingual, 25 languages incl. Russian)
  #   and every AVSpeechSynthesizer TTS voice (Katya/Milena/Yuri are ru_RU),
  #   so Home Assistant's pipeline language picker only offered English.
  #   Fixed upstream in 2a03e7d (2026-09-11, part of the efc40c1 pin) — the
  #   local patch was deleted; the fix now comes straight from the checkout.
  # - (RETIRED 2026-10-30) ...-wyoming-close-on-eof.patch: upstream enabled
  #   NIO's allowRemoteHalfClosure on Wyoming connections but never handled
  #   the resulting inputClosed event, so every HA connection leaked its fd
  #   until the 256-fd limit reset EVERY connection on both ports (live
  #   2026-09-08). Fixed upstream in #42 (438b0b0, 2026-10-21, part of the
  #   211c5de pin) — the local patch was deleted. Anchor stays the same:
  #   `llm-logs voicestt` must show a "connection closed" per connection.
  # No local patches are currently needed; the loop stays for the next one.
  /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" checkout -- . >/dev/null 2>&1 || true
  : >"$LOG_DIR/voicestt-patch.log"
  local patch_file
  for patch_file in "$REPO_DIR"/patches/macos-speech-server-*.patch; do
    [ -f "$patch_file" ] || continue
    if /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$dir" apply "$patch_file" \
          >>"$LOG_DIR/voicestt-patch.log" 2>&1; then
      ok "applied $(basename "$patch_file")"
    else
      warn "failed to apply $(basename "$patch_file"); see $LOG_DIR/voicestt-patch.log (continuing without it)"
    fi
  done

  # Two independent consumers share this ONE backend process now:
  # - LiteLLM's 'stt' alias (OpenWebUI etc.) via the HTTP port ($port),
  #   fronted by com.local.voicestt.proxy.
  # - Home Assistant's native Wyoming integration via the Wyoming port
  #   ($wport), fronted by the SEPARATE com.local.voicewyoming.proxy (same
  #   BACKEND_LABEL=com.local.voicestt.serve — one Wyoming TCP port carries
  #   BOTH STT and TTS for HA, auto-discovered; see INTEGRATIONS.md).
  # The 'tts' stanza's avspeech engine is what HA's Wyoming TTS actually
  # uses (unlike LiteLLM's 'tts' alias, which bypasses it — see
  # wrappers/start-voicetts.sh) — pointed at the same VOICE_TTS_DEFAULT_VOICE
  # for consistency. Its sentence-concatenation silence-dropping bug (see
  # CLAUDE.md) only matters for multi-sentence input; HA voice-assistant
  # replies are typically one short sentence, so it's a non-issue here.
  # stt.parakeet.model_version is a strict enum upstream since cce7baf
  # (v2|v3|ultra) — any other value fails config parsing and the server never
  # comes up, so a typo in the conf falls back to v3 here instead.
  local stt_model="${VOICE_STT_MODEL:-ultra}"
  case "$stt_model" in
    v2|v3|ultra) ;;
    *) warn "VOICE_STT_MODEL='$stt_model' is not v2|v3|ultra — using v3"; stt_model=v3 ;;
  esac
  local yaml_before; yaml_before=$(hash_file "$dir/speech-server.yaml")
  cat >"$dir/speech-server.yaml" <<YAML
log_level: notice
servers:
  http:
    host: 127.0.0.1
    port: $port
  wyoming:
    host: 127.0.0.1
    port: $wport
stt:
  engine: parakeet
  parakeet:
    model_version: $stt_model
tts:
  engine: avspeech
  avspeech:
    default_voice: ${VOICE_TTS_DEFAULT_VOICE:-Katya (Enhanced)}
YAML
  /bin/chmod 644 "$dir/speech-server.yaml"

  # The binary only reads speech-server.yaml at startup — an already-running
  # instance won't notice a port/voice change until kickstarted (found the
  # hard way: added the Wyoming port here, but a live voicestt.serve kept
  # listening with the OLD config, silently 0-porting Wyoming, until
  # restarted). Same "config changed -> kickstart" pattern render_litellm_
  # config() already uses.
  if [ "$yaml_before" != "$(hash_file "$dir/speech-server.yaml")" ] && daemon_loaded com.local.voicestt.serve; then
    /bin/launchctl kickstart -k system/com.local.voicestt.serve >/dev/null 2>&1 \
      && ok "restarted com.local.voicestt.serve to pick up the updated speech-server.yaml"
  fi

  if [ ! -x /usr/bin/swift ]; then
    warn "Swift toolchain not found — install Xcode Command Line Tools: xcode-select --install"
    return 1
  fi
  # Always invoke swift build rather than skipping when a binary already
  # exists — Swift Package Manager's build is incremental (a no-op re-run
  # takes seconds), and skipping unconditionally would silently leave a
  # stale binary in place after a VOICE_REPO_REF bump or a patch-file change
  # to the source (found the hard way while developing the language patch above).
  local bin_before; bin_before=$(hash_file "$dir/.build/release/speech-server")
  log "building macos-speech-server (swift build -c release; incremental after the first run)"
  if /usr/bin/sudo -u "$TARGET_USER" -H /bin/sh -c "cd '$dir' && swift build -c release" \
        >"$LOG_DIR/voicestt-build.log" 2>&1; then
    ok "macos-speech-server built -> $dir/.build/release/speech-server"
  else
    warn "swift build failed for macos-speech-server; see $LOG_DIR/voicestt-build.log"
    return 1
  fi
  # Same reasoning as the yaml restart above: a running instance keeps the
  # OLD binary loaded in memory until kickstarted, even though the file on
  # disk is already the new one.
  if [ "$bin_before" != "$(hash_file "$dir/.build/release/speech-server")" ] && daemon_loaded com.local.voicestt.serve; then
    /bin/launchctl kickstart -k system/com.local.voicestt.serve >/dev/null 2>&1 \
      && ok "restarted com.local.voicestt.serve to run the newly built binary"
  fi
}

catalog_schema_ver() {
  # Read the "# schema: N" header line; default 1 if absent.
  local v; v=$(/usr/bin/awk -F: '/^# schema:/{gsub(/[^0-9]/,"",$2); print $2; exit}' "$1" 2>/dev/null)
  echo "${v:-1}"
}

ensure_model_catalog() {
  [ "${INSTALL_MLX:-1}" = 1 ] || return 0
  /bin/mkdir -p "$CATALOG_DIR"
  local seed="$REPO_DIR/models/catalog.tsv"
  [ -f "$seed" ] || { warn "repo seed models/catalog.tsv missing"; return 0; }
  local seedver; seedver=$(catalog_schema_ver "$seed")
  # SEED ONCE per schema: after the live file exists the TUI owns it (downloads
  # + alias picks persist). On a schema bump we back up the old file and re-seed
  # so column indices stay valid — alias assignments live in macstudio.conf and
  # downloaded models live in the HF cache, so neither is lost.
  if [ ! -f "$CATALOG_FILE" ]; then
    /usr/bin/install -m 644 "$seed" "$CATALOG_FILE"
    ok "seeded model catalog → $CATALOG_FILE (schema $seedver)"
    return 0
  fi
  local livever; livever=$(catalog_schema_ver "$CATALOG_FILE")
  if [ "$livever" != "$seedver" ]; then
    local bak="$CATALOG_FILE.bak.$(date +%Y%m%d-%H%M%S)"
    /bin/cp -f "$CATALOG_FILE" "$bak"
    /usr/bin/install -m 644 "$seed" "$CATALOG_FILE"
    warn "model catalog migrated schema $livever → $seedver (backup: $bak)"
    warn "  re-check your picks via 'llm-models' (downloads + alias assignments preserved)"
  else
    ok "model catalog present ($CATALOG_FILE, schema $livever) — left as-is (TUI-managed)"
  fi
}

# Generate /usr/local/etc/litellm.config.yaml from the active alias
# assignments. Roles: `main` (the ONE loaded oMLX text+images model) and the
# embed/rerank aliases — served by the SAME resident oMLX process. Only
# rewrites + reloads on a real change.
render_litellm_config() {
  [ "${INSTALL_MLX:-1}" = 1 ] || return 0
  local main_repo embed_repo rerank_repo tmp
  main_repo=$(catalog_repo "${ALIAS_MAIN:-}")
  if [ -z "$main_repo" ]; then
    warn "ALIAS_MAIN='${ALIAS_MAIN:-}' has no catalog repo — LiteLLM config not (re)written"
    warn "(download a model and set it as main via 'llm-models')"
    return 0
  fi
  # Every model — main AND embed/rerank — is served by the SAME resident omlx
  # process now, discoverable via its --model-dir farm entry
  # (ensure_omlx_model_dir()). Served names are the HF repo in oMLX's own
  # org--name encoding ("mlx-community--gemma-4-…", "BAAI--bge-m3") — real
  # repo names only, never self-generated ids (user rule, 2026-08-16).
  local main_served="${main_repo//\//--}"
  embed_repo=$(catalog_repo "${ALIAS_EMBED:-}")
  rerank_repo=$(catalog_repo "${ALIAS_RERANK:-}")
  local embed_served="" rerank_served=""
  [ -n "$embed_repo" ]  && embed_served="${embed_repo//\//--}"
  [ -n "$rerank_repo" ] && rerank_served="${rerank_repo//\//--}"

  # Per-model DEFAULT sampling (schema v7, cols 14-17) for the active main model.
  # We inject per-model default sampling into the LiteLLM alias; clients can
  # still override per request (drop_params drops anything the backend rejects).
  # Empty cell = omit (LiteLLM/backend default).
  local m_temp m_topp m_freq m_pres
  m_temp=$(catalog_field "${ALIAS_MAIN:-}" 14)
  m_topp=$(catalog_field "${ALIAS_MAIN:-}" 15)
  m_freq=$(catalog_field "${ALIAS_MAIN:-}" 16)
  m_pres=$(catalog_field "${ALIAS_MAIN:-}" 17)

  # emit_model <alias> <served-name> <port> [temp] [top_p] [freq_pen] [pres_pen] [max_tok] [thinking] [top_k]
  # One LiteLLM model_list entry; optional sampling lines only when non-empty.
  # extra_body carries up to two things, merged into ONE object:
  #   thinking (arg 9): "" = don't set (leave to the model/template default),
  #     "on" = force enable_thinking true, anything else non-empty = force it
  #     false (suppresses reasoning at the proxy, so clients like OpenWebUI
  #     never see a thinking block and short-output tasks aren't eaten by
  #     hidden think tokens). oMLX's wire form is the NESTED
  #     `chat_template_kwargs.enable_thinking` (confirmed via source read of omlx/server.py
  #     AND live-tested) — unlike mlx_vlm.server's old top-level `enable_thinking` key.
  #     Since the oMLX v0.5.7 bump the Gemma template default flipped to
  #     thinking-OFF (verified live 2026-08-11: without the kwarg, main answered
  #     a multi-step math prompt with 8 completion tokens and no
  #     reasoning_content; with enable_thinking:true the same prompt produced a
  #     783-char reasoning trace) — so 'main' now pins thinking ON explicitly
  #     instead of trusting the default, else main == main-fast in behavior.
  #   top_k (arg 10) non-empty -> Gemma's reference sampling. top_k is NOT a native OpenAI
  #     param, so it MUST ride in extra_body (catalog has no top_k column). At temperature 0
  #     it is inert, so we don't bother passing it to deterministic aliases.
  # LiteLLM forwards extra_body verbatim (drop_params leaves it untouched).
  emit_model() {
    # api_key: oMLX has no auth when OMLX_API_KEY is unset (the common case,
    # OMLX_BIND_HOST=127.0.0.1), so "dummy" is fine then — but once an admin
    # sets OMLX_API_KEY (required before ever binding oMLX to the LAN),
    # oMLX enforces it for EVERY caller including this one, so it must ride
    # along here too.
    printf '  - model_name: %s\n    litellm_params:\n      model: openai/%s\n      api_base: http://127.0.0.1:%s/v1\n      api_key: %s\n' "$1" "$2" "$3" "${OMLX_API_KEY:-dummy}"
    [ -n "${4:-}" ] && printf '      temperature: %s\n' "$4"
    [ -n "${5:-}" ] && printf '      top_p: %s\n' "$5"
    [ -n "${6:-}" ] && printf '      frequency_penalty: %s\n' "$6"
    [ -n "${7:-}" ] && printf '      presence_penalty: %s\n' "$7"
    [ -n "${8:-}" ] && printf '      max_tokens: %s\n' "$8"
    local _eb="" _think=""
    case "${9:-}" in
      "") ;;
      on) _think=true ;;
      *)  _think=false ;;
    esac
    if [ -n "$_think" ] && [ -n "${10:-}" ]; then
      _eb=$(printf '{"chat_template_kwargs": {"enable_thinking": %s}, "top_k": %s}' "$_think" "${10}")
    elif [ -n "$_think" ]; then
      _eb=$(printf '{"chat_template_kwargs": {"enable_thinking": %s}}' "$_think")
    elif [ -n "${10:-}" ]; then
      _eb=$(printf '{"top_k": %s}' "${10}")
    fi
    [ -n "$_eb" ] && printf '      extra_body: %s\n' "$_eb"
    return 0
  }
  tmp=$(/usr/bin/mktemp -t macstudio-litellm)
  {
    echo "# Managed by setup.sh -> render_litellm_config(). Do not edit by hand;"
    echo "# change aliases via 'llm-models'. Apps see only model_name aliases."
    echo "model_list:"
    # main: Gemma reference sampling (temp/top_p from catalog, top_k via extra_body);
    # thinking pinned ON at the proxy (emit_model arg 9 = on) — since oMLX
    # v0.5.7 the template default is thinking-OFF, so relying on "a reasoning
    # model thinks by default" no longer holds (see emit_model comment).
    # main-fast: thinking ALWAYS off at the proxy (emit_model arg 9).
    emit_model main "$main_served" "${MAIN_BACKEND_PORT:-18000}" "$m_temp" "$m_topp" "$m_freq" "$m_pres" "" on "${GEMMA_TOP_K:-64}"
    # main-fast = SAME loaded gemma model as 'main' (shares :18000 -> only ONE resident),
    # exactly 'main' sampling but thinking OFF at the proxy
    # (fast, non-reasoning chat / tools / web / cron / email). (main-metadata was retired.)
    if [ "${PRESET_ALIASES:-1}" = 1 ]; then
      emit_model main-fast "$main_served" "${MAIN_BACKEND_PORT:-18000}" "$m_temp" "$m_topp" "$m_freq" "$m_pres" "" off "${GEMMA_TOP_K:-64}"
    fi
    # Embeddings + reranking now served by the SAME resident omlx process as
    # main (<org>--<name> served-name, MAIN_BACKEND_PORT). 'embed' uses the generic
    # 'openai/<served-name>' provider — the SAME mechanism 'main'/'image' use —
    # confirmed working (verified live 2026-07-13: 1024-dim vectors from
    # /v1/embeddings). 'rerank' CANNOT use a bare 'openai/' provider — LiteLLM's
    # rerank_api/main.py has no OpenAI branch and raises "Unsupported provider:
    # openai" (confirmed live 2026-07-13). It uses the 'infinity/<served-name>'
    # provider instead: despite the name, LiteLLM's InfinityRerankConfig is
    # just a generic Cohere/Jina-shaped /rerank client (posts to
    # "<api_base>/rerank"), and oMLX's own /v1/rerank route is explicitly
    # documented as "Cohere/Jina-compatible" — so pointing the infinity
    # provider's api_base at the SAME :18000/v1 (oMLX's port, not a separate
    # Infinity daemon) works. Emitted only when the catalog id resolves
    # (download first).
    if [ -n "$embed_served" ]; then
      printf '  - model_name: embed\n    litellm_params:\n      model: openai/%s\n      api_base: http://127.0.0.1:%s/v1\n      api_key: %s\n    model_info:\n      mode: embedding\n' \
        "$embed_served" "${MAIN_BACKEND_PORT:-18000}" "${OMLX_API_KEY:-dummy}"
    fi
    if [ -n "$rerank_served" ]; then
      # return_documents: false — oMLX's own default is true, always nesting
      # document as {"text": ...} (real Cohere shape). LiteLLM's Infinity
      # transformer instead expects document to be a bare string (Infinity's
      # own historical shape) and crashes on the nested form. litellm_params
      # keys are spread directly into litellm.arerank(), so this static
      # false suppresses the field on the oMLX side entirely — sidesteps the
      # mismatch rather than fighting it. Confirmed live 2026-07-13.
      printf '  - model_name: rerank\n    litellm_params:\n      model: infinity/%s\n      api_base: http://127.0.0.1:%s/v1\n      api_key: %s\n      return_documents: false\n    model_info:\n      mode: rerank\n' \
        "$rerank_served" "${MAIN_BACKEND_PORT:-18000}" "${OMLX_API_KEY:-dummy}"
    fi
    # FLUX image generation via the on-demand mflux backend (mflux-server.py).
    # Uses the SAME generic 'openai/<served-name>' provider every other alias
    # uses — mflux-server.py speaks OpenAI's /v1/images/generations shape
    # directly, so LiteLLM just forwards. Gated purely on INSTALL_IMAGES, not
    # a catalog id: image generation is deliberately NOT a 4th catalog role
    # (see CLAUDE.md).
    if [ "${INSTALL_IMAGES:-0}" = 1 ]; then
      printf '  - model_name: image\n    litellm_params:\n      model: openai/mflux-%s\n      api_base: http://127.0.0.1:%s/v1\n      api_key: dummy\n    model_info:\n      mode: image_generation\n' \
        "${MFLUX_MODEL:-dev}" "${IMAGES_PUBLIC_PORT:-5005}"
    fi
    # Speech-to-Text via the on-demand FluidAudio backend (macos-speech-server,
    # Parakeet engine, Apple Neural Engine — measured zero GPU contention with
    # the resident main LLM, unlike a GPU/MLX-based alternative that was tried
    # and rejected; see CLAUDE.md's "Voice" bullet). Same generic
    # 'openai/<served-name>' provider as 'image' — the backend speaks OpenAI's
    # /v1/audio/transcriptions shape directly and, unlike mflux-server.py,
    # doesn't actually look at the 'model' field (engine choice is fixed by
    # its own config, rendered by ensure_voice_project()).
    if [ "${INSTALL_VOICE:-0}" = 1 ]; then
      printf '  - model_name: stt\n    litellm_params:\n      model: openai/parakeet\n      api_base: http://127.0.0.1:%s/v1\n      api_key: dummy\n    model_info:\n      mode: audio_transcription\n' \
        "${VOICESTT_PUBLIC_PORT:-5006}"
    fi
    # Text-to-Speech via the on-demand say-tts-server.py backend (plain
    # `say`/AVSpeechSynthesizer, NOT macos-speech-server's bundled avspeech
    # engine — measured faster and bug-free, see wrappers/start-voicetts.sh).
    # NOTE: LiteLLM's own /v1/audio/speech routing REQUIRES a 'voice' key to be
    # PRESENT in the client's raw request body — Router.aspeech(voice: str, ...)
    # has no default, and `data` is parsed straight from the request with no
    # config-level merge before dispatch (verified against the installed
    # litellm source) — a totally MISSING 'voice' key 500s inside LiteLLM
    # itself, before ever reaching say-tts-server.py. A static litellm_params
    # default here does NOT help (tried, confirmed empirically ineffective for
    # this specific endpoint/failure mode). The client must always send a
    # 'voice' key — an EMPTY STRING is fine (say-tts-server.py falls back to
    # VOICE_TTS_DEFAULT_VOICE for that) — see INTEGRATIONS.md's Open WebUI
    # section, which documents setting AUDIO_TTS_VOICE explicitly rather than
    # leaving it unset.
    if [ "${INSTALL_VOICE:-0}" = 1 ]; then
      printf '  - model_name: tts\n    litellm_params:\n      model: openai/say\n      api_base: http://127.0.0.1:%s/v1\n      api_key: dummy\n    model_info:\n      mode: audio_speech\n' \
        "${VOICETTS_PUBLIC_PORT:-5007}"
    fi
    # No separate 'vision' alias: the unified 'main' already does images, so the chat set
    # is intentionally main / main-fast (plus the embed / rerank / image utility aliases above).
    echo "litellm_settings:"
    echo "  drop_params: true"
    # Long docs/OCR generations can run minutes — raise the gateway timeout and
    # do NOT retry (re-running a 20-min generation 2x is wasteful, not helpful).
    printf '  request_timeout: %s\n' "${LLM_REQUEST_TIMEOUT:-3600}"
    echo "  num_retries: 0"
    # The gateway is deliberately open on the LAN: no master key, clients send
    # any value (the docs use sk-local) — see INTEGRATIONS.md "Authentication".
    # LiteLLM 1.108 refuses to start in that state ("UnsafeMasterKeyError …
    # no master key is set") unless it is stated explicitly here. 1.102.4
    # ignores the key, so rolling the pin back keeps working (tested both).
    echo "general_settings:"
    echo "  dangerously_permit_weak_or_unset_master_key: true"
  } >"$tmp"

  if [ "$(hash_file "$tmp")" = "$(hash_file "$LITELLM_CONFIG_FILE")" ]; then
    /bin/rm -f "$tmp"
    ok "litellm config up to date"
    if [ -n "${LITELLM_VENV_BUMPED:-}" ] && daemon_running com.local.litellm.proxy; then
      /bin/launchctl kickstart -k system/com.local.litellm.proxy >/dev/null 2>&1 \
        && ok "restarted com.local.litellm.proxy to pick up litellm ($LITELLM_VENV_BUMPED)"
    fi
    LITELLM_VENV_BUMPED=""
    return 0
  fi
  # 640 root:staff, NOT world-readable: this file embeds OMLX_API_KEY. The
  # litellm daemon runs as TARGET_USER (in group staff), so it can still read it.
  /usr/bin/install -m 640 -o root -g staff "$tmp" "$LITELLM_CONFIG_FILE"
  /bin/rm -f "$tmp"
  ok "litellm config written → $LITELLM_CONFIG_FILE (main=${ALIAS_MAIN}, embed=${ALIAS_EMBED:-none}, rerank=${ALIAS_RERANK:-none}, image=$([ "${INSTALL_IMAGES:-0}" = 1 ] && echo "${MFLUX_MODEL:-dev}-q${MFLUX_QUANTIZE:-8}" || echo none), voice=$([ "${INSTALL_VOICE:-0}" = 1 ] && echo "stt+tts (${VOICE_TTS_DEFAULT_VOICE:-default})" || echo none))"
  if daemon_loaded com.local.litellm.proxy; then
    /bin/launchctl kickstart -k system/com.local.litellm.proxy >/dev/null 2>&1 \
      && ok "restarted litellm to pick up new routing${LITELLM_VENV_BUMPED:+ and litellm ($LITELLM_VENV_BUMPED)}"
  fi
  LITELLM_VENV_BUMPED=""
}

render_wrappers() {
  local changed=0 name dst
  for src in "$REPO_DIR"/wrappers/*.sh; do
    name=$(basename "$src")
    dst="$LIBEXEC_DIR/$name"
    if install_if_different "$src" "$dst" 755; then
      changed=$((changed+1)); ok "updated $dst"
    fi
  done
  # set-iogpu-wired-limit.sh belongs in sbin
  if install_if_different "$REPO_DIR/wrappers/set-iogpu-wired-limit.sh" "$SBIN_DIR/set-iogpu-wired-limit.sh" 755; then
    changed=$((changed+1)); ok "updated $SBIN_DIR/set-iogpu-wired-limit.sh"
  fi
  [ "$changed" -eq 0 ] && ok "wrappers up to date"
}

# Daemon label a service .py belongs to, for the post-update hot-restart in
# render_services. The ondemand-proxy.py proxies are deliberately ABSENT —
# restarting them would drop in-flight LLM/OCR requests; they pick the new
# code up on their next natural restart.
service_py_label() {
  case "$1" in
    mqtt-bridge.py)        echo com.local.mqtt.bridge ;;
    dashboard.py)          echo com.local.dashboard ;;
    silicon-exporter.py)   echo com.local.silicon.exporter ;;
    ondemand-exporter.py)  echo com.local.ondemand.exporter ;;
    paperless-ocr.py)      echo com.local.paperless.ocr ;;
    meetings-server.py)    echo com.local.meetings ;;
    voicetodo.py)          echo com.local.voicetodo ;;
    docsearch.py)          echo com.local.docsearch ;;
    vnc-secfilter.py)      echo com.local.vncfilter ;;
    *) echo "" ;;
  esac
}

render_services() {
  local changed=0 restart_labels=""
  for src in "$REPO_DIR"/services/*.py; do
    local name dst; name=$(basename "$src"); dst="$LIBEXEC_DIR/$name"
    if install_if_different "$src" "$dst" 755; then
      changed=$((changed+1)); ok "updated $dst"
      local _lbl; _lbl=$(service_py_label "$name")
      [ -n "$_lbl" ] && restart_labels="$restart_labels $_lbl"
      if [ "$name" = ondemand-proxy.py ]; then
        # Shared by EVERY on-demand proxy — there is no single label to map, so
        # restart all loaded on-demand *.proxy daemons (found the hard way
        # 2026-09-08: the kickstart-via-sudo fix would otherwise have sat on
        # disk while the running proxies kept executing the old code until the
        # next reboot). com.local.litellm.proxy is the LiteLLM GATEWAY, not an
        # ondemand-proxy.py instance — never bounce it for a proxy-code change
        # (the first rollout did, costing an unnecessary gateway restart).
        local _p
        for _p in "${ALL_LABELS[@]}"; do
          case "$_p" in
            com.local.litellm.*) ;;
            *.proxy) restart_labels="$restart_labels $_p" ;;
          esac
        done
      fi
    fi
  done
  if install_if_different "$REPO_DIR/services/llm-watchdog.sh" "$LIBEXEC_DIR/llm-watchdog.sh" 755; then
    changed=$((changed+1)); ok "updated $LIBEXEC_DIR/llm-watchdog.sh"
  fi
  if install_if_different "$REPO_DIR/services/weekly-autoupdate.sh" "$SBIN_DIR/weekly-autoupdate.sh" 755; then
    changed=$((changed+1)); ok "updated $SBIN_DIR/weekly-autoupdate.sh"
  fi
  if install_if_different "$REPO_DIR/services/motd-compose.sh" "$SBIN_DIR/motd-compose.sh" 755; then
    changed=$((changed+1)); ok "updated $SBIN_DIR/motd-compose.sh"
  fi
  # The dashboard SPA is a data file dashboard.py re-reads from disk (mtime
  # cache) — an html-only change needs NO daemon restart, so it is deliberately
  # not mapped in service_py_label.
  if [ -f "$REPO_DIR/services/dashboard-ui.html" ] \
     && install_if_different "$REPO_DIR/services/dashboard-ui.html" "$LIBEXEC_DIR/dashboard-ui.html" 644; then
    changed=$((changed+1)); ok "updated $LIBEXEC_DIR/dashboard-ui.html"
  fi
  # Same for the meeting recorder's page (meetings-server.py reads it per request).
  if [ -f "$REPO_DIR/services/meetings-ui.html" ] \
     && install_if_different "$REPO_DIR/services/meetings-ui.html" "$LIBEXEC_DIR/meetings-ui.html" 644; then
    changed=$((changed+1)); ok "updated $LIBEXEC_DIR/meetings-ui.html"
  fi
  # And the document search page (docsearch.py reads it per request).
  if [ -f "$REPO_DIR/services/docsearch-ui.html" ] \
     && install_if_different "$REPO_DIR/services/docsearch-ui.html" "$LIBEXEC_DIR/docsearch-ui.html" 644; then
    changed=$((changed+1)); ok "updated $LIBEXEC_DIR/docsearch-ui.html"
  fi
  # A .py-only change doesn't touch the plist, so render_all_plists sees no
  # diff and never restarts the daemon — it would keep running stale code.
  local _lbl
  for _lbl in $restart_labels; do
    if daemon_loaded "$_lbl"; then
      /bin/launchctl kickstart -k "system/$_lbl" >/dev/null 2>&1 \
        && ok "restarted $_lbl with updated code"
    fi
  done
  [ "$changed" -eq 0 ] && ok "services up to date"
}

render_bin() {
  local changed=0
  for src in "$REPO_DIR"/bin/*; do
    [ -f "$src" ] || continue
    local name dst; name=$(basename "$src"); dst="$BIN_DIR/$name"
    if install_if_different "$src" "$dst" 755; then changed=$((changed+1)); ok "updated $dst"; fi
  done
  [ "$changed" -eq 0 ] && ok "user commands up to date"
}

render_all_plists() {
  local any_changed=0
  for label in "${ALL_LABELS[@]}"; do
    local src="$REPO_DIR/daemons/$label.plist"
    local dst="$PLIST_DIR/$label.plist"
    if [ ! -f "$src" ]; then
      warn "plist template missing in repo: $src"
      continue
    fi
    # Skip optional services per config
    case "$label" in
      com.local.omlx.main)
        # Text/embed/rerank engine: oMLX (unified text+vision+embed+rerank,
        # ONE resident process). The one always-on main.
        [ "${INSTALL_MLX:-1}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.litellm.*)
        [ "${INSTALL_MLX:-1}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.images.*)
        # On-demand FLUX image generation (mflux, MLX-native). Catalog-
        # independent (see CLAUDE.md) — fronted through LiteLLM's 'image' alias.
        [ "${INSTALL_IMAGES:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.voicestt.*|com.local.voicetts.*|com.local.voicewyoming.*)
        # On-demand Speech-to-Text (FluidAudio/Parakeet, ANE) + Text-to-Speech
        # (plain `say`) — two separate backends fronted through LiteLLM's
        # 'stt'/'tts' aliases. Catalog-independent (see CLAUDE.md).
        # com.local.voicewyoming.proxy is a THIRD proxy in front of the SAME
        # voicestt.serve backend (no separate .serve daemon) — native Home
        # Assistant voice-pipeline integration (Wyoming protocol carries both
        # STT and TTS on one port).
        [ "${INSTALL_VOICE:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.immich.*)  [ "${INSTALL_IMMICH:-0}"  = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.docling.*) [ "${INSTALL_DOCLING:-1}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.node.exporter|com.local.silicon.exporter|com.local.ondemand.exporter)
        [ "${INSTALL_EXPORTERS:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.llm.watchdog)
        [ "${INSTALL_WATCHDOG:-1}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.mqtt.bridge)
        [ "${INSTALL_MQTT:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.dashboard)
        # Web dashboard (browser control). Root daemon like the MQTT bridge.
        [ "${INSTALL_DASHBOARD:-1}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.vncfilter)
        # RFB security-type filter in front of :5900 (strips Apple/ARD auth so
        # only the shared VNC_PASSWORD is offered). Runs as TARGET_USER, stdlib.
        [ "${INSTALL_REMOTE:-1}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.novnc)
        # Browser VNC bridge (websockify -> vncfilter -> :5900). Runs as TARGET_USER;
        # needs the novnc venv + Screen Sharing enabled (INSTALL_REMOTE).
        { [ "${INSTALL_NOVNC:-1}" = 1 ] && [ "${INSTALL_REMOTE:-1}" = 1 ]; } || { remove_plist "$label"; continue; } ;;
      com.local.paperless.ocr)
        # Apple-Vision searchable-PDF worker for paperless-ngx. Runs as ROOT (see the plist:
        # macOS Local Network Privacy blocks the non-Apple venv python from the LAN as a user);
        # needs its own venv (ocrmac/pymupdf/requests). It chowns the files it writes back to
        # TARGET_USER so archived originals stay reachable over SMB.
        [ "${INSTALL_PAPERLESS_OCR:-0}" = 1 ] || { remove_plist "$label"; /bin/rm -f /var/macstudio/paperless-ocr-status; continue; } ;;
      com.local.beszel.agent)
        # Beszel monitoring agent (brew). ROOT daemon, not `brew services` (a LaunchAgent
        # that only runs while TARGET_USER is logged in — nobody is after a reboot) and
        # not TARGET_USER (Local Network Privacy blocks non-Apple binaries from the LAN).
        [ "${INSTALL_BESZEL:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.meetings)
        # Meeting transcription server + web page (stdlib python, TARGET_USER). The
        # microphone side is the LaunchAgent com.local.meetings.capture, handled by
        # ensure_meetings_capture() — not in ALL_LABELS (different launchd domain).
        [ "${INSTALL_MEETINGS:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.voicetodo)
        # Voice to-do logic + LAN API (stdlib python, TARGET_USER). Reminders access goes
        # through the LaunchAgent com.local.voicetodo.bridge (ensure_voicetodo_bridge).
        [ "${INSTALL_VOICETODO:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
      com.local.docsearch)
        # Own search index over paperless-ngx (stdlib python, TARGET_USER). The index in
        # DOCSEARCH_DATA_DIR is kept when it is switched off.
        [ "${INSTALL_DOCSEARCH:-0}" = 1 ] || { remove_plist "$label"; continue; } ;;
    esac
    local before_hash; before_hash=$(hash_file "$dst")
    render_template "$src" "$dst" 644 root:wheel || true
    local after_hash; after_hash=$(hash_file "$dst")
    if [ "$before_hash" != "$after_hash" ]; then
      any_changed=1
      ok "plist updated: $label"
      reload_plist_if_changed "$label" changed
    else
      reload_plist_if_changed "$label" unchanged
    fi
  done
  [ "$any_changed" = 0 ] && ok "plists up to date"
}

remove_plist() {
  local label=$1
  local dst="$PLIST_DIR/$label.plist"
  bootout_plist "$label"
  if [ -f "$dst" ]; then
    /bin/rm -f "$dst"
    ok "removed $dst (disabled by config)"
  fi
}

render_motd() {
  if [ ! -f "$REPO_DIR/motd.txt" ]; then return 0; fi
  # Back up the original once
  if [ ! -f "$MOTD_BACKUP" ] && [ -f "$MOTD_FILE" ]; then
    /bin/cp -f "$MOTD_FILE" "$MOTD_BACKUP"
  fi
  # Two layers: the static template renders into $MOTD_BASE; motd-compose.sh
  # then writes /etc/motd = base + an optional "action needed" block for the
  # runtime flags the weekly autoupdate leaves (/var/macstudio/*-pending). The
  # autoupdate re-runs the composer itself, so the block appears/clears without
  # an --apply. Both steps write only on a real diff.
  render_template "$REPO_DIR/motd.txt" "$MOTD_BASE" 644 root:wheel || true
  if [ -x "$SBIN_DIR/motd-compose.sh" ]      && "$SBIN_DIR/motd-compose.sh" "$MOTD_BASE" "$MOTD_FILE"; then
    ok "motd updated"
  fi
  # Ensure sshd actually shows it
  if [ -f /etc/ssh/sshd_config ] \
     && /usr/bin/grep -qiE '^\s*PrintMotd\s+no' /etc/ssh/sshd_config; then
    warn "/etc/ssh/sshd_config has 'PrintMotd no' — banner will not show on SSH login"
  fi
}

apply_iogpu_wired_limit() {
  local current target
  current=$(/usr/sbin/sysctl -n iogpu.wired_limit_mb 2>/dev/null || echo 0)
  target="${IOGPU_WIRED_LIMIT_MB:-30720}"
  if [ "$current" = "$target" ]; then
    ok "iogpu.wired_limit_mb already $target"
  else
    /usr/sbin/sysctl -w iogpu.wired_limit_mb="$target" >/dev/null \
      && ok "iogpu.wired_limit_mb set to $target (was $current)" \
      || warn "failed to set iogpu.wired_limit_mb"
  fi
}

apply_pmset() {
  # These settings are idempotent; pmset prints nothing when already set.
  /usr/bin/pmset -a autorestart 1 sleep 0 displaysleep 0 disksleep 0 \
                    powernap 0 standby 0 tcpkeepalive 1 womp 1 >/dev/null 2>&1 || true
  ok "pmset applied (autorestart=1, sleep=0, powernap=0)"
}

apply_os_trim() {
  [ "${INSTALL_MLX:-1}" = 1 ] && /usr/bin/mdutil -i off "${HF_CACHE_DIR:-/Users/mac/.cache/huggingface}" >/dev/null 2>&1 || true
  /usr/bin/mdutil -i off "$LOG_DIR"       >/dev/null 2>&1 || true
  sudo -u "$TARGET_USER" defaults write com.apple.SubmitDiagInfo AutoSubmit -bool false 2>/dev/null || true
  sudo -u "$TARGET_USER" defaults write com.apple.CrashReporter DialogType none 2>/dev/null || true
  sudo -u "$TARGET_USER" defaults write com.apple.assistant.support "Assistant Enabled" -bool false 2>/dev/null || true
  ok "OS trim applied (Spotlight off on models/logs, analytics/crash/Siri disabled)"
}

write_repo_pointer() {
  /bin/mkdir -p "$(dirname "$REPO_POINTER_FILE")"
  printf 'SETUP_SH=%s/setup.sh\nREPO_DIR=%s\n' "$REPO_DIR" "$REPO_DIR" >"$REPO_POINTER_FILE"
  /bin/chmod 644 "$REPO_POINTER_FILE"
}

# Extend sudo's secure_path with /opt/homebrew/bin so `sudo mactop` /
# `sudo macmon` work without typing a full path. Removed cleanly when
# INSTALL_TUI=0. Validated with `visudo -cf` before being kept.
apply_tui_sudoers() {
  local f=/etc/sudoers.d/macstudio-tui
  if [ "${INSTALL_TUI:-1}" != 1 ]; then
    if [ -e "$f" ]; then
      /bin/rm -f "$f" && ok "removed $f"
    fi
    return 0
  fi
  # secure_path is a single string in sudo 1.9.x, not a list — `+=` is
  # rejected, so we set the full path here. /opt/homebrew/bin first so brew
  # binaries win over identically-named system tools.
  local desired='Defaults secure_path = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"'
  if [ -f "$f" ] && /usr/bin/grep -qxF "$desired" "$f"; then
    ok "$f present"
    return 0
  fi
  printf '%s\n' "$desired" >"$f"
  /usr/sbin/chown root:wheel "$f"
  /bin/chmod 440 "$f"
  if ! /usr/sbin/visudo -cf "$f" >/dev/null 2>&1; then
    warn "$f failed visudo check — removing"
    /bin/rm -f "$f"
    return 1
  fi
  ok "wrote $f"
}

apply_ondemand_sudoers() {
  # services/ondemand-proxy.py (shared by every on-demand backend: images,
  # voicestt, voicetts, docling, immich) calls `sudo -n launchctl stop
  # <label>` to put an idle backend to sleep. A PLAIN, non-root `launchctl
  # stop` on a system-domain LaunchDaemon fails outright with "Not
  # privileged to stop service" — confirmed live 2026-07-30 (see
  # docs/immich-ml-idle-sleep-bug.md): every on-demand backend was silently
  # never going to sleep for exactly this reason, masked because the old
  # code discarded launchctl's returncode/stderr entirely. Narrowly scoped to
  # the sub-commands the proxy actually needs (with the label pattern baked in)
  # — NOT the whole binary: a bare `NOPASSWD: /bin/launchctl` would let
  # TARGET_USER run `sudo launchctl bootstrap <plist>` / `submit`, i.e.
  # arbitrary root code, which is no better than NOPASSWD:ALL. Exactly two
  # sub-commands are granted: `stop com.local.*` (idle-sleep) and `kickstart -k
  # system/com.local.*` (wake/restart). An UNprivileged `kickstart -k` works on
  # a STOPPED system daemon — which is why waking always worked — but fails
  # with "Operation not permitted" when the backend is running-but-wedged:
  # confirmed live 2026-09-08 when the Wyoming fd-leak left speech-server alive
  # yet resetting every connection, and com.local.voicewyoming.proxy spent 34h
  # in a 5-min kickstart/back-off loop unable to restart it. The proxy tries
  # the plain kickstart first and only falls back to `sudo -n` on failure, so a
  # missing grant degrades to the old behaviour instead of breaking waking.
  local f=/etc/sudoers.d/macstudio-ondemand
  local user="${TARGET_USER:-mac}"
  # Never build a sudoers line from an unvalidated user (visudo -cf checks
  # syntax, not semantics — 'evil ALL=(ALL) NOPASSWD: ALL #' passes).
  if ! valid_catalog_id "$user" || ! /usr/bin/id -u "$user" >/dev/null 2>&1; then
    warn "refusing to write $f: TARGET_USER '$user' is not a safe, existing account"
    return 1
  fi
  local desired
  desired=$(printf '%s\n%s' \
    "$user ALL=(root) NOPASSWD: /bin/launchctl stop com.local.*" \
    "$user ALL=(root) NOPASSWD: /bin/launchctl kickstart -k system/com.local.*")
  if [ -f "$f" ] && [ "$(/bin/cat "$f")" = "$desired" ]; then
    ok "$f present"
    return 0
  fi
  printf '%s\n' "$desired" >"$f"
  /usr/sbin/chown root:wheel "$f"
  /bin/chmod 440 "$f"
  if ! /usr/sbin/visudo -cf "$f" >/dev/null 2>&1; then
    warn "$f failed visudo check — removing"
    /bin/rm -f "$f"
    return 1
  fi
  ok "wrote $f"
}

# ===========================================================================
# Orchestration
# ===========================================================================

ensure_dashboard_token() {
  # Generate the web-dashboard access token ONCE (empty = not yet generated).
  # Idempotent: an existing token is never touched — rotate by clearing
  # DASHBOARD_TOKEN (menu 4) and re-running --apply. The dashboard daemon
  # re-reads the conf per auth check, so no restart is needed after rotation.
  [ "${INSTALL_DASHBOARD:-1}" = 1 ] || return 0
  if [ -n "${DASHBOARD_TOKEN:-}" ]; then
    ok "dashboard token present"
    return 0
  fi
  local t
  t=$(/usr/bin/openssl rand -hex 16 2>/dev/null)
  if [ -z "$t" ]; then
    warn "openssl rand failed — dashboard token NOT generated (dashboard will refuse all logins)"
    return 0
  fi
  save_config_key DASHBOARD_TOKEN "$t"
  export DASHBOARD_TOKEN="$t"
  # Don't echo the token — --apply output can be captured to a log. It's in the conf.
  ok "dashboard token generated (stored in $CONF_FILE)"
  ok "  (log in at http://$(/bin/hostname 2>/dev/null || echo localhost):${DASHBOARD_PORT:-8090})"
}

mqtt_apply_warnings() {
  [ "${INSTALL_MQTT:-0}" = 1 ] || return 0
  if [ -z "${MQTT_HOST:-}" ]; then
    warn "INSTALL_MQTT=1 but MQTT_HOST is empty — the bridge will idle until you set it (menu 4)."
  fi
  if [ "${INSTALL_EXPORTERS:-0}" != 1 ]; then
    warn "INSTALL_MQTT=1 but INSTALL_EXPORTERS=0 — power/GPU sensors will be 'unavailable' in Home Assistant"
    warn "  (the bridge scrapes the silicon exporter on :${SILICON_EXPORTER_PORT:-9101}). Enable exporters in menu 'Select services' to get them."
  fi
}

# --- Meeting recorder (INSTALL_MEETINGS) -------------------------------------
# Two halves, because macOS grants microphone access (TCC) only to a process in a
# GUI session, attributed to its "responsible" app. Verified 2026-11-30: ffmpeg
# started over SSH → tccd "Refusing TCCAccessRequest for service
# kTCCServiceMicrophone … in background session", and ffmpeg hangs forever.
#   - com.local.meetings.capture: LaunchAgent in MEETINGS_SESSION_USER's auto-login
#     session (the account Colima already uses). It runs MeetingRecorder.app
#     (services/meetings-app, ad-hoc signed), which asks for the microphone once and
#     runs wrappers/start-meetings-capture.sh; that script's ffmpeg inherits the
#     grant (tccd logs the app as "responsible"). It only writes WAV chunks.
#   - com.local.meetings: normal LaunchDaemon (TARGET_USER) — transcription via the
#     stt backend, meetings, web page. In ALL_LABELS like every other service.
# Both share MEETINGS_DATA_DIR through group staff.
# Re-load a LaunchAgent in gui/<uid> after its plist changed. bootout returns before the
# old process has exited, and a bootstrap right after it fails ("Input/output error") —
# seen 2026-12-09: com.local.voicetodo.bridge stayed unloaded until bootstrapped by hand.
# Wait until the label is gone, then retry the bootstrap for a while.
gui_agent_reload() {
  local uid=$1 label=$2 plist=$3 i
  /bin/launchctl bootout "gui/$uid/$label" 2>/dev/null || true
  for i in 1 2 3 4 5 6 7 8 9 10; do
    /bin/launchctl print "gui/$uid/$label" >/dev/null 2>&1 || break
    /bin/sleep 1
  done
  for i in 1 2 3 4 5; do
    /bin/launchctl bootstrap "gui/$uid" "$plist" 2>/dev/null && return 0
    /bin/sleep 2
  done
  return 1
}

meetings_agent_plist() {
  echo "/Users/${MEETINGS_SESSION_USER:-colima-svc}/Library/LaunchAgents/$MEETINGS_AGENT_LABEL.plist"
}

ensure_meetings_dirs() {
  [ "${INSTALL_MEETINGS:-0}" = 1 ] || return 0
  # MCP token: generated once (same idempotent pattern as DASHBOARD_TOKEN)
  if [ "${MEETINGS_MCP:-0}" = 1 ] && [ -z "${MEETINGS_MCP_TOKEN:-}" ]; then
    MEETINGS_MCP_TOKEN=$(/usr/bin/openssl rand -hex 24)
    save_config_key MEETINGS_MCP_TOKEN "$MEETINGS_MCP_TOKEN"
    export MEETINGS_MCP_TOKEN
    ok "generated MEETINGS_MCP_TOKEN (in $CONF_FILE)"
  fi
  local d="${MEETINGS_DATA_DIR:-/Users/Shared/meetings}"
  /bin/mkdir -p "$d/spool" "$d/run" "$d/sessions"
  /usr/sbin/chown "${TARGET_USER:-mac}:staff" "$d" "$d/spool" "$d/run" "$d/sessions"
  /bin/chmod 2775 "$d" "$d/spool" "$d/run" "$d/sessions"
  # launchd opens the agent's log as the session user; ensure_dirs keeps LOG_DIR
  # files group-staff-writable (660), so it only has to exist.
  [ -f "$LOG_DIR/meetings-capture.log" ] || /usr/bin/install -m 660 -o "${MEETINGS_SESSION_USER:-colima-svc}" -g staff /dev/null "$LOG_DIR/meetings-capture.log"
}

remove_meetings_capture() {
  local uid plist; plist=$(meetings_agent_plist)
  if uid=$(/usr/bin/id -u "${MEETINGS_SESSION_USER:-colima-svc}" 2>/dev/null); then
    /bin/launchctl bootout "gui/$uid/$MEETINGS_AGENT_LABEL" 2>/dev/null || true
  fi
  if [ -f "$plist" ]; then /bin/rm -f "$plist"; ok "removed $plist (disabled by config)"; fi
  if [ -d "$MEETINGS_APP" ]; then /bin/rm -rf "$MEETINGS_APP"; ok "removed $MEETINGS_APP"; fi
  /bin/rm -f /var/macstudio/meetings-capture.sha256
  # the agent's state files would otherwise show a stale "capture agent" on the page
  local r="${MEETINGS_DATA_DIR:-/Users/Shared/meetings}/run"
  /bin/rm -f "$r/capture" "$r/paused" "$r/mic_access" "$r/rotate"
}

# Builds MeetingRecorder.app ONLY when its source changed: every build gets a new
# ad-hoc signature, and macOS then asks for the microphone again (Allow on the Mac
# screen). Runs after render_wrappers (needs the installed capture script).
ensure_meetings_capture() {
  if [ "${INSTALL_MEETINGS:-0}" != 1 ] || [ "${MEETINGS_ROOM_CAPTURE:-1}" != 1 ]; then remove_meetings_capture; return 0; fi
  local user="${MEETINGS_SESSION_USER:-colima-svc}" uid plist
  plist=$(meetings_agent_plist)
  if ! uid=$(/usr/bin/id -u "$user" 2>/dev/null); then
    warn "MEETINGS_SESSION_USER '$user' does not exist — create the auto-login account first (see CLAUDE.md, Immich-ML), then re-run --apply"
    return 1
  fi

  local src="$REPO_DIR/services/meetings-app" want have rebuilt=0
  want=$(/bin/cat "$src/main.swift" "$src/Info.plist" | /usr/bin/shasum -a 256 | awk '{print $1}')
  have=$(/bin/cat "$MEETINGS_APP/Contents/Resources/source.sha256" 2>/dev/null || true)
  if [ "$want" != "$have" ] || [ ! -x "$MEETINGS_APP/Contents/MacOS/MeetingRecorder" ]; then
    local tmp b; tmp=$(/usr/bin/mktemp -d -t meetings-app); b="$tmp/MeetingRecorder.app"
    /bin/mkdir -p "$b/Contents/MacOS" "$b/Contents/Resources"
    /bin/cp "$src/Info.plist" "$b/Contents/Info.plist"
    # The source stamp goes in BEFORE codesign — writing into the bundle afterwards
    # would break its seal, and TCC checks the signature.
    echo "$want" >"$b/Contents/Resources/source.sha256"
    if /usr/bin/xcrun --sdk macosx swiftc -O -module-cache-path "$tmp/mc" \
          -o "$b/Contents/MacOS/MeetingRecorder" "$src/main.swift" >"$tmp/build.log" 2>&1 \
       && /usr/bin/codesign -s - --force --identifier com.local.meetings.recorder "$b" >>"$tmp/build.log" 2>&1; then
      /bin/rm -rf "$MEETINGS_APP"
      /bin/mv "$b" "$MEETINGS_APP"
      /usr/sbin/chown -R root:wheel "$MEETINGS_APP"
      rebuilt=1
      ok "built $MEETINGS_APP"
      warn "MeetingRecorder.app was (re)built — macOS asks for microphone access again: click Allow on the Mac screen (VNC)"
    else
      warn "building MeetingRecorder.app failed: $(/usr/bin/tail -3 "$tmp/build.log")"
      /bin/rm -rf "$tmp"
      return 1
    fi
    /bin/rm -rf "$tmp"
  else
    ok "MeetingRecorder.app up to date (no rebuild = microphone permission kept)"
  fi

  local changed=0
  if render_template "$REPO_DIR/agents/$MEETINGS_AGENT_LABEL.plist" "$plist" 644 "$user:staff"; then
    changed=1; ok "agent plist updated: $plist"
  fi
  # bash reads the capture script once at start — a changed script needs a restart.
  local stamp=/var/macstudio/meetings-capture.sha256 sh_now sh_old
  /bin/mkdir -p /var/macstudio
  sh_now=$(hash_file "$LIBEXEC_DIR/start-meetings-capture.sh")
  sh_old=$(/bin/cat "$stamp" 2>/dev/null || true)
  echo "$sh_now" >"$stamp"

  if ! /bin/launchctl print "gui/$uid" >/dev/null 2>&1; then
    warn "no GUI session for '$user' (auto-login off, or nobody logged in since boot) — $MEETINGS_AGENT_LABEL starts at its next login"
    return 0
  fi
  if /bin/launchctl print "gui/$uid/$MEETINGS_AGENT_LABEL" >/dev/null 2>&1; then
    if [ "$changed" = 1 ]; then
      gui_agent_reload "$uid" "$MEETINGS_AGENT_LABEL" "$plist" \
        && ok "reloaded $MEETINGS_AGENT_LABEL" || warn "re-bootstrap of $MEETINGS_AGENT_LABEL into gui/$uid failed"
    elif [ "$rebuilt" = 1 ] || [ "$sh_now" != "$sh_old" ]; then
      /bin/launchctl kickstart -k "gui/$uid/$MEETINGS_AGENT_LABEL" >/dev/null 2>&1 \
        && ok "restarted $MEETINGS_AGENT_LABEL with updated code"
    fi
  else
    /bin/launchctl bootstrap "gui/$uid" "$plist" 2>/dev/null \
      && ok "bootstrapped $MEETINGS_AGENT_LABEL (gui/$uid)" \
      || warn "bootstrap of $MEETINGS_AGENT_LABEL into gui/$uid failed"
  fi
}

# Echo canceller for calls on loudspeakers (services/meetings-aec/aec.cc): WebRTC's AEC3 from
# freedesktop's webrtc-audio-processing at a pinned commit. Everything is linked statically —
# including abseil, from the source archive the project pins by hash — because the weekly
# `brew upgrade` renames Homebrew's abseil libraries and would break the program. Without it
# the server falls back to its echo gate. Rebuilt only when aec.cc or the pin changes.
MEETINGS_AEC_REPO="https://gitlab.freedesktop.org/pulseaudio/webrtc-audio-processing.git"
MEETINGS_AEC_REF="d0569cfa50c1858ee279d77b3fc8870be6902441"   # 2.1 + examples fix
meetings_aec_dir() { echo "${TARGET_HOME:-/Users/mac}/projects/meetings-aec"; }

ensure_meetings_aec() {
  [ "${INSTALL_MEETINGS:-0}" = 1 ] || return 0
  local src="$REPO_DIR/services/meetings-aec/aec.cc" dir u="${TARGET_USER:-mac}" want
  dir=$(meetings_aec_dir)
  want="$MEETINGS_AEC_REF $(hash_file "$src")"
  if [ -x "$dir/meetings-aec" ] && [ "$(/bin/cat "$dir/.stamp" 2>/dev/null)" = "$want" ]; then
    ok "echo canceller up to date (webrtc-audio-processing ${MEETINGS_AEC_REF:0:8})"
    return 0
  fi
  ensure_formula meson
  ensure_formula ninja
  log "building the echo canceller for calls on loudspeakers (about a minute; log: $LOG_DIR/meetings-aec-build.log)…"
  /usr/bin/sudo -u "$u" -H /bin/mkdir -p "$dir"
  /usr/bin/sudo -u "$u" -H /usr/bin/tee "$dir/aec.cc" <"$src" >/dev/null
  if /usr/bin/sudo -u "$u" -H /usr/bin/env PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
       /bin/bash -s -- "$dir" "$MEETINGS_AEC_REPO" "$MEETINGS_AEC_REF" >"$LOG_DIR/meetings-aec-build.log" 2>&1 <<'BUILD'
set -e
cd "$1"
[ -d src/.git ] || git clone -q "$2" src
git -C src cat-file -e "$3^{commit}" 2>/dev/null || git -C src fetch -q origin
git -C src checkout -q --force "$3"
cd src
rm -rf build
meson setup build --buildtype=release --default-library=static --force-fallback-for=abseil-cpp
# only the libraries: the project's own examples do not link on macOS (CoreFoundation missing)
libs=$(ninja -C build -t targets all | sed -n 's/^\([^ :]*\.a\): .*/\1/p')
ninja -C build $libs
absl=$(ls -d subprojects/abseil-cpp-*/ | head -1)
clang++ -std=c++17 -O2 -DNDEBUG -DWEBRTC_POSIX -DWEBRTC_MAC -DWEBRTC_LIBRARY_IMPL \
  -DWEBRTC_ARCH_ARM64 -DWEBRTC_APM_DEBUG_DUMP=0 \
  -D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_FAST -Iwebrtc -I"$absl" ../aec.cc \
  $(for l in $libs; do echo "build/$l"; done) -framework CoreFoundation -framework Foundation \
  -o ../meetings-aec.new
# 1 s of silence in → exactly 1 s out, or the program is not used
[ "$(head -c 64000 /dev/zero | ../meetings-aec.new 60 | wc -c | tr -d ' ')" = 32000 ]
mv -f ../meetings-aec.new ../meetings-aec
BUILD
  then
    echo "$want" | /usr/bin/sudo -u "$u" -H /usr/bin/tee "$dir/.stamp" >/dev/null
    ok "built $dir/meetings-aec"
    # the wrapper only passes the path on when the program exists — pick it up now
    daemon_loaded com.local.meetings && /bin/launchctl kickstart -k system/com.local.meetings >/dev/null 2>&1 || true
  else
    warn "building the echo canceller failed — see $LOG_DIR/meetings-aec-build.log; calls on loudspeakers use the echo gate"
    return 1
  fi
}

# Speaker labels (MEETINGS_SPEAKERS): FluidAudio's own CLI (`fluidaudiocli process
# --mode offline`, VBx diarization on the Neural Engine — no GPU, so no main-model
# slowdown, same reasoning as the stt choice). Built from the SAME FluidAudio commit
# the stt server resolved in its SwiftPM checkout, so a VOICE_REPO_REF bump carries
# it along and there is no second pin to maintain. Rebuilt only when that commit moves.
meetings_diarizer_dir() { echo "${TARGET_HOME:-/Users/mac}/projects/fluidaudio-cli"; }

ensure_meetings_diarizer() {
  { [ "${INSTALL_MEETINGS:-0}" = 1 ] && [ "${MEETINGS_SPEAKERS:-1}" = 1 ]; } || return 0
  local src="${VOICE_PROJECT_DIR:-${TARGET_HOME:-/Users/mac}/projects/macos-speech-server}/.build/checkouts/FluidAudio"
  local dir; dir=$(meetings_diarizer_dir)
  local bin="$dir/.build/release/fluidaudiocli" stamp="$dir/.fluidaudiocli.ref" ref u="${TARGET_USER:-mac}"
  if ! ref=$(/usr/bin/git -C "$src" rev-parse HEAD 2>/dev/null); then
    warn "FluidAudio checkout missing ($src) — the stt server (INSTALL_VOICE=1) must be built first; no speaker labels until then"
    return 1
  fi
  if [ -x "$bin" ] && [ "$(/bin/cat "$stamp" 2>/dev/null)" = "$ref" ]; then
    ok "fluidaudiocli up to date (FluidAudio ${ref:0:8})"
    return 0
  fi
  if [ ! -d "$dir/.git" ]; then
    /usr/bin/sudo -u "$u" -H /usr/bin/git clone -q "$src" "$dir" || { warn "git clone of FluidAudio into $dir failed"; return 1; }
  fi
  /usr/bin/sudo -u "$u" -H /usr/bin/git -C "$dir" fetch -q origin 2>/dev/null || true
  /usr/bin/sudo -u "$u" -H /usr/bin/git -C "$dir" checkout -q "$ref" || { warn "FluidAudio checkout of ${ref:0:8} failed"; return 1; }
  log "building fluidaudiocli @ ${ref:0:8} for speaker labels (one-time, a few minutes; log: $LOG_DIR/fluidaudiocli-build.log)…"
  if /usr/bin/sudo -u "$u" -H /bin/bash -c "cd '$dir' && /usr/bin/xcrun swift build -c release --product fluidaudiocli" \
       >"$LOG_DIR/fluidaudiocli-build.log" 2>&1 && [ -x "$bin" ]; then
    echo "$ref" | /usr/bin/sudo -u "$u" -H /usr/bin/tee "$stamp" >/dev/null
    ok "built $bin"
    # meetings-server checks for the binary at start — pick it up now.
    daemon_loaded com.local.meetings && /bin/launchctl kickstart -k system/com.local.meetings >/dev/null 2>&1 || true
  else
    warn "fluidaudiocli build failed — see $LOG_DIR/fluidaudiocli-build.log; meetings run without speaker labels"
    return 1
  fi
}

meetings_apply_warnings() {
  [ "${INSTALL_MEETINGS:-0}" = 1 ] || return 0
  if [ "${INSTALL_VOICE:-0}" != 1 ]; then
    warn "INSTALL_MEETINGS=1 but INSTALL_VOICE=0 — the meeting recorder transcribes through the stt backend; set INSTALL_VOICE=1"
  fi
  [ "${MEETINGS_ROOM_CAPTURE:-1}" = 1 ] || return 0   # no room microphone → no permission needed
  local acc; acc=$(/bin/cat "${MEETINGS_DATA_DIR:-/Users/Shared/meetings}/run/mic_access" 2>/dev/null || echo unknown)
  if [ "$acc" != granted ]; then
    warn "meeting recorder: microphone permission is '$acc' — click Allow on the Mac screen (VNC),"
    warn "  or System Settings → Privacy & Security → Microphone → MeetingRecorder"
  fi
}

# --- Voice to-do (INSTALL_VOICETODO) -------------------------------------------
# Two halves, for the same TCC reason as the meeting recorder:
#   - com.local.voicetodo.bridge: LaunchAgent in VOICETODO_SESSION_USER's auto-login
#     session running VoiceTodo.app (services/voicetodo-app, ad-hoc signed). It holds
#     "full access to reminders" — macOS grants that only to an app in a GUI session
#     of the account signed in to iCloud — and serves EventKit as JSON on
#     127.0.0.1:VOICETODO_BRIDGE_PORT. No logic, so it rarely needs a rebuild
#     (a rebuild = a new Allow click via VNC).
#   - com.local.voicetodo: normal LaunchDaemon (TARGET_USER, stdlib python) — LLM
#     assessment, ranking, spoken answers, LAN API :VOICETODO_PORT. In ALL_LABELS.
# Both share VOICETODO_DATA_DIR (run/reminders_access, state.json) through group staff.
# Living-room listener venv (VOICETODO_LISTEN=1): microWakeWord + microVAD (tflite on the
# CPU — no GPU, so no main-model slowdown) + pyusb for the array's direction/LED ring.
# Root-owned under LIBEXEC_DIR and world-readable: the listener runs as
# VOICETODO_SESSION_USER, which must not depend on TARGET_USER's home permissions.
VOICETODO_VENV="$LIBEXEC_DIR/voicetodo-venv"
# sherpa-onnx = speaker embeddings for the voice check (a command is cut only where the
# direction AND the voice say "someone else" — the direction alone cut a user walking around).
VOICETODO_PIP_PINS="pymicro-wakeword==2.5.0 pymicro-vad==2.1.0 pymicro-features==2.0.2 numpy==2.5.5 pyusb==1.3.1 sherpa-onnx==2.0.4 sherpa-onnx-core==2.0.4"
# 3D-Speaker CAM++ (VoxCeleb, 512-dim, ~20 ms per check on the M1 Max CPU), from the sherpa-onnx
# release assets (the tag's spelling is theirs). Pinned by sha256.
VOICETODO_SPEAKER_MODEL="$VOICETODO_VENV/share/voicetodo/speaker-campplus.onnx"
VOICETODO_SPEAKER_URL="https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/3dspeaker_speech_campplus_sv_en_voxceleb_16k.onnx"
VOICETODO_SPEAKER_SHA256="98daf9bcf1c8abf3db374fec4c27a5eda7c58705bb3f180d057b085a72a88bb5"
ensure_voicetodo_speaker_model() {
  local dst="$VOICETODO_SPEAKER_MODEL" tmp="$VOICETODO_SPEAKER_MODEL.part"
  if [ -s "$dst" ] && [ "$(/usr/bin/shasum -a 256 "$dst" | awk '{print $1}')" = "$VOICETODO_SPEAKER_SHA256" ]; then
    ok "voice to-do voice-check model present"
    return 0
  fi
  /bin/mkdir -p "${dst%/*}"
  if /usr/bin/curl -sSfL --retry 2 -o "$tmp" "$VOICETODO_SPEAKER_URL"      && [ "$(/usr/bin/shasum -a 256 "$tmp" | awk '{print $1}')" = "$VOICETODO_SPEAKER_SHA256" ]; then
    /bin/mv -f "$tmp" "$dst"
    /bin/chmod -R a+rX "${dst%/*}"
    ok "voice to-do voice-check model downloaded"
  else
    /bin/rm -f "$tmp"
    warn "voice to-do: voice-check model download failed — the listener runs without it (only the learned TV direction ends a command early)"
    return 1
  fi
}
ensure_voicetodo_venv() {
  { [ "${INSTALL_VOICETODO:-0}" = 1 ] && [ "${VOICETODO_LISTEN:-0}" = 1 ]; } || return 0
  local py="$VOICETODO_VENV/bin/python" stamp="$VOICETODO_VENV/.pins"
  if [ -x "$py" ] && [ "$(/bin/cat "$stamp" 2>/dev/null)" = "$VOICETODO_PIP_PINS" ]      && "$py" -c 'import pymicro_wakeword, pymicro_vad, usb, sherpa_onnx' >/dev/null 2>&1; then
    ok "voice to-do listener venv up to date ($VOICETODO_VENV)"
    ensure_voicetodo_speaker_model || true
    return 0
  fi
  if [ ! -x /opt/homebrew/bin/python3.12 ]; then
    warn "the voice to-do listener needs python@3.12 (Homebrew) — re-run --apply once it is installed"
    return 1
  fi
  log "building the voice to-do listener venv at $VOICETODO_VENV"
  [ -x "$py" ] || /opt/homebrew/bin/python3.12 -m venv "$VOICETODO_VENV"
  # shellcheck disable=SC2086
  if "$VOICETODO_VENV/bin/pip" install -q --upgrade pip >/dev/null 2>&1      && "$VOICETODO_VENV/bin/pip" install -q $VOICETODO_PIP_PINS >"$LOG_DIR/voicetodo-venv-install.log" 2>&1      && "$py" -c 'import pymicro_wakeword, pymicro_vad, usb, sherpa_onnx' >/dev/null 2>&1; then
    echo "$VOICETODO_PIP_PINS" >"$stamp"
    /bin/chmod -R a+rX "$VOICETODO_VENV"
    ok "voice to-do listener venv built"
    ensure_voicetodo_speaker_model || true
  else
    warn "voice to-do listener venv install failed — see $LOG_DIR/voicetodo-venv-install.log"
    return 1
  fi
}

voicetodo_agent_plist() {
  echo "/Users/${VOICETODO_SESSION_USER:-colima-svc}/Library/LaunchAgents/$VOICETODO_AGENT_LABEL.plist"
}

ensure_voicetodo_dirs() {
  [ "${INSTALL_VOICETODO:-0}" = 1 ] || return 0
  local d="${VOICETODO_DATA_DIR:-/Users/Shared/voicetodo}"
  /bin/mkdir -p "$d/run"
  /usr/sbin/chown "${TARGET_USER:-mac}:staff" "$d" "$d/run"
  /bin/chmod 2775 "$d" "$d/run"
  # launchd opens the agent's log as the session user — it has to exist and be writable.
  [ -f "$LOG_DIR/voicetodo-bridge.log" ] || /usr/bin/install -m 660 -o "${VOICETODO_SESSION_USER:-colima-svc}" -g staff /dev/null "$LOG_DIR/voicetodo-bridge.log"
  # Which Home Assistant entities the assistant may read (home questions). Created once,
  # never overwritten: the list is yours to edit, it is read on every question.
  if [ ! -f "$d/ha-entities.txt" ]; then
    printf '%s\n' "# Home Assistant entity ids the voice assistant may READ, one per line (# = comment)." \
      "# Only state + unit go to the model (weather: temperature, humidity, wind, clouds) - never" \
      "# other attributes. Changes apply to the next question, no restart." >"$d/ha-entities.txt"
    /usr/sbin/chown "${TARGET_USER:-mac}:staff" "$d/ha-entities.txt"
    /bin/chmod 664 "$d/ha-entities.txt"
  fi
}

remove_voicetodo_bridge() {
  local uid plist; plist=$(voicetodo_agent_plist)
  if uid=$(/usr/bin/id -u "${VOICETODO_SESSION_USER:-colima-svc}" 2>/dev/null); then
    /bin/launchctl bootout "gui/$uid/$VOICETODO_AGENT_LABEL" 2>/dev/null || true
  fi
  if [ -f "$plist" ]; then /bin/rm -f "$plist"; ok "removed $plist (disabled by config)"; fi
  if [ -d "$VOICETODO_APP" ]; then /bin/rm -rf "$VOICETODO_APP"; ok "removed $VOICETODO_APP"; fi
  if [ -d "$VOICETODO_VENV" ]; then /bin/rm -rf "$VOICETODO_VENV"; ok "removed $VOICETODO_VENV"; fi
  /bin/rm -f /var/macstudio/voicetodo-listener.sha256
}

# Builds VoiceTodo.app ONLY when its source changed (sha stamp inside the bundle,
# written before codesign so the seal stays valid): every build gets a new ad-hoc
# signature, and macOS then asks for Reminders access again.
ensure_voicetodo_bridge() {
  if [ "${INSTALL_VOICETODO:-0}" != 1 ]; then remove_voicetodo_bridge; return 0; fi
  local user="${VOICETODO_SESSION_USER:-colima-svc}" uid plist
  plist=$(voicetodo_agent_plist)
  if ! uid=$(/usr/bin/id -u "$user" 2>/dev/null); then
    warn "VOICETODO_SESSION_USER '$user' does not exist — create the auto-login account first (see CLAUDE.md, Immich-ML), then re-run --apply"
    return 1
  fi

  local src="$REPO_DIR/services/voicetodo-app" want have rebuilt=0
  want=$(/bin/cat "$src/main.swift" "$src/Info.plist" | /usr/bin/shasum -a 256 | awk '{print $1}')
  have=$(/bin/cat "$VOICETODO_APP/Contents/Resources/source.sha256" 2>/dev/null || true)
  if [ "$want" != "$have" ] || [ ! -x "$VOICETODO_APP/Contents/MacOS/VoiceTodo" ]; then
    local tmp b; tmp=$(/usr/bin/mktemp -d -t voicetodo-app); b="$tmp/VoiceTodo.app"
    /bin/mkdir -p "$b/Contents/MacOS" "$b/Contents/Resources"
    /bin/cp "$src/Info.plist" "$b/Contents/Info.plist"
    echo "$want" >"$b/Contents/Resources/source.sha256"
    if /usr/bin/xcrun --sdk macosx swiftc -O -module-cache-path "$tmp/mc" \
          -o "$b/Contents/MacOS/VoiceTodo" "$src/main.swift" >"$tmp/build.log" 2>&1 \
       && /usr/bin/codesign -s - --force --identifier com.local.voicetodo.bridge "$b" >>"$tmp/build.log" 2>&1; then
      /bin/rm -rf "$VOICETODO_APP"
      /bin/mv "$b" "$VOICETODO_APP"
      /usr/sbin/chown -R root:wheel "$VOICETODO_APP"
      rebuilt=1
      ok "built $VOICETODO_APP"
      warn "VoiceTodo.app was (re)built — macOS asks for Reminders access again: click Allow on the Mac screen (VNC, session '$user')"
    else
      warn "building VoiceTodo.app failed: $(/usr/bin/tail -3 "$tmp/build.log")"
      /bin/rm -rf "$tmp"
      return 1
    fi
    /bin/rm -rf "$tmp"
  else
    ok "VoiceTodo.app up to date (no rebuild = Reminders permission kept)"
  fi

  local changed=0
  if render_template "$REPO_DIR/agents/$VOICETODO_AGENT_LABEL.plist" "$plist" 644 "$user:staff"; then
    changed=1; ok "agent plist updated: $plist"
  fi
  # The listener is a child of the app: new listener code needs an agent restart.
  local stamp=/var/macstudio/voicetodo-listener.sha256 sh_now sh_old
  /bin/mkdir -p /var/macstudio
  sh_now=$({ /bin/cat "$LIBEXEC_DIR/start-voicetodo-listener.sh" "$LIBEXEC_DIR/voicetodo-listener.py" 2>/dev/null
             [ -s "$VOICETODO_SPEAKER_MODEL" ] && echo "speaker model"; } | /usr/bin/shasum -a 256 | awk '{print $1}')
  sh_old=$(/bin/cat "$stamp" 2>/dev/null || true)
  echo "$sh_now" >"$stamp"
  if ! /bin/launchctl print "gui/$uid" >/dev/null 2>&1; then
    warn "no GUI session for '$user' (auto-login off, or nobody logged in since boot) — $VOICETODO_AGENT_LABEL starts at its next login"
    return 0
  fi
  if /bin/launchctl print "gui/$uid/$VOICETODO_AGENT_LABEL" >/dev/null 2>&1; then
    if [ "$changed" = 1 ]; then
      gui_agent_reload "$uid" "$VOICETODO_AGENT_LABEL" "$plist" \
        && ok "reloaded $VOICETODO_AGENT_LABEL" || warn "re-bootstrap of $VOICETODO_AGENT_LABEL into gui/$uid failed"
    elif [ "$rebuilt" = 1 ] || { [ "${VOICETODO_LISTEN:-0}" = 1 ] && [ "$sh_now" != "$sh_old" ]; }; then
      /bin/launchctl kickstart -k "gui/$uid/$VOICETODO_AGENT_LABEL" >/dev/null 2>&1 \
        && ok "restarted $VOICETODO_AGENT_LABEL with updated code"
    fi
  else
    /bin/launchctl bootstrap "gui/$uid" "$plist" 2>/dev/null \
      && ok "bootstrapped $VOICETODO_AGENT_LABEL (gui/$uid)" \
      || warn "bootstrap of $VOICETODO_AGENT_LABEL into gui/$uid failed"
  fi
}

voicetodo_apply_warnings() {
  [ "${INSTALL_VOICETODO:-0}" = 1 ] || return 0
  if [ "${INSTALL_MLX:-1}" != 1 ]; then
    warn "INSTALL_VOICETODO=1 but INSTALL_MLX=0 — the voice to-do service assesses tasks through the local gateway"
  fi
  local acc; acc=$(/bin/cat "${VOICETODO_DATA_DIR:-/Users/Shared/voicetodo}/run/reminders_access" 2>/dev/null || echo unknown)
  if [ "$acc" != granted ]; then
    warn "voice to-do: Reminders permission is '$acc' — click Allow on the Mac screen (VNC, session '${VOICETODO_SESSION_USER:-colima-svc}'),"
    warn "  or System Settings → Privacy & Security → Reminders → VoiceTodo (full access)"
  fi
  if [ "${VOICETODO_CALENDARS:-}" != "-" ]; then
    local cal; cal=$(/bin/cat "${VOICETODO_DATA_DIR:-/Users/Shared/voicetodo}/run/calendar_access" 2>/dev/null || echo unknown)
    if [ "$cal" != granted ]; then
      warn "voice to-do: calendar permission is '$cal' — click Allow on the Mac screen (VNC), or System Settings → Privacy & Security → Calendars → VoiceTodo (full access)"
    fi
  fi
  if [ "${VOICETODO_LISTEN:-0}" = 1 ]; then
    local mic; mic=$(/bin/cat "${VOICETODO_DATA_DIR:-/Users/Shared/voicetodo}/run/mic_access" 2>/dev/null || echo unknown)
    if [ "$mic" != granted ]; then
      warn "voice to-do: microphone permission is '$mic' — click Allow on the Mac screen (VNC, session '${VOICETODO_SESSION_USER:-colima-svc}'),"
      warn "  or System Settings → Privacy & Security → Microphone → VoiceTodo"
    fi
    if [ "${INSTALL_MEETINGS:-0}" = 1 ] && [ "${MEETINGS_ROOM_CAPTURE:-1}" = 1 ]; then
      warn "VOICETODO_LISTEN=1 and MEETINGS_ROOM_CAPTURE=1 — both would record from the USB microphone; set one of them to 0"
    fi
  fi
}

# --- Document search (INSTALL_DOCSEARCH) -------------------------------------
# com.local.docsearch: stdlib daemon (TARGET_USER) with its own SQLite index over the
# paperless-ngx documents in DOCSEARCH_DATA_DIR (700 - it holds every document's full
# text). One token guards the page, /api/* and /mcp alike.
ensure_docsearch_dirs() {
  [ "${INSTALL_DOCSEARCH:-0}" = 1 ] || return 0
  if [ -z "${DOCSEARCH_TOKEN:-}" ]; then
    local t; t=$(/usr/bin/openssl rand -hex 24 2>/dev/null)
    if [ -n "$t" ]; then
      DOCSEARCH_TOKEN=$t
      save_config_key DOCSEARCH_TOKEN "$DOCSEARCH_TOKEN"
      export DOCSEARCH_TOKEN
      ok "generated DOCSEARCH_TOKEN (in $CONF_FILE)"
    else
      warn "openssl rand failed - DOCSEARCH_TOKEN not generated (the search refuses every request)"
    fi
  fi
  local d="${DOCSEARCH_DATA_DIR:-/Users/Shared/docsearch}"
  /bin/mkdir -p "$d"
  /usr/sbin/chown "${TARGET_USER:-mac}:staff" "$d"
  /bin/chmod 700 "$d"
}

docsearch_apply_warnings() {
  [ "${INSTALL_DOCSEARCH:-0}" = 1 ] || return 0
  if [ "${INSTALL_MLX:-1}" != 1 ]; then
    warn "INSTALL_DOCSEARCH=1 but INSTALL_MLX=0 - the document search needs the gateway's embed/rerank/main-fast"
  fi
  if [ -z "${ALIAS_EMBED:-}" ] || [ -z "${ALIAS_RERANK:-}" ]; then
    warn "INSTALL_DOCSEARCH=1 but ALIAS_EMBED or ALIAS_RERANK is empty - pick both in llm-models"
  fi
  if [ -z "${PAPERLESS_OCR_URL:-}" ] || [ -z "${PAPERLESS_OCR_TOKEN:-}" ]; then
    warn "INSTALL_DOCSEARCH=1 but PAPERLESS_OCR_URL/PAPERLESS_OCR_TOKEN not set - the index stays empty"
  fi
}

beszel_apply_warnings() {
  [ "${INSTALL_BESZEL:-0}" = 1 ] || return 0
  if [ -z "${BESZEL_HUB_URL:-}" ] || [ -z "${BESZEL_KEY:-}" ] || [ -z "${BESZEL_TOKEN:-}" ]; then
    warn "INSTALL_BESZEL=1 but BESZEL_HUB_URL/BESZEL_KEY/BESZEL_TOKEN not all set — the agent won't start."
    warn "  set them: sudo bash setup.sh --set-config BESZEL_HUB_URL '…' (same for _KEY/_TOKEN), then --apply"
  fi
}

apply_everything() {
  need_root "$@"
  # Serialize apply runs: the weekly autoupdate daemon, the TUI, an MQTT-driven
  # model switch and a dashboard --apply job can otherwise collide over git
  # checkout / pip install / the conf read-modify-write / bootout+bootstrap.
  # mkdir is atomic; the trap frees the lock on normal return AND on signal.
  local _lock=/var/run/macstudio-apply.lock
  if ! /bin/mkdir "$_lock" 2>/dev/null; then
    err "another setup.sh --apply / model switch is already running (lock: $_lock)."
    err "  if you're certain none is, remove it: sudo rmdir $_lock"
    return 1
  fi
  trap '/bin/rmdir "'"$_lock"'" 2>/dev/null || true' EXIT INT TERM
  dbg "step: load_config";            load_config
  dbg "step: ensure_dirs";             ensure_dirs
  dbg "step: write_repo_pointer";      write_repo_pointer
  dbg "step: ensure_xcode_clt";        ensure_xcode_clt || true
  dbg "step: ensure_homebrew";         ensure_homebrew || true
  dbg "step: ensure_formulas";         ensure_formulas
  dbg "step: apply_tui_sudoers";       apply_tui_sudoers || true
  dbg "step: apply_ondemand_sudoers";  apply_ondemand_sudoers || true
  dbg "step: ensure_modern_python";    ensure_modern_python || true
  dbg "step: ensure_immich_ml_container"; ensure_immich_ml_container
  dbg "step: ensure_docling_venv";     ensure_docling_venv
  dbg "step: ensure_paperless_ocr_venv"; ensure_paperless_ocr_venv || true
  dbg "step: ensure_paperless_ocr_dirs"; ensure_paperless_ocr_dirs || true
  dbg "step: ensure_paperless_ocr_share"; ensure_paperless_ocr_share || true
  dbg "step: ensure_vnc_password";     ensure_vnc_password
  dbg "step: ensure_screensharing";    ensure_screensharing_enabled || true
  dbg "step: ensure_novnc_venv";       ensure_novnc_venv || true
  dbg "step: ensure_novnc_assets";     ensure_novnc_assets || true
  dbg "step: ensure_omlx_project";     ensure_omlx_project || true
  dbg "step: ensure_python_venvs";     ensure_python_venvs || true
  dbg "step: ensure_mflux_model";      ensure_mflux_model || true
  dbg "step: ensure_voice_project";    ensure_voice_project || true
  dbg "step: ensure_meetings_diarizer"; ensure_meetings_diarizer || true
  dbg "step: ensure_meetings_aec";     ensure_meetings_aec || true
  dbg "step: ensure_model_catalog";    ensure_model_catalog
  dbg "step: ensure_omlx_model_dir";   ensure_omlx_model_dir || true
  dbg "step: ensure_omlx_settings";    ensure_omlx_settings || true
  dbg "step: ensure_omlx_api_key";     ensure_omlx_api_key || true
  dbg "step: ensure_meetings_dirs";    ensure_meetings_dirs || true
  dbg "step: ensure_voicetodo_dirs";   ensure_voicetodo_dirs || true
  dbg "step: ensure_voicetodo_venv";   ensure_voicetodo_venv || true
  dbg "step: ensure_docsearch_dirs";   ensure_docsearch_dirs || true
  dbg "step: render_wrappers";        render_wrappers
  dbg "step: render_services";        render_services
  dbg "step: render_bin";             render_bin
  dbg "step: render_litellm_config";   render_litellm_config
  dbg "step: ensure_dashboard_token";  ensure_dashboard_token
  dbg "step: render_all_plists";      render_all_plists
  dbg "step: ensure_meetings_capture"; ensure_meetings_capture || true
  dbg "step: ensure_voicetodo_bridge"; ensure_voicetodo_bridge || true
  dbg "step: mqtt_apply_warnings";    mqtt_apply_warnings
  dbg "step: beszel_apply_warnings";  beszel_apply_warnings
  dbg "step: meetings_apply_warnings"; meetings_apply_warnings
  dbg "step: voicetodo_apply_warnings"; voicetodo_apply_warnings
  dbg "step: docsearch_apply_warnings"; docsearch_apply_warnings
  dbg "step: render_motd";            render_motd
  dbg "step: apply_iogpu_wired_limit"; apply_iogpu_wired_limit
  dbg "step: apply_pmset";            apply_pmset
  dbg "step: apply_os_trim";          apply_os_trim
  echo
  verify_and_summary
  /bin/rmdir "$_lock" 2>/dev/null || true   # release lock on the normal (TUI-continues) path
  trap - EXIT INT TERM
}

# ===========================================================================
# Status / verify
# ===========================================================================

verify_and_summary() {
  load_config
  printf "\n${C_BOLD}── Live state ────────────────────────────────────${C_RST}\n"

  # Memory
  local wired free_pages page_size free_mb pressure
  wired=$(/usr/sbin/sysctl -n iogpu.wired_limit_mb 2>/dev/null || echo ?)
  page_size=$(/usr/sbin/sysctl -n hw.pagesize 2>/dev/null || echo 16384)
  free_pages=$(/usr/bin/vm_stat 2>/dev/null | awk '/Pages free/{gsub(/\./,"",$3); print $3; exit}')
  free_mb=$(( (free_pages * page_size) / 1024 / 1024 ))
  pressure=$(/usr/bin/memory_pressure 2>/dev/null | awk -F': ' '/System memory pressure/{print $2; exit}')

  printf "Memory: %s MB free  |  wired limit %s MB  |  pressure %s  |  total %s GB\n" \
         "$free_mb" "$wired" "${pressure:-?}" "${TOTAL_RAM_GB:-?}"

  # pmset — match the key exactly: macOS 27 added `autorestartatconnect`, which a
  # /autorestart/ regex also hit (printed its 0 before the real autorestart=1).
  local ar sl
  ar=$(/usr/bin/pmset -g | awk '$1=="autorestart"{print $2; exit}')
  sl=$(/usr/bin/pmset -g | awk '$1=="sleep"{print $2; exit}')
  printf "pmset:  autorestart=%s  sleep=%s\n" "${ar:-?}" "${sl:-?}"

  echo
  printf "%-36s %-10s %-8s %s\n" LABEL STATE PID NOTES
  printf "%-36s %-10s %-8s %s\n" ------- ----- --- ----
  local active_list=" ${ACTIVE_LABELS[*]:-} "
  for label in "${ALL_LABELS[@]}"; do
    local state pid notes=""
    case "$active_list" in
      *" $label "*)
        if daemon_loaded "$label"; then
          state=$(/bin/launchctl print "system/$label" 2>/dev/null | awk '/^[[:space:]]*state[[:space:]]*=/{print $3; exit}')
          pid=$(daemon_pid "$label")
        else
          state="absent"; pid=""
        fi
        case "$label" in
          com.local.immich.ml|com.local.docling.serve)
            [ -z "$pid" ] || [ "$pid" = 0 ] && notes="on-demand (sleeping)"
            [ -n "$pid" ] && [ "$pid" != 0 ] && notes="on-demand (awake)"
            ;;
          com.local.iogpu.wiredlimit|com.local.weekly.autoupdate)
            notes="scheduled / one-shot"
            ;;
        esac
        ;;
      *)
        state="skipped"; pid=""; notes="disabled in config (menu 2)"
        ;;
    esac
    printf "%-36s %-10s %-8s %s\n" "$label" "${state:-?}" "${pid:-0}" "$notes"
  done

  echo
  # Scheduled
  # `launchctl print` has no "next run" line — it lists the calendar descriptor
  # under "event triggers". Loaded + has a calendar trigger = scheduled.
  if /bin/launchctl print system/com.local.weekly.autoupdate 2>/dev/null \
       | /usr/bin/grep -q 'com.apple.launchd.calendarinterval'; then
    printf "Scheduled autoupdate: weekly %s\n" "${AUTOUPDATE_HUMAN:-?}"
  else
    printf "Scheduled autoupdate: (not scheduled)\n"
  fi

  if [ "${INSTALL_DASHBOARD:-1}" = 1 ]; then
    printf "Web dashboard: http://%s:%s/  (token: DASHBOARD_TOKEN in %s)\n" \
      "$(/bin/hostname 2>/dev/null || echo localhost)" "${DASHBOARD_PORT:-8090}" "$CONF_FILE"
  fi

  if [ "${INSTALL_MEETINGS:-0}" = 1 ]; then
    local _muid _mstate
    _muid=$(/usr/bin/id -u "${MEETINGS_SESSION_USER:-colima-svc}" 2>/dev/null || echo 0)
    _mstate=$(/bin/launchctl print "gui/$_muid/$MEETINGS_AGENT_LABEL" 2>/dev/null \
      | awk '/^[[:space:]]*state[[:space:]]*=/{print $3; exit}')
    printf "Meeting recorder: http://%s:%s/  (capture agent gui/%s: %s, microphone: %s)\n" \
      "$(/bin/hostname 2>/dev/null || echo localhost)" "${MEETINGS_PORT:-8765}" "$_muid" "${_mstate:-not loaded}" \
      "$(/bin/cat "${MEETINGS_DATA_DIR:-/Users/Shared/meetings}/run/mic_access" 2>/dev/null || echo unknown)"
  fi

  if [ "${INSTALL_DOCSEARCH:-0}" = 1 ]; then
    # /health needs no token and returns counts only.
    local _dh
    _dh=$(/usr/bin/curl -s -m 3 "http://127.0.0.1:${DOCSEARCH_PORT:-8767}/health" 2>/dev/null \
      | /usr/bin/python3 -c 'import json, sys
d = json.load(sys.stdin)
print("%s documents, %s passages, cards %s, contexts %s%s" % (d.get("docs"), d.get("passages"),
      d.get("cards_done"), d.get("contexts_done"), "" if d.get("ok") else ", ERROR - llm-logs docsearch"))' 2>/dev/null)
    printf "Document search: http://%s:%s/  (%s; token: DOCSEARCH_TOKEN in %s; MCP: /mcp)\n" \
      "$(/bin/hostname 2>/dev/null || echo localhost)" "${DOCSEARCH_PORT:-8767}" "${_dh:-not answering}" "$CONF_FILE"
  fi

  if [ "${INSTALL_REMOTE:-1}" = 1 ]; then
    local _host; _host=$(/bin/hostname 2>/dev/null || echo localhost)
    printf "Remote desktop (VNC client): %s:%s  (password: VNC_PASSWORD in %s; NOT :5900 — that offers macOS account login first)\n" \
      "$_host" "${VNC_FILTER_PORT:-5901}" "$CONF_FILE"
    if [ "${INSTALL_NOVNC:-1}" = 1 ]; then
      printf "Remote desktop (browser): http://%s:%s/vnc.html\n" "$_host" "${NOVNC_PORT:-6080}"
    fi
  fi

  # Surface the run's warning count so a human — or the dashboard job log that
  # captures this output — can see that steps warned, even though --apply keeps
  # returning 0 (callers rely on that; benign warns like "colima not up before
  # first auto-login" are expected on a fresh box).
  if [ "${APPLY_WARN_COUNT:-0}" -gt 0 ]; then
    printf "\n${C_YEL}⚠ completed with %s warning(s) — review the [warn] lines above.${C_RST}\n" "$APPLY_WARN_COUNT"
  fi

  echo
}

# ===========================================================================
# Interactive service selection
# ===========================================================================

onoff_label() { [ "$1" = 1 ] && printf 'on ' || printf 'off'; }

toggle_install_flag() {
  local key=$1 cur
  eval "cur=\"\${$key:-1}\""
  if [ "$cur" = 1 ]; then
    save_config_key "$key" 0
    eval "$key=0"
    ok "$key → off"
  else
    save_config_key "$key" 1
    eval "$key=1"
    ok "$key → on"
  fi
}

menu_select_services() {
  load_config
  while true; do
    printf "\n${C_BOLD}── Select services to install ─────────────────${C_RST}\n"
    printf "%s\n" "The MLX stack (oMLX + LiteLLM gateway) is the primary backend."
    printf "%s\n" "The GPU-wired-limit helper, caffeinate and the weekly autoupdate are"
    printf "%s\n" "always installed. Re-running setup.sh never overwrites a healthy installed service."
    echo
    printf "  1) %-18s [%s]   MLX stack: oMLX :%s internal, LiteLLM :%s public\n" \
      INSTALL_MLX       "$(onoff_label "${INSTALL_MLX:-1}")" \
      "${MAIN_BACKEND_PORT:-18000}" "${LITELLM_PORT:-11434}"
    printf "  2) %-18s [%s]   immich-ml on-demand photo AI (:%s)\n" \
      INSTALL_IMMICH    "$(onoff_label "${INSTALL_IMMICH:-0}")"    "${ML_PUBLIC_PORT:-3003}"
    printf "  3) %-18s [%s]   docling-serve on-demand OCR/VLM (:%s)\n" \
      INSTALL_DOCLING   "$(onoff_label "${INSTALL_DOCLING:-1}")"   "${DOCLING_PUBLIC_PORT:-5001}"
    printf "  4) %-18s [%s]   Prometheus exporters (:%s :%s :%s)\n" \
      INSTALL_EXPORTERS "$(onoff_label "${INSTALL_EXPORTERS:-0}")" \
      "${NODE_EXPORTER_PORT:-9100}" "${SILICON_EXPORTER_PORT:-9101}" "${ONDEMAND_EXPORTER_PORT:-9103}"
    printf "  5) %-18s [%s]   Memory-pressure safety watchdog\n" \
      INSTALL_WATCHDOG  "$(onoff_label "${INSTALL_WATCHDOG:-1}")"
    printf "  6) %-18s [%s]   MQTT bridge -> Home Assistant (runtime data + model switch); host %s\n" \
      INSTALL_MQTT      "$(onoff_label "${INSTALL_MQTT:-0}")" "${MQTT_HOST:-<unset>}"
    printf "  7) %-18s [%s]   Web dashboard (browser control: models/services/settings/logs) :%s\n" \
      INSTALL_DASHBOARD "$(onoff_label "${INSTALL_DASHBOARD:-1}")" "${DASHBOARD_PORT:-8090}"
    printf "  8) %-18s [%s]   Remote desktop: macOS Screen Sharing / VNC, password-only via :%s (Windows client)\n" \
      INSTALL_REMOTE    "$(onoff_label "${INSTALL_REMOTE:-1}")" "${VNC_FILTER_PORT:-5901}"
    printf "  9) %-18s [%s]   Browser VNC bridge (noVNC) :%s/vnc.html — needs #8\n" \
      INSTALL_NOVNC     "$(onoff_label "${INSTALL_NOVNC:-1}")" "${NOVNC_PORT:-6080}"
    printf " 10) %-18s [%s]   Beszel monitoring agent -> hub %s\n" \
      INSTALL_BESZEL    "$(onoff_label "${INSTALL_BESZEL:-0}")" "${BESZEL_HUB_URL:-<unset>}"
    printf " 11) %-18s [%s]   Meeting recorder: USB mic -> live transcripts :%s (needs voice/stt)\n" \
      INSTALL_MEETINGS  "$(onoff_label "${INSTALL_MEETINGS:-0}")" "${MEETINGS_PORT:-8765}"
    printf " 12) %-18s [%s]   Document search over paperless-ngx: page, API, MCP :%s (needs #1)\n" \
      INSTALL_DOCSEARCH "$(onoff_label "${INSTALL_DOCSEARCH:-0}")" "${DOCSEARCH_PORT:-8767}"
    echo
    echo "   a) Apply these choices now     q) Back (don't apply)"
    read -r -p "Toggle which? [1-12 / a / q]: " c
    case "$c" in
      1) toggle_install_flag INSTALL_MLX       ;;
      2) toggle_install_flag INSTALL_IMMICH    ;;
      3) toggle_install_flag INSTALL_DOCLING   ;;
      4) toggle_install_flag INSTALL_EXPORTERS ;;
      5) toggle_install_flag INSTALL_WATCHDOG  ;;
      6) toggle_install_flag INSTALL_MQTT      ;;
      7) toggle_install_flag INSTALL_DASHBOARD ;;
      8) toggle_install_flag INSTALL_REMOTE    ;;
      9) toggle_install_flag INSTALL_NOVNC    ;;
      10) toggle_install_flag INSTALL_BESZEL  ;;
      11) toggle_install_flag INSTALL_MEETINGS ;;
      12) toggle_install_flag INSTALL_DOCSEARCH ;;
      a|A) apply_everything; pause_enter; return 0 ;;
      q|Q|"") return 0 ;;
      *) warn "unknown: $c"; sleep 1 ;;
    esac
  done
}

# ===========================================================================
# TUI menus
# ===========================================================================

pause_enter() { [ "${AUTO_ACCEPT:-0}" = 1 ] && return 0; read -r -p "Press Enter to continue…" _; }

menu_settings() {
  while true; do
    load_config
    printf "\n${C_BOLD}── Change settings ────────────────────────────${C_RST}\n"
    local i=1
    for k in "${CONFIG_KEYS[@]}"; do
      local hint; hint=$(config_hint "$k")
      printf "  %2d) %-28s = %-12s %s\n" "$i" "$k" "${!k:-}" "${hint:+($hint)}"
      i=$((i+1))
    done
    echo "   a) Apply changes now  |  r) Reset to defaults  |  q) Back"
    read -r -p "Edit which? [1-$((i-1)) / a / r / q]: " c
    case "$c" in
      q|Q|"") return 0 ;;
      a|A)
        log "applying settings…"
        apply_everything
        pause_enter
        return 0
        ;;
      r|R)
        if confirm "Reset all keys to defaults (file will be rewritten)?"; then
          write_default_config
          ok "config reset to defaults"
        fi
        ;;
      *[!0-9]*|"") continue ;;
      *)
        if [ "$c" -ge 1 ] && [ "$c" -lt "$i" ]; then
          local key="${CONFIG_KEYS[$((c-1))]}"
          local cur="${!key:-}"
          local hint; hint=$(config_hint "$key")
          printf "%s current value: %s\n" "$key" "$cur"
          [ -n "$hint" ] && printf "  hint: %s\n" "$hint"
          read -r -p "  new value (empty = keep): " newv
          if [ -n "$newv" ]; then
            save_config_key "$key" "$newv"
            ok "saved $key=$newv (not applied yet; choose 'a' to apply)"
          fi
        fi
        ;;
    esac
  done
}

# ===========================================================================
# Model & alias manager (TUI)  — `llm-models` / setup.sh --models
# ===========================================================================

# Path to the `hf` CLI inside one of the MLX venvs. (huggingface_hub >= 1.0
# renamed `huggingface-cli` -> `hf`; the old name is a deprecated no-op shim.)
hf_cli() {
  # Prefers the omlx venv's 'hf' (present if oMLX's own pyproject.toml pulls in
  # huggingface_hub[cli] — verify this once cloned; if not, this silently
  # falls through to litellm's, which already carries it as a dependency).
  local base="${VENV_DIR:-/Users/mac/.macstudio-venvs}"
  if [ -x "$base/omlx/bin/hf" ]; then echo "$base/omlx/bin/hf"
  else echo "$base/litellm/bin/hf"; fi
}

ram_guard_warn() {
  local mg; mg=$(catalog_gb "${ALIAS_MAIN:-}"); mg=${mg:-0}
  case "$mg" in *[!0-9]*) mg=0 ;; esac
  local total=$(( mg + 2 ))   # + ~2 GB for the on-demand embed/rerank pair when awake
  if [ "$total" -gt 26 ]; then
    warn "RAM budget: main ${mg} GB + on-demand extras ~2 GB ≈ ${total} GB on a 32 GB box."
    warn "docling/immich may get paused by the watchdog when they wake. A smaller main"
    warn "model leaves more headroom for parallel services."
  fi
}

download_model() {
  local id=$1 repo cli out rc
  [ -z "${id:-}" ] && { err "usage: d <id>"; return 1; }
  repo=$(catalog_repo "$id"); [ -z "$repo" ] && { err "unknown id: $id"; return 1; }
  cli=$(hf_cli)
  [ -x "$cli" ] || { err "hf CLI missing — run 'sudo bash setup.sh --apply' first"; return 1; }
  log "downloading '$id' ($repo) into ${HF_CACHE_DIR:-~/.cache/huggingface} — can be many GB…"
  # tee so the user sees live progress AND we can classify failures afterwards.
  local logf; logf=$(/usr/bin/mktemp -t macstudio-hf-download)
  /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/env HF_HOME="${HF_CACHE_DIR:-$TARGET_HOME/.cache/huggingface}" \
        "$cli" download "$repo" 2>&1 | /usr/bin/tee "$logf"
  rc=${PIPESTATUS[0]}
  out=$(/usr/bin/tail -40 "$logf" 2>/dev/null)
  /bin/rm -f "$logf"   # tempfile consumed — don't leak one per download
  if [ "$rc" -eq 0 ] && [ "$(model_status "$repo")" = ok ]; then
    ok "downloaded + verified '$id' — selectable now ('s'/'m'/'k' $id for main/embed/rerank)"
    if [ "$(catalog_engine "$id")" = omlx ]; then
      _omlx_symlink_one "$id" "$repo" "${OMLX_MODEL_DIR:-$TARGET_HOME/.cache/omlx-models}" "${HF_CACHE_DIR:-$TARGET_HOME/.cache/huggingface}" \
        && ok "omlx model-dir entry ready — no --apply needed before selecting it"
    fi
    return 0
  fi
  # Classify the failure so a dead list-item explains itself.
  if printf '%s' "$out" | /usr/bin/grep -qiE '401|403|gated|gating|awaiting|access to|authenticated|restricted'; then
    err "GATED: $repo needs a token + licence acceptance."
    warn "  1) press 't' to store your HF token"
    warn "  2) accept the licence at https://huggingface.co/$repo"
    warn "  3) retry 'd $id'"
  elif printf '%s' "$out" | /usr/bin/grep -qiE '404|repository not found|not found|does not exist'; then
    err "NOT FOUND: '$repo' — fix the repo id with 'e $id' (must be a ready MLX build)"
  elif printf '%s' "$out" | /usr/bin/grep -qiE 'could not resolve|connection|timed out|timeout|network|temporary failure|getaddrinfo'; then
    err "NETWORK: cannot reach HuggingFace — check connectivity, then retry 'd $id'"
  else
    err "download failed (rc=$rc). Last lines:"
    printf '%s\n' "$out" | /usr/bin/tail -6
  fi
  return 1
}

set_model_alias() {
  local slot=$1 id=$2 key repo st role want_role
  [ -z "${id:-}" ] && { err "usage: ${slot:0:1} <id>"; return 1; }
  repo=$(catalog_repo "$id"); [ -z "$repo" ] && { err "unknown id: $id"; return 1; }
  st=$(model_status "$repo")
  [ "$st" = ok ] || { err "'$id' is not fully downloaded (status=$st) — run 'd $id' first"; return 1; }
  case "$slot" in
    main)   key=ALIAS_MAIN;   want_role=text ;;
    embed)  key=ALIAS_EMBED;  want_role=embed ;;
    rerank) key=ALIAS_RERANK; want_role=rerank ;;
    *) err "bad slot: $slot"; return 1 ;;
  esac
  # Roles: text -> 'main' (oMLX, unified text+images), embed -> 'embed' +
  # rerank -> 'rerank' (all three served by the SAME oMLX process).
  role=$(catalog_role "$id"); role=${role:-text}
  if [ "$role" != "$want_role" ]; then
    err "'$id' has role '$role' but slot '$slot' needs role '$want_role' — wrong list"
    return 1
  fi
  # Refuse models the catalog flags BROKEN for the engine that will actually run
  # this slot — selecting one just breaks the server. A bare legacy BROKEN always
  # blocks; an engine-tagged BROKEN[<engine>] blocks ONLY for that engine. Every
  # slot (main/embed/rerank) now runs on the one omlx engine.
  local _notes _broken=0 _check_engine="omlx"
  _notes=$(catalog_field "$id" 13)
  if printf '%s' "$_notes" | /usr/bin/grep -qiE 'BROKEN([^[]|$)'; then
    _broken=1   # bare BROKEN — broken everywhere
  elif printf '%s' "$_notes" | /usr/bin/grep -qiF "BROKEN[$_check_engine]"; then
    _broken=1   # broken on the engine this slot uses
  fi
  if [ "$_broken" = 1 ]; then
    err "'$id' is flagged BROKEN — refusing (would break the server)."
    warn "  see 'i $id' for the reason. Override (not advised): FORCE_BROKEN=1 …"
    [ "${FORCE_BROKEN:-0}" = 1 ] || return 1
    warn "FORCE_BROKEN=1 set — proceeding anyway."
  fi
  save_config_key "$key" "$id"
  eval "$key=\$id"
  ok "$key = $id"
  render_litellm_config
  if [ "$slot" = main ]; then
    ram_guard_warn
    ensure_omlx_settings   # re-seed OMLX_MAX_CONTEXT_WINDOW under the NEW main's served-name first
    if daemon_loaded com.local.omlx.main; then
      /bin/launchctl kickstart -k system/com.local.omlx.main >/dev/null 2>&1 \
        && ok "restarting com.local.omlx.main with new main model (load ~30–60 s, no hot-swap — oMLX's multi-model hot-swap is a possible FUTURE follow-on, out of scope here)"
    fi
  elif [ "$slot" = embed ] || [ "$slot" = rerank ]; then
    # No restart needed in the common case: ensure_omlx_model_dir() (run during
    # --apply AND right after every successful download_model()) already made
    # every downloaded omlx-engine row discoverable, and render_litellm_config
    # above already repointed the alias at the new served-name on the SAME
    # running process. Defensive fallback (oMLX rescanning --model-dir for a
    # NEW entry without a restart is unverified): probe /v1/models and only
    # restart if the new served-name genuinely isn't listed yet. The probe
    # MUST send the API key — oMLX enforces OMLX_API_KEY on /v1/models too
    # (confirmed 401 without it, 2026-08-16; an unauthenticated probe would
    # silently force a restart on EVERY embed/rerank switch).
    local _served_repo; _served_repo=$(catalog_repo "$id")
    local _served="${_served_repo//\//--}"
    if daemon_running com.local.omlx.main \
       && ! /usr/bin/curl -fsS -H "Authorization: Bearer ${OMLX_API_KEY:-dummy}" \
            "http://127.0.0.1:${MAIN_BACKEND_PORT:-18000}/v1/models" 2>/dev/null \
            | /usr/bin/grep -qF "\"$_served\""; then
      warn "omlx.main doesn't list '$_served' yet — restarting to pick it up"
      /bin/launchctl kickstart -k system/com.local.omlx.main >/dev/null 2>&1 \
        && ok "restarted com.local.omlx.main"
    else
      ok "'$id' is already served by the running omlx.main — no restart needed"
    fi
  fi
}

cli_update_immich_ml() {
  # Weekly-autoupdate hook: re-pull the floating IMMICH_ML_IMAGE_TAG and recreate
  # the container only on a real image/env diff — ensure_immich_ml_container
  # alone, without a full --apply. A no-op when INSTALL_IMMICH=0.
  INTERACTIVE=0
  load_config
  ensure_immich_ml_container
}

cli_set_model() {
  # Non-interactive model switch — e.g. invoked by the MQTT bridge when Home
  # Assistant selects a model. Reuses set_model_alias and ALL its validation
  # (downloaded, role match, BROKEN refusal). Usage: --set-model <slot> <id>.
  INTERACTIVE=0
  load_config
  [ "$#" -eq 2 ] || { err "usage: --set-model <main|embed|rerank> <id>"; exit 2; }
  set_model_alias "$1" "$2" || exit 1
}

cli_set_config() {
  # --set-config KEY VALUE — save one config key non-interactively (same
  # semantics as the TUI settings menu: save-only, --apply activates). The
  # key must be a known CONFIG_KEYS entry; quoting stays in bash
  # (save_config_key/conf_quote). Used by the web dashboard.
  INTERACTIVE=0
  load_config
  [ "$#" -eq 2 ] || { err "usage: --set-config KEY VALUE"; exit 2; }
  local key=$1 value=$2 k found=0
  for k in "${CONFIG_KEYS[@]}"; do
    [ "$k" = "$key" ] && { found=1; break; }
  done
  [ "$found" = 1 ] || { err "unknown config key: $key"; exit 2; }
  save_config_key "$key" "$value"
  ok "saved $key=$value (not applied yet — run 'sudo bash setup.sh --apply' to activate)"
}

cli_set_service_power() {
  # --set-service-power <label> <on|off> — persistently stop a KeepAlive
  # daemon to free memory (off), or restore normal autorestart + reboot
  # survival (on). Used by the web dashboard's "Stoppen & Freigeben" /
  # "Einschalten" buttons; whitelisted to POWER_LABELS.
  INTERACTIVE=0
  load_config
  [ "$#" -eq 2 ] || { err "usage: --set-service-power <label> <on|off>"; exit 2; }
  local label=$1 want=$2 l found=0
  for l in "${POWER_LABELS[@]}"; do
    [ "$l" = "$label" ] && { found=1; break; }
  done
  [ "$found" = 1 ] || { err "unsupported label for power control: $label"; exit 2; }
  case "$want" in
    off)
      disable_plist "$label"
      bootout_plist "$label"
      ok "powered off $label (disabled — survives --apply and reboot)"
      ;;
    on)
      enable_plist "$label"
      bootstrap_plist "$label"
      ok "powered on $label (autorestart + reboot survival restored)"
      ;;
    *)
      err "usage: --set-service-power <label> <on|off>"; exit 2 ;;
  esac
}

cli_config_schema() {
  # --config-schema — dump KEY<TAB>current<TAB>default<TAB>hint, one line per
  # key. TAB-delimited on purpose: hints contain '|' (e.g. TEXT_ENGINE).
  # Consumed by the web dashboard's settings view.
  INTERACTIVE=0
  load_config
  local k
  for k in "${CONFIG_KEYS[@]}"; do
    printf '%s\t%s\t%s\t%s\n' "$k" "${!k:-}" "$(config_default "$k")" "$(config_hint "$k")"
  done
}

cli_download_model() {
  # --download-model <id> — non-interactive download (same classification of
  # gated/404/network failures as the TUI 'd' action). The web dashboard runs
  # this as a detached job and streams the log.
  INTERACTIVE=0
  load_config
  [ "$#" -eq 1 ] || { err "usage: --download-model <id>"; exit 2; }
  download_model "$1" || exit 1
}

cli_delete_model() {
  # --delete-model <id> — delete the local HF files for a catalog id
  # (confirm() auto-accepts because INTERACTIVE=0). Catalog row is kept.
  INTERACTIVE=0
  load_config
  [ "$#" -eq 1 ] || { err "usage: --delete-model <id>"; exit 2; }
  delete_local_model "$1" || exit 1
}

cli_remove_model() {
  # --remove-model <id> — drop a catalog row (local HF files are kept, like the
  # TUI's 'x'). confirm() auto-accepts because INTERACTIVE=0. The dashboard's
  # "Aus Katalog entfernen".
  INTERACTIVE=0
  load_config
  [ "$#" -eq 1 ] || { err "usage: --remove-model <id>"; exit 2; }
  catalog_remove_entry "$1" || exit 1
}

cli_edit_model() {
  # --edit-model id=<slug> [repo=] [role=] [engine=] [quant=] [gb=] [gated=]
  #   [reasoning=] [tool=] [max_kv=] [max_seqs=] [rating=] [notes=]
  #   [temp=] [top_p=] [freq=] [pres=]
  # In-place edit of ONE catalog row (the dashboard's "Bearbeiten"). Only the
  # keys you pass change; the rest keep their current values (pass key= to
  # clear a field). Values may not contain '|' (the TSV delimiter). Mirrors the
  # TUI's catalog_edit_entry + 644 chmod.
  INTERACTIVE=0
  load_config
  local id="" arg k v
  local s_repo=0 s_role=0 s_engine=0 s_quant=0 s_gb=0 s_gated=0 s_rp=0 s_tp=0
  local s_kv=0 s_seqs=0 s_rating=0 s_notes=0 s_temp=0 s_topp=0 s_freq=0 s_pres=0
  local n_repo n_role n_engine n_quant n_gb n_gated n_rp n_tp
  local n_kv n_seqs n_rating n_notes n_temp n_topp n_freq n_pres
  for arg in "$@"; do
    case "$arg" in *=*) : ;; *) err "bad arg '$arg' (expected key=value)"; exit 2 ;; esac
    k=${arg%%=*}; v=${arg#*=}
    case "$v" in *"|"*) err "value for '$k' must not contain '|'"; exit 2 ;; esac
    case "$k" in
      id)        id=$v ;;
      repo)      n_repo=$v;   s_repo=1 ;;
      role)      n_role=$v;   s_role=1 ;;
      engine)    n_engine=$v; s_engine=1 ;;
      quant)     n_quant=$v;  s_quant=1 ;;
      gb)        n_gb=$v;     s_gb=1 ;;
      gated)     n_gated=$v;  s_gated=1 ;;
      reasoning) n_rp=$v;     s_rp=1 ;;
      tool)      n_tp=$v;     s_tp=1 ;;
      max_kv)    n_kv=$v;     s_kv=1 ;;
      max_seqs)  n_seqs=$v;   s_seqs=1 ;;
      rating)    n_rating=$v; s_rating=1 ;;
      notes)     n_notes=$v;  s_notes=1 ;;
      temp)      n_temp=$v;   s_temp=1 ;;
      top_p)     n_topp=$v;   s_topp=1 ;;
      freq)      n_freq=$v;   s_freq=1 ;;
      pres)      n_pres=$v;   s_pres=1 ;;
      *) err "unknown key '$k'"; exit 2 ;;
    esac
  done
  [ -n "$id" ] || { err "usage: --edit-model id=<slug> [repo=] [gb=] [max_kv=] [notes=] …"; exit 2; }
  valid_catalog_id "$id" || { err "invalid id '$id' — use only letters, digits, . _ -"; exit 2; }
  ensure_model_catalog
  # Literal field match, not a regex (id charset is validated above but a '.'
  # would still make grep -E match a different row).
  local line; line=$(/usr/bin/awk -F'|' -v id="$id" '$1==id{print; exit}' "$CATALOG_FILE")
  [ -n "$line" ] || { err "unknown id: $id"; exit 2; }
  local c1 c2 c3 c4 c5 c6 c7 c8 c9 c10 c11 c12 c13 c14 c15 c16 c17
  IFS='|' read -r c1 c2 c3 c4 c5 c6 c7 c8 c9 c10 c11 c12 c13 c14 c15 c16 c17 <<EOF
$line
EOF
  [ "$s_repo" = 1 ]   && c2=$n_repo
  [ "$s_role" = 1 ]   && c3=$n_role
  [ "$s_engine" = 1 ] && c4=$n_engine
  [ "$s_quant" = 1 ]  && c5=$n_quant
  [ "$s_gb" = 1 ]     && c6=$n_gb
  [ "$s_gated" = 1 ]  && c7=$n_gated
  [ "$s_rp" = 1 ]     && c8=$n_rp
  [ "$s_tp" = 1 ]     && c9=$n_tp
  [ "$s_kv" = 1 ]     && c10=$n_kv
  [ "$s_seqs" = 1 ]   && c11=$n_seqs
  [ "$s_rating" = 1 ] && c12=$n_rating
  [ "$s_notes" = 1 ]  && c13=$n_notes
  [ "$s_temp" = 1 ]   && c14=$n_temp
  [ "$s_topp" = 1 ]   && c15=$n_topp
  [ "$s_freq" = 1 ]   && c16=$n_freq
  [ "$s_pres" = 1 ]   && c17=$n_pres
  case "$c3" in text|embed|rerank) : ;; *) err "invalid role '$c3'"; exit 2 ;; esac
  local newline; newline="$c1|$c2|$c3|$c4|$c5|$c6|$c7|$c8|$c9|$c10|$c11|$c12|$c13|$c14|$c15|$c16|$c17"
  local tmp l; tmp=$(/usr/bin/mktemp)
  while IFS= read -r l || [ -n "$l" ]; do
    case "$l" in
      "$id|"*) printf '%s\n' "$newline" ;;
      *)       printf '%s\n' "$l" ;;
    esac
  done <"$CATALOG_FILE" >"$tmp"
  /bin/mv -f "$tmp" "$CATALOG_FILE"
  /bin/chmod 644 "$CATALOG_FILE"
  ok "updated catalog entry '$id'"
  if [ "$id" = "${ALIAS_MAIN:-}" ] \
     || [ "$id" = "${ALIAS_EMBED:-}" ] || [ "$id" = "${ALIAS_RERANK:-}" ]; then
    render_litellm_config
    warn "'$id' is an active alias — re-select it to apply engine-level changes"
  fi
}

cli_add_model() {
  # --add-model key=value … — append a catalog row non-interactively (the web
  # dashboard's "Modell hinzufügen"). Same 17-col schema and 644 chmod as the
  # TUI's catalog_add_entry; editing/removing rows stays TUI-only. Keys:
  #   id=      short slug (required, [A-Za-z0-9._-])
  #   repo=    HF org/name — a ready MLX build (required)
  #   role=    text|embed|rerank            (default text)
  #   engine=  omlx                          (default: omlx — the only engine)
  #   quant=   e.g. 4bit                     (default ?)
  #   gb=      approx footprint              (default ?)
  #   gated=   yes|no                        (default no)
  INTERACTIVE=0
  load_config
  local id="" repo="" role="text" engine="" quant="?" gb="?" gated="no" arg
  for arg in "$@"; do
    case "$arg" in
      id=*)     id=${arg#id=} ;;
      repo=*)   repo=${arg#repo=} ;;
      role=*)   role=${arg#role=} ;;
      engine=*) engine=${arg#engine=} ;;
      quant=*)  quant=${arg#quant=} ;;
      gb=*)     gb=${arg#gb=} ;;
      gated=*)  gated=${arg#gated=} ;;
      *) err "bad arg '$arg' (expected key=value)"; exit 2 ;;
    esac
  done
  [ -n "$id" ] && [ -n "$repo" ] || { err "usage: --add-model id=<slug> repo=<org/name> [role=] [engine=] [gb=] [gated=]"; exit 2; }
  case "$id" in
    *[!A-Za-z0-9._-]*) err "invalid id '$id' — use only letters, digits, . _ -"; exit 2 ;;
  esac
  case "$repo" in
    */*) : ;;
    *) err "invalid repo '$repo' — expected 'org/name'"; exit 2 ;;
  esac
  case "$repo" in
    *[\|]*|*" "*) err "invalid repo '$repo' — no spaces or '|'"; exit 2 ;;
  esac
  case "$role" in
    text|embed|rerank) : ;;
    *) err "invalid role '$role' (text|embed|rerank)"; exit 2 ;;
  esac
  [ -z "$engine" ] && engine=omlx
  # engine/quant/gb/gated go straight into the pipe-delimited row — reject any
  # '|'/newline so they can't inject extra columns or rows.
  local _f
  for _f in "$engine" "$quant" "$gb" "$gated"; do
    if ! valid_catalog_field "$_f"; then err "field '$_f' must not contain '|' or a newline"; exit 2; fi
  done
  ensure_model_catalog
  if [ -n "$(catalog_repo "$id")" ]; then
    err "id '$id' already exists in the catalog — use the TUI ('e $id') to edit"
    exit 2
  fi
  # 17 cols: id|repo|role|engine|quant|gb|gated|rp|tp|kv|seqs|rating|notes|temp|topp|freq|pres
  printf '%s|%s|%s|%s|%s|%s|%s|||||3|added via dashboard||||\n' \
    "$id" "$repo" "$role" "$engine" "$quant" "$gb" "$gated" >> "$CATALOG_FILE"
  /bin/chmod 644 "$CATALOG_FILE"
  ok "added '$id' (role=$role, engine=$engine) → $repo  (download it next)"
}

cli_set_hf_token() {
  # --set-hf-token — token on STDIN (never argv: visible in `ps`), e.g.
  #   printf '%s' "$TOKEN" | sudo bash setup.sh --set-hf-token
  # Empty stdin = logout. Used by the web dashboard's HF-token dialog.
  INTERACTIVE=0
  load_config
  set_hf_token
}

set_hf_token() {
  # Interactive: prompt. Non-interactive (INTERACTIVE=0, --set-hf-token):
  # read the token from stdin — never from argv (visible in `ps`).
  local t cli
  cli=$(hf_cli)
  [ -x "$cli" ] || { err "hf CLI missing — run 'sudo bash setup.sh --apply' first"; return 1; }
  if [ "$INTERACTIVE" = 0 ]; then
    IFS= read -r t || t=""
  else
    read -r -p "Paste HF token (input visible; blank = logout): " t
  fi
  local hf_home="${HF_CACHE_DIR:-$TARGET_HOME/.cache/huggingface}"
  if [ -z "$t" ]; then
    /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/env HF_HOME="$hf_home" \
      "$cli" auth logout >/dev/null 2>&1 || true
    ok "HF token cleared (logged out)"
  # Validate via env (HF_TOKEN), NEVER via argv `--token` — argv is visible in
  # `ps` to any local user; the env of a sudo'd process is not. On success,
  # persist it by writing the token file directly (mode 600), still not via argv.
  elif /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/env HF_HOME="$hf_home" HF_TOKEN="$t" \
      "$cli" auth whoami >/dev/null 2>&1; then
    /usr/bin/sudo -u "$TARGET_USER" -H /bin/mkdir -p "$hf_home" 2>/dev/null || true
    printf '%s' "$t" | /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/tee "$hf_home/token" >/dev/null
    /usr/bin/sudo -u "$TARGET_USER" -H /bin/chmod 600 "$hf_home/token" 2>/dev/null || true
    ok "HF token stored in the user's HF cache (mode 600, not in macstudio.conf)"
  else
    err "hf auth whoami failed (check the token value)"
  fi
}

delete_local_model() {
  local id=$1 repo d
  [ -z "${id:-}" ] && { err "usage: r <id>"; return 1; }
  repo=$(catalog_repo "$id"); [ -z "$repo" ] && { err "unknown id: $id"; return 1; }
  d=$(model_local_dir "$repo")
  [ -d "$d" ] || { warn "'$id' is not downloaded"; return 0; }
  confirm "delete local files for '$id' ($repo)?" || return 0
  /bin/rm -rf "$d" && ok "deleted $d"
}

catalog_add_entry() {
  # Columns (schema v7): id|hf_repo|role|engine|quant|gb|gated|reasoning|tool|
  #   max_kv|max_seqs|rating|notes|temperature|top_p|frequency_penalty|presence_penalty
  local id repo role engine quant gb gated rp tp
  read -r -p "new id (short slug): " id;       [ -z "$id" ] && return 0
  if ! valid_catalog_id "$id"; then err "invalid id '$id' — use only letters, digits, . _ -"; return 0; fi
  if catalog_repo "$id" >/dev/null && [ -n "$(catalog_repo "$id")" ]; then
    err "id '$id' already exists — use 'e $id' to edit"; return 0
  fi
  read -r -p "HF repo-id (org/name, MUST be a ready MLX build): " repo; [ -z "$repo" ] && return 0
  read -r -p "role [text] (default text): " role; role=${role:-text}
  # Only engine is omlx — main/embed/rerank all served by the same process.
  engine=omlx
  read -r -p "quant (e.g. 4bit): " quant;       quant=${quant:-?}
  read -r -p "approx GB: " gb;                  gb=${gb:-?}
  read -r -p "gated? [yes/no] (default no): " gated; gated=${gated:-no}
  rp=""; tp=""
  if [ "$role" = text ]; then
    read -r -p "reasoning_parser [qwen3/glm4/gemma4/gpt_oss/deepseek_r1/empty]: " rp
    read -r -p "tool_parser [hermes/qwen/qwen3_coder/glm47/gemma4/granite/gpt-oss/empty]: " tp
  fi
  # Validate before writing the pipe-delimited row: a '|' in any field would
  # shift every following column (incl. the BROKEN flag), a bad role/repo would
  # produce an unusable entry.
  case "$repo" in */*) : ;; *) err "invalid repo '$repo' — expected 'org/name'"; return 0 ;; esac
  case "$role" in text|embed|rerank) : ;; *) err "invalid role '$role' (text|embed|rerank)"; return 0 ;; esac
  local _f
  for _f in "$repo" "$quant" "$gb" "$gated" "$rp" "$tp"; do
    if ! valid_catalog_field "$_f"; then err "catalog field '$_f' must not contain '|' or a newline"; return 0; fi
  done
  # reasoning(8) tool(9) max_kv(10) max_seqs(11) left for per-model override later;
  # rating(12)=3; sampling cols temp(14) top_p(15) freq(16) pres(17) empty = global
  # defaults. Trailing '||||' keeps the row at the full schema-v7 width (17 cols).
  printf '%s|%s|%s|%s|%s|%s|%s|%s|%s|||3|added via TUI||||\n' \
    "$id" "$repo" "$role" "$engine" "$quant" "$gb" "$gated" "$rp" "$tp" >> "$CATALOG_FILE"
  /bin/chmod 644 "$CATALOG_FILE"   # keep readable by the daemon user (mac)
  ok "added '$id' (role=$role) → $repo  (download it with 'd $id')"
}

catalog_edit_entry() {
  local id=$1 line
  [ -z "${id:-}" ] && { err "usage: e <id>"; return 1; }
  valid_catalog_id "$id" || { err "invalid id '$id'"; return 1; }
  # Literal field match ($1==id), not a regex — so an id with a '.' can't match
  # a different row, and read/write agree on which row is touched.
  line=$(/usr/bin/awk -F'|' -v id="$id" '$1==id{print; exit}' "$CATALOG_FILE")
  [ -z "$line" ] && { err "unknown id: $id"; return 0; }
  local f_id f_repo f_role f_engine f_quant f_gb f_gated f_rp f_tp f_kv f_seqs f_rating f_notes f_temp f_topp f_freq f_pres
  IFS='|' read -r f_id f_repo f_role f_engine f_quant f_gb f_gated f_rp f_tp f_kv f_seqs f_rating f_notes f_temp f_topp f_freq f_pres <<EOF
$line
EOF
  local n_repo n_gb n_gated n_rp n_tp n_kv n_seqs n_temp n_topp n_freq n_pres
  read -r -p "HF repo [$f_repo]: " n_repo;     n_repo=${n_repo:-$f_repo}
  read -r -p "approx GB [$f_gb]: " n_gb;        n_gb=${n_gb:-$f_gb}
  read -r -p "gated [$f_gated]: " n_gated;      n_gated=${n_gated:-$f_gated}
  read -r -p "reasoning_parser [$f_rp]: " n_rp; n_rp=${n_rp:-$f_rp}
  read -r -p "tool_parser [$f_tp]: " n_tp;      n_tp=${n_tp:-$f_tp}
  read -r -p "max_kv_size (empty=global) [$f_kv]: " n_kv;     n_kv=${n_kv:-$f_kv}
  read -r -p "max_num_seqs (empty=global) [$f_seqs]: " n_seqs; n_seqs=${n_seqs:-$f_seqs}
  read -r -p "temperature (empty=model default) [$f_temp]: " n_temp;       n_temp=${n_temp:-$f_temp}
  read -r -p "top_p (empty=model default) [$f_topp]: " n_topp;             n_topp=${n_topp:-$f_topp}
  read -r -p "frequency_penalty (empty=off) [$f_freq]: " n_freq;           n_freq=${n_freq:-$f_freq}
  read -r -p "presence_penalty (empty=off) [$f_pres]: " n_pres;            n_pres=${n_pres:-$f_pres}
  local _f
  for _f in "$n_repo" "$n_gb" "$n_gated" "$n_rp" "$n_tp" "$n_kv" "$n_seqs" "$n_temp" "$n_topp" "$n_freq" "$n_pres"; do
    if ! valid_catalog_field "$_f"; then err "catalog field '$_f' must not contain '|' or a newline"; return 0; fi
  done
  # Rebuild the full 17-col row (unedited cols kept verbatim) and rewrite via a
  # plain bash read loop — no `awk -v`, which mangles backslashes / C-escapes in
  # free-form values (the exact trap save_config_key already documents).
  local newline; newline="$f_id|$n_repo|$f_role|$f_engine|$f_quant|$n_gb|$n_gated|$n_rp|$n_tp|$n_kv|$n_seqs|$f_rating|$f_notes|$n_temp|$n_topp|$n_freq|$n_pres"
  local tmp l; tmp=$(/usr/bin/mktemp)
  while IFS= read -r l || [ -n "$l" ]; do
    case "$l" in
      "$id|"*) printf '%s\n' "$newline" ;;
      *)       printf '%s\n' "$l" ;;
    esac
  done <"$CATALOG_FILE" >"$tmp"
  /bin/mv -f "$tmp" "$CATALOG_FILE"
  /bin/chmod 644 "$CATALOG_FILE"   # mktemp+mv leaves 600 → restore daemon-readable mode
  ok "updated '$id' (re-select it with 's $id' if it's the active main)"
}

catalog_remove_entry() {
  local id=$1
  [ -z "${id:-}" ] && { err "usage: x <id>"; return 1; }
  # id as a LITERAL field, never a regex: with the old `grep -vE "^${id}\|"`,
  # `x '.*'` deleted every row (the whole catalog). awk $1==id is exact.
  valid_catalog_id "$id" || { err "invalid id '$id'"; return 1; }
  /usr/bin/awk -F'|' -v id="$id" '$1==id{f=1} END{exit !f}' "$CATALOG_FILE" \
    || { err "unknown id: $id"; return 0; }
  confirm "remove catalog entry '$id' (downloaded files are kept)?" || return 0
  local tmp; tmp=$(/usr/bin/mktemp)
  /usr/bin/awk -F'|' -v id="$id" '$1!=id{print}' "$CATALOG_FILE" >"$tmp" && /bin/mv -f "$tmp" "$CATALOG_FILE"
  /bin/chmod 644 "$CATALOG_FILE"   # mktemp+mv leaves 600 → restore daemon-readable mode
  ok "removed catalog entry '$id'"
}

print_catalog_table() {
  local fmt="  %-16s %-5s %-6s %-7s %-10s %-4s %-5s %-3s %-6s %s\n"
  printf "$fmt" ID ROLE STATUS FLAG ENGINE GB GATED RAT ALIAS REPO
  printf "$fmt" ---------------- ---- ------ ------- ---------- ---- ----- --- ------ ----
  # Read all 17 schema columns so `notes` is exactly column 13 — not a catch-all
  # that swallows temp/top_p/freq/pres (incl. their pipes) and could mis-match
  # BROKEN against a sampling value.
  local id repo role engine quant gb gated rp tp kv seqs rating notes temp topp freq pres
  while IFS='|' read -r id repo role engine quant gb gated rp tp kv seqs rating notes temp topp freq pres; do
    case "$id" in ''|\#*) continue ;; esac
    local st mark tag="" flag=""
    st=$(model_status "$repo")
    case "$st" in ok) mark="ok" ;; partial) mark="PART" ;; *) mark="-" ;; esac
    # FLAG: BROKEN (notes say so -> not selectable) wins; else REC for rating>=5.
    case "$notes" in *BROKEN*|*broken*) flag="BROKEN" ;; esac
    if [ -z "$flag" ]; then case "${rating:-}" in 5) flag="REC" ;; esac; fi
    [ "$id" = "${ALIAS_MAIN:-}" ] && tag="${tag}main "
    printf "$fmt" \
      "$id" "${role:-text}" "$mark" "$flag" "$engine" "$gb" "$gated" "$rating" "${tag:-}" "$repo"
  done <"$CATALOG_FILE"
}

# Full detail for one model — the place to read WHY a model is BROKEN, its
# native context ceiling, parsers, footprint. 'i <id>' in the models menu.
print_model_detail() {
  local id=$1 repo role engine quant gb gated rp tp kv seqs rating notes st
  [ -z "${id:-}" ] && { err "usage: i <id>"; return 1; }
  repo=$(catalog_repo "$id"); [ -z "$repo" ] && { err "unknown id: $id"; return 1; }
  role=$(catalog_field "$id" 3); engine=$(catalog_field "$id" 4)
  quant=$(catalog_field "$id" 5); gb=$(catalog_field "$id" 6)
  gated=$(catalog_field "$id" 7); rp=$(catalog_field "$id" 8)
  tp=$(catalog_field "$id" 9); kv=$(catalog_field "$id" 10)
  seqs=$(catalog_field "$id" 11); rating=$(catalog_field "$id" 12)
  notes=$(catalog_field "$id" 13)
  st=$(model_status "$repo")
  printf "\n${C_BOLD}── %s ──────────────────────────────${C_RST}\n" "$id"
  printf "  repo        %s\n" "$repo"
  printf "  role/engine %s / %s%s\n" "${role:-text}" "${engine:-omlx}" \
    "$( [ "$id" = "${ALIAS_MAIN:-}" ] && printf '   [active main]' )"
  printf "  quant/gb    %s / %s GB\n" "${quant:--}" "${gb:-?}"
  printf "  status      %s   gated=%s   rating=%s/5\n" "$st" "${gated:-no}" "${rating:-?}"
  printf "  parsers     reasoning=%s  tool=%s\n" "${rp:-none}" "${tp:-none}"
  printf "  max_kv/seqs %s / %s\n" "${kv:-<global>}" "${seqs:-<global>}"
  case "$notes" in *BROKEN*|*broken*) printf "  ${C_RED}FLAG        BROKEN — not selectable as main (would break the server)${C_RST}\n" ;;
    *) case "${rating:-}" in 5) printf "  ${C_GRN}FLAG        REC — recommended for this box${C_RST}\n" ;; esac ;;
  esac
  printf "  notes       %s\n\n" "${notes:--}"
}

menu_models() {
  load_config
  ensure_model_catalog
  if [ ! -f "$CATALOG_FILE" ]; then err "no catalog at $CATALOG_FILE"; pause_enter; return 1; fi
  while true; do
    clear 2>/dev/null || true
    printf "${C_BOLD}── Models & aliases ───────────────────────────${C_RST}\n"
    printf "Active:  main=%s  embed=%s  rerank=%s\n" \
      "${ALIAS_MAIN:-none}" "${ALIAS_EMBED:-off}" "${ALIAS_RERANK:-off}"
    printf "${C_DIM}(ONE resident oMLX process serves main/embed/rerank together)${C_RST}\n\n"
    print_catalog_table
    printf "\nSTATUS ok = downloaded+verified (only ok is selectable).  FLAG: ${C_RED}BROKEN${C_RST}=not selectable  ${C_GRN}REC${C_RST}=recommended (rating 5).\n"
    printf "Roles: text -> 's' (main)   embed -> 'm'   rerank -> 'k'. Source: HuggingFace repo-ids.\n"
    printf "Actions:  i <id> info   d <id> download   s <id> set TEXT/main\n"
    printf "          m <id> set EMBED   k <id> set RERANK   a add   e <id> edit   x <id> remove   r <id> delete-local   t HF token   q back\n"
    read -r -p "models> " line || return 0
    local cmd arg
    cmd=$(printf '%s' "$line" | /usr/bin/awk '{print $1}')
    arg=$(printf '%s' "$line" | /usr/bin/awk '{print $2}')
    case "$cmd" in
      i) print_model_detail "$arg";    pause_enter ;;
      d) download_model "$arg";        pause_enter ;;
      s) set_model_alias main "$arg";   pause_enter ;;
      m) set_model_alias embed "$arg";  pause_enter ;;
      k) set_model_alias rerank "$arg"; pause_enter ;;
      a) catalog_add_entry;            pause_enter ;;
      e) catalog_edit_entry "$arg";    pause_enter ;;
      x) catalog_remove_entry "$arg";  pause_enter ;;
      r) delete_local_model "$arg";    pause_enter ;;
      t) set_hf_token;                 pause_enter ;;
      q|Q|"") return 0 ;;
      *) warn "unknown: $cmd"; sleep 1 ;;
    esac
  done
}

# Read-only "what could be updated" view. Changes NOTHING — the LLM stack is
# frozen on purpose; the user bumps it deliberately via OMLX_REPO_REF.
menu_updates() {
  load_config
  printf "\n${C_BOLD}── Check for updates (read-only) ──────────────${C_RST}\n"
  printf "oMLX pin: OMLX_REPO_REF=%s   (engine — frozen unless you bump it)\n\n" "${OMLX_REPO_REF:-v0.8.7}"
  local odir="${OMLX_PROJECT_DIR:-/Users/mac/projects/omlx}"
  if [ -d "$odir/.git" ]; then
    local installed latest
    installed=$(/usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$odir" describe --tags --exact-match 2>/dev/null \
      || /usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git -C "$odir" rev-parse --short HEAD 2>/dev/null)
    latest=$(/usr/bin/sudo -u "$TARGET_USER" -H /usr/bin/git ls-remote --tags --refs "${OMLX_REPO:-https://github.com/jundot/omlx}" 2>/dev/null \
      | /usr/bin/awk -F/ '{print $NF}' | /usr/bin/grep -viE 'dev|rc|a[0-9]|b[0-9]' \
      | /usr/bin/sort -V | /usr/bin/tail -1)   # stable tags only — we never pin dev/rc
    printf "  %-10s installed=%-11s latest_tag=%-11s%s\n" omlx "${installed:-?}" "${latest:-?}" \
      "$([ -n "$latest" ] && [ "$installed" != "$latest" ] && echo '   <-- newer available')"
  fi
  printf "\nLLM stack (installed vs PyPI):\n"
  local pair vn pk py
  for pair in litellm:litellm mflux:mflux; do
    vn=${pair%%:*}; pk=${pair##*:}
    py="${VENV_DIR:-/Users/mac/.macstudio-venvs}/$vn/bin/python"
    [ "$vn" = mflux ] && [ "${INSTALL_IMAGES:-0}" != 1 ] && continue
    if [ ! -x "$py" ]; then printf "  %-10s (venv not built)\n" "$pk"; continue; fi
    /usr/bin/sudo -u "$TARGET_USER" -H "$py" - "$pk" <<'PY' 2>/dev/null || printf "  %-10s (check failed)\n" "$pk"
import sys, json, urllib.request, importlib.metadata as M
pkg = sys.argv[1]
try: cur = M.version(pkg)
except Exception: cur = "?"
try:
    d = json.load(urllib.request.urlopen("https://pypi.org/pypi/%s/json" % pkg, timeout=8))
    stable = d["info"]["version"]
    try:
        from packaging.version import Version
        newest = str(max(Version(v) for v in d["releases"].keys()))
    except Exception:
        newest = stable
    flag = "" if cur in (stable, newest) else "   <-- newer available"
    print("  %-10s installed=%-11s stable=%-11s newest=%-11s%s" % (pkg, cur, stable, newest, flag))
except Exception:
    print("  %-10s installed=%-11s (PyPI n/a — offline?)" % (pkg, cur))
PY
  done
  local vdir="${VOICE_PROJECT_DIR:-/Users/mac/projects/macos-speech-server}"
  if [ "${INSTALL_VOICE:-0}" = 1 ] && [ -d "$vdir/.git" ]; then
    local vurl vhead vpin
    vurl=$(/usr/bin/git -C "$vdir" remote get-url origin 2>/dev/null)
    vhead=$(/usr/bin/git ls-remote "$vurl" HEAD 2>/dev/null | /usr/bin/cut -c1-7)
    vpin=$(printf '%s' "${VOICE_REPO_REF:-?}" | /usr/bin/cut -c1-7)
    printf "  %-10s pinned=%-14s upstream_head=%-8s%s\n" voice "$vpin" "${vhead:-?}" \
      "$([ -n "$vhead" ] && [ "$vhead" != "$vpin" ] && echo '   <-- upstream moved')"
  fi
  printf "\nHomebrew packages (all upgraded by the weekly job):\n"
  brew_ outdated 2>/dev/null | /usr/bin/sed 's/^/  /' || echo "  (brew n/a)"
  printf "macOS updates (weekly job installs non-OS items; OS updates need you):\n"
  /usr/sbin/softwareupdate -l 2>&1 | /usr/bin/grep -iE 'title:|no new software' \
    | /usr/bin/sed 's/^[[:space:]]*/  /' | /usr/bin/head -8
  if [ -s /var/macstudio/update-pending ]; then
    printf "  downloaded, waiting for you:\n"
    /usr/bin/sed 's/.*/    sudo softwareupdate -i "&" -R/' /var/macstudio/update-pending
  fi
  [ -f /var/macstudio/reboot-pending ] && printf "  restart pending — run: sudo reboot\n"
  printf "\n${C_DIM}Upgrade the LLM stack on purpose: menu 4 -> set OMLX_REPO_REF -> menu 1.${C_RST}\n"
  pause_enter
}

menu_service_ctl() {
  load_config
  while true; do
    printf "\n${C_BOLD}── Service control ────────────────────────────${C_RST}\n"
    local i=1
    local -a menu_labels=()
    for label in "${ACTIVE_LABELS[@]}"; do
      local pid state
      pid=$(daemon_pid "$label"); pid=${pid:-0}
      if daemon_loaded "$label"; then
        if [ "$pid" != 0 ]; then state="${C_GRN}running${C_RST}"; else state="${C_DIM}sleeping${C_RST}"; fi
      elif label_disabled "$label"; then state="${C_RED}disabled${C_RST}"
      else state="${C_RED}absent${C_RST}"; fi
      printf "  %2d) %-36s %b  pid=%s\n" "$i" "$label" "$state" "$pid"
      menu_labels+=("$label")
      i=$((i+1))
    done
    echo "   a) Restart all always-on  |  q) Back"
    read -r -p "Pick a number to act on (or a/q): " c
    case "$c" in
      q|Q|"") return 0 ;;
      a|A)
        for l in "${ALWAYS_ON_LABELS[@]}"; do
          daemon_loaded "$l" && /bin/launchctl kickstart -k "system/$l" && ok "kickstarted $l"
        done
        pause_enter
        ;;
      *[!0-9]*|"") continue ;;
      *)
        if [ "$c" -ge 1 ] && [ "$c" -le "${#menu_labels[@]}" ]; then
          local label="${menu_labels[$((c-1))]}"
          local is_power=0 pl
          for pl in "${POWER_LABELS[@]}"; do [ "$pl" = "$label" ] && is_power=1; done
          if [ "$is_power" = 1 ]; then
            echo "  1) kickstart (restart)  2) stop  3) view logs  4) power off (free memory permanently)  5) power on (restore autorestart)  q) back"
          else
            echo "  1) kickstart (restart)  2) stop  3) view logs  q) back"
          fi
          read -r -p "Action: " a
          case "$a" in
            1) /bin/launchctl kickstart -k "system/$label" && ok "kickstarted $label" ;;
            2) /bin/launchctl stop "$label" && ok "stop signal sent to $label" ;;
            3) local logf
               logf=$(label_log "$label")
               if [ -f "$logf" ]; then /usr/bin/tail -n 40 "$logf"; else warn "log not found: $logf"; fi
               pause_enter
               ;;
            4) [ "$is_power" = 1 ] && { local _prev_ia="$INTERACTIVE"; cli_set_service_power "$label" off; INTERACTIVE="$_prev_ia"; } ;;
            5) [ "$is_power" = 1 ] && { local _prev_ia="$INTERACTIVE"; cli_set_service_power "$label" on; INTERACTIVE="$_prev_ia"; } ;;
          esac
        fi
        ;;
    esac
  done
}

menu_cleanup() {
  while true; do
    printf "\n${C_BOLD}── Clean-up tasks ─────────────────────────────${C_RST}\n"
    echo "  1) Purge logs older than 30 days in $LOG_DIR"
    echo "  2) Uninstall node_exporter"
    echo "  q) Back"
    read -r -p "Choice: " c
    case "$c" in
      q|Q|"") return 0 ;;
      1) /usr/bin/find "$LOG_DIR" -type f -name '*.log*' -mtime +30 -print -delete 2>/dev/null; pause_enter ;;
      2) confirm "uninstall node_exporter?" && brew_ uninstall node_exporter >/dev/null 2>&1 || true; pause_enter ;;
    esac
  done
}

# Follow a log live; Ctrl-C returns to the menu (trap keeps the TUI alive).
# For the text-engine log we filter to the lines that show what the model is
# actually doing (requests, completions, running/queued, errors) — rest is noise.
follow_log() {
  local f=$1
  printf "\n${C_DIM}── live: %s  (Ctrl-C to stop) ──${C_RST}\n" "$f"
  trap 'true' INT
  case "$f" in
    *omlx-main.log)
      # Request/throughput/error lines of oMLX's own log — refine
      # if oMLX changes its log vocabulary.
      /usr/bin/tail -n 20 -F "$f" 2>/dev/null \
        | /usr/bin/grep --line-buffered -E 'REQUEST|Chat completion|tok/s|running=|ABORTED|schedule|Error|Traceback|mllm=' || true ;;
    *)
      /usr/bin/tail -n 40 -F "$f" 2>/dev/null || true ;;
  esac
  trap - INT
  printf "\n${C_DIM}(stopped)${C_RST}\n"
}

menu_logs() {
  printf "\n${C_BOLD}── Logs in %s ──${C_RST}\n" "$LOG_DIR"
  local files=()
  for f in "$LOG_DIR"/*.log; do [ -f "$f" ] && files+=("$f"); done
  if [ "${#files[@]}" = 0 ]; then warn "no logs found"; pause_enter; return 0; fi
  local i=1
  for f in "${files[@]}"; do printf "  %2d) %s\n" "$i" "$(basename "$f")"; i=$((i+1)); done
  echo "   q) Back"
  echo "   Tip: prefix with 'f' to FOLLOW live (e.g. 'f 1'); a number alone = last 100 lines."
  read -r -p "View which? " c
  local follow=0
  case "$c" in
    f\ *|F\ *) follow=1; c=${c#* } ;;
    f*|F*)     follow=1; c=${c#?} ;;
  esac
  case "$c" in
    q|Q|"") return 0 ;;
    *[!0-9]*) return 0 ;;
  esac
  if [ "$c" -ge 1 ] && [ "$c" -le "${#files[@]}" ]; then
    if [ "$follow" = 1 ]; then
      follow_log "${files[$((c-1))]}"
    else
      /usr/bin/tail -n 100 "${files[$((c-1))]}"
    fi
    pause_enter
  fi
}

menu_uninstall() {
  echo
  warn "This will REMOVE everything this tool installed (plists, wrappers, logs, config)."
  warn "It will NOT touch Homebrew or your downloaded models."
  if ! confirm "Proceed with uninstall?"; then return 0; fi
  for label in "${ALL_LABELS[@]}"; do
    bootout_plist "$label"
    /bin/rm -f "$PLIST_DIR/$label.plist"
  done
  remove_meetings_capture
  /bin/rm -rf "$LIBEXEC_DIR"/meetings-server.py "$LIBEXEC_DIR"/meetings-ui.html
  /bin/rm -f "$LIBEXEC_DIR"/docsearch.py "$LIBEXEC_DIR"/docsearch-ui.html
  /bin/rm -rf "$LIBEXEC_DIR"/start-*.sh "$LIBEXEC_DIR"/ondemand-proxy.py \
              "$LIBEXEC_DIR"/silicon-exporter.py \
              "$LIBEXEC_DIR"/ondemand-exporter.py "$LIBEXEC_DIR"/llm-watchdog.sh \
              "$LIBEXEC_DIR"/mqtt-bridge.py "$LIBEXEC_DIR"/dashboard.py \
              "$LIBEXEC_DIR"/dashboard-ui.html "$LIBEXEC_DIR"/paperless-ocr.py \
              "$LIBEXEC_DIR"/mflux-server.py "$LIBEXEC_DIR"/say-tts-server.py \
              "$LIBEXEC_DIR"/vnc-secfilter.py
  /bin/rm -rf /usr/local/etc/macstudio-models
  /bin/rm -f /usr/local/etc/litellm.config.yaml
  /bin/rm -f "$SBIN_DIR/set-iogpu-wired-limit.sh" "$SBIN_DIR/weekly-autoupdate.sh" \
             "$SBIN_DIR/motd-compose.sh" "$MOTD_BASE"
  for b in llm-status llm-restart llm-update llm-service-ctl llm-logs llm-models paperless-ocr; do
    /bin/rm -f "$BIN_DIR/$b"
  done
  # Remove the sudoers drop-ins this tool wrote — especially macstudio-ondemand,
  # which grants passwordless `launchctl stop`; leaving it after uninstall is a
  # lingering privilege grant.
  /bin/rm -f /etc/sudoers.d/macstudio-tui /etc/sudoers.d/macstudio-ondemand \
             /etc/sudoers.d/99-macstudio-bootstrap
  /bin/rm -rf /usr/local/share/novnc
  warn "Kept: meeting transcripts/audio in ${MEETINGS_DATA_DIR:-/Users/Shared/meetings}"
  warn "Kept: document search index in ${DOCSEARCH_DATA_DIR:-/Users/Shared/docsearch}"
  warn "Kept: Python venvs ($VENV_DIR) and the HuggingFace model cache"
  warn "      (${HF_CACHE_DIR:-~/.cache/huggingface}). Delete those by hand to reclaim disk."
  warn "Left ON (system settings, one-way like install): Screen Sharing/VNC, the SMB share,"
  warn "     the iogpu.wired_limit sysctl, and pmset power settings. Revert those in System Settings."
  if [ -f "$MOTD_BACKUP" ]; then /bin/cp -f "$MOTD_BACKUP" "$MOTD_FILE"; fi
  /bin/rm -f "$CONF_FILE" "$REPO_POINTER_FILE"
  /bin/rm -rf "$LOG_DIR"
  ok "uninstalled (Homebrew + your venvs/models untouched)"
  pause_enter
}

print_header() {
  printf "\n${C_BOLD}══════════════════════════════════════════════════════════════════════\n"
  printf "  Mac Studio Headless LLM Server  —  setup.sh v%s\n" "$SCRIPT_VERSION"
  printf "══════════════════════════════════════════════════════════════════════${C_RST}\n"
}

main_menu() {
  need_root "$@"
  # First-run welcome: guide the user through service selection before the
  # normal TUI. Config file was absent at startup → FIRST_RUN=1.
  if [ "${FIRST_RUN:-0}" = 1 ]; then
    clear 2>/dev/null || true
    print_header
    load_config   # writes defaults if absent
    printf "\n${C_BOLD}Welcome — first run detected.${C_RST}\n"
    printf "Default config written to %s\n" "$CONF_FILE"
    printf "Step 1: pick which optional services you want installed.\n"
    printf "        (Everything is on by default. Re-run later to add more.)\n"
    pause_enter
    menu_select_services
    FIRST_RUN=0
  fi
  while true; do
    clear 2>/dev/null || true
    print_header
    verify_and_summary
    echo "Main menu:"
    echo "  1) Install / update everything   (recommended — applies current config)"
    echo "  2) Select services to install…   (toggle MLX / images / voice / immich / docling / …)"
    echo "  3) Models & aliases…             (download MLX models, pick main / embed / rerank)"
    echo "  4) Change settings…"
    echo "  5) Service control…"
    echo "  6) Check for updates…           (versions: LLM stack / brew / macOS — read-only)"
    echo "  7) Run weekly autoupdate now     (OS + brew system packages only)"
    echo "  8) Clean-up tasks…"
    echo "  9) View logs…"
    echo " 10) Uninstall everything this tool installed"
    echo "  q) Quit"
    read -r -p "Choice: " choice
    case "$choice" in
      1) apply_everything; pause_enter ;;
      2) menu_select_services ;;
      3) menu_models ;;
      4) menu_settings ;;
      5) menu_service_ctl ;;
      6) menu_updates ;;
      7) log "running weekly-autoupdate.sh NOW"; /bin/bash "$SBIN_DIR/weekly-autoupdate.sh" || true; pause_enter ;;
      8) menu_cleanup ;;
      9) menu_logs ;;
      10) menu_uninstall ;;
      q|Q|"") exit 0 ;;
      *) warn "unknown choice: $choice"; sleep 1 ;;
    esac
  done
}

show_help() {
  cat <<USAGE
MacStudio LLM Server — setup.sh v${SCRIPT_VERSION}

  sudo bash setup.sh             Interactive TUI (recommended)
  sudo bash setup.sh --apply     Non-interactive install/update (no prompts)
  sudo bash setup.sh --status    Print live status and exit
  sudo bash setup.sh --models    Open the model manager (download / pick main / embed / rerank)
  sudo bash setup.sh --check-updates
                                 Show available brew / venv / oMLX updates (no changes)
  sudo bash setup.sh --update-immich-ml
                                 Re-pull the floating immich-ml image tag and
                                 recreate the container only if it changed
                                 (used by the weekly autoupdate)
  sudo bash setup.sh --set-model <main|embed|rerank> <id>
                                 Switch a model slot non-interactively (same
                                 validation as the TUI; used by the MQTT bridge
                                 and the web dashboard)
  sudo bash setup.sh --set-config KEY VALUE
                                 Save one config key (no apply; key must exist)
  sudo bash setup.sh --set-service-power <label> <on|off>
                                 Persistently power off/on the main LLM
                                 (oMLX) to free/restore memory (off =
                                 disable+bootout, survives --apply and reboot;
                                 on = enable+bootstrap, normal autorestart)
  sudo bash setup.sh --config-schema
                                 Dump KEY<TAB>current<TAB>default<TAB>hint
  sudo bash setup.sh --add-model id=<slug> repo=<org/name> [role=text] [engine=] [gb=] [gated=no]
                                 Append a new catalog entry (then download it)
  sudo bash setup.sh --edit-model id=<slug> [repo=] [gb=] [reasoning=] [tool=]
                                 [max_kv=] [max_seqs=] [rating=] [notes=] [temp=] …
                                 Edit fields of an existing catalog entry in place
  sudo bash setup.sh --remove-model <id>
                                 Remove a catalog row (local files are kept)
  sudo bash setup.sh --download-model <id>
                                 Download a catalog model non-interactively
  sudo bash setup.sh --delete-model <id>
                                 Delete a model's local HF files (row is kept)
  sudo bash setup.sh --set-hf-token
                                 Store the HF token read from STDIN (empty=logout)
  sudo bash setup.sh --help      Show this help

Global modifiers (combine with any mode above):
  -v, --verbose                  Chatty output ([dbg] decision traces)
  -d, --debug                    Shell-level trace (set -x with file:line)

Re-running is always safe — every action inspects current state first.
Config lives at: $CONF_FILE
Logs: $LOG_DIR
USAGE
}

# ===========================================================================
# Argv dispatch
# ===========================================================================

# Pre-parse global modifiers (-v/-d). They can appear in any position; we
# set VERBOSE/DEBUG eagerly so they affect every subsequent step, strip them
# from the dispatched argv, but keep the ORIGINAL argv around so the sudo
# re-exec can pass the flags through (shell variables don't survive re-exec).
# Bash 3.2 + `set -u` errors on "${arr[@]}" when empty, so guard the rebuild.
if [ "$#" -gt 0 ]; then
  _orig_args=("$@")
  for _arg in "$@"; do
    case "$_arg" in
      -v|--verbose) VERBOSE=1 ;;
      -d|--debug)   DEBUG=1; VERBOSE=1 ;;
    esac
  done
  _args=()
  for _arg in "$@"; do
    case "$_arg" in
      -v|--verbose|-d|--debug) ;;
      *) _args+=("$_arg") ;;
    esac
  done
  if [ "${#_args[@]}" -gt 0 ]; then
    set -- "${_args[@]}"
  else
    set --
  fi
  unset _args _arg
else
  _orig_args=()
fi
[ "$DEBUG" = 1 ] && { PS4='+ ${BASH_SOURCE##*/}:${LINENO}: '; set -x; }

# First-run detection: config-file absence at startup triggers the welcome
# flow in main_menu(). The self-elevate re-exec below re-runs the script, so
# this is naturally re-evaluated in the child — no state to pass through.
FIRST_RUN=0
[ -f "$CONF_FILE" ] || FIRST_RUN=1

# Reject an unknown flag BEFORE self-elevating, so a typo doesn't first prompt
# for a sudo password and only then report the error. A non-dash positional
# falls through to the TUI dispatch below unchanged.
case "${1:-}" in
  ""|--help|-h|--apply|--status|--models|--check-updates|--set-model|--set-config|\
  --set-service-power|--config-schema|--download-model|--delete-model|--add-model|\
  --edit-model|--remove-model|--set-hf-token|--update-immich-ml) : ;;
  -*) err "unknown flag: $1"; show_help; exit 2 ;;
esac

# Self-elevate before doing real work. Use the stripped argv for the help
# check (so `-d --help` still skips sudo), but pass the ORIGINAL argv to
# the re-exec so global modifiers survive.
case "${1:-}" in
  --help|-h) : ;;   # help is readable; don't require sudo
  *)
    if [ "$(id -u)" -ne 0 ]; then
      if [ "${#_orig_args[@]}" -gt 0 ]; then
        exec sudo -E /bin/bash "$0" "${_orig_args[@]}"
      else
        exec sudo -E /bin/bash "$0"
      fi
    fi
    ;;
esac
unset _orig_args

case "${1:-}" in
  --apply)  INTERACTIVE=0; shift; apply_everything "$@" ;;
  --status) INTERACTIVE=0; load_config; verify_and_summary ;;
  --models) need_root "$@"; menu_models ;;
  --set-model) need_root "$@"; shift; cli_set_model "$@" ;;
  --set-config) need_root "$@"; shift; cli_set_config "$@" ;;
  --set-service-power) need_root "$@"; shift; cli_set_service_power "$@" ;;
  --config-schema) need_root "$@"; cli_config_schema ;;
  --download-model) need_root "$@"; shift; cli_download_model "$@" ;;
  --delete-model) need_root "$@"; shift; cli_delete_model "$@" ;;
  --add-model) need_root "$@"; shift; cli_add_model "$@" ;;
  --edit-model) need_root "$@"; shift; cli_edit_model "$@" ;;
  --remove-model) need_root "$@"; shift; cli_remove_model "$@" ;;
  --set-hf-token) need_root "$@"; cli_set_hf_token ;;
  --check-updates) need_root "$@"; menu_updates ;;
  --update-immich-ml) need_root "$@"; cli_update_immich_ml ;;
  --help|-h) show_help ;;
  "") main_menu "$@" ;;
  *) err "unknown flag: $1"; show_help; exit 2 ;;
esac
