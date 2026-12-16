#!/usr/bin/env bash
# Launched by com.local.meetings — meeting transcription server + web page
# (services/meetings-server.py). Transcribes the chunks the capture agent
# (com.local.meetings.capture) records, through the Parakeet STT backend
# (INSTALL_VOICE, :VOICESTT_PUBLIC_PORT). stdlib-only, macOS' own python3.
set -eu

CONF=/usr/local/etc/macstudio.conf
[ -r "$CONF" ] && . "$CONF"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export MEETINGS_PORT="${MEETINGS_PORT:-8765}"
export MEETINGS_DATA_DIR="${MEETINGS_DATA_DIR:-/Users/Shared/meetings}"
export MEETINGS_LANGUAGE="${MEETINGS_LANGUAGE:-auto}"
export MEETINGS_GAP_MIN="${MEETINGS_GAP_MIN:-10}"
export MEETINGS_REFINE_SEC="${MEETINGS_REFINE_SEC:-60}"
export MEETINGS_AUDIO_RETENTION_DAYS="${MEETINGS_AUDIO_RETENTION_DAYS:-30}"
export MEETINGS_FINAL_PASS="${MEETINGS_FINAL_PASS:-0}"
export MEETINGS_KEEP_STEREO="${MEETINGS_KEEP_STEREO:-1}"
# AI layer (corrections, translation, summary) through the local gateway — needs the MLX stack.
if [ "${INSTALL_MLX:-1}" = 1 ]; then export MEETINGS_AI="${MEETINGS_AI:-1}"; else export MEETINGS_AI=0; fi
export MEETINGS_AI_URL="http://127.0.0.1:${LITELLM_PORT:-11434}/v1/chat/completions"
export MEETINGS_AI_MODEL="${MEETINGS_AI_MODEL:-main-fast}"
export MEETINGS_AI_CONTEXT="${MEETINGS_AI_CONTEXT:-}"
export MEETINGS_TRANSLATE="${MEETINGS_TRANSLATE:-}"
export MEETINGS_SUMMARY_MIN="${MEETINGS_SUMMARY_MIN:-5}"
# MCP endpoint /mcp for agents on the LAN (anonymised answers only); token from the conf.
export MEETINGS_MCP="${MEETINGS_MCP:-0}"
export MEETINGS_MCP_TOKEN="${MEETINGS_MCP_TOKEN:-}"
export MEETINGS_MCP_REDACT="${MEETINGS_MCP_REDACT:-}"
# Which model the `embed` alias serves — stored with the vector index; a change re-embeds all.
export MEETINGS_EMBED_ID="${ALIAS_EMBED:-embed}"
export MEETINGS_SPEAKERS="${MEETINGS_SPEAKERS:-1}"
# FluidAudio CLI for speaker diarization, built by ensure_meetings_diarizer().
export MEETINGS_DIARIZE_BIN="${TARGET_HOME:-/Users/mac}/projects/fluidaudio-cli/.build/release/fluidaudiocli"
# Echo canceller for calls on loudspeakers, built by ensure_meetings_aec(); without it: echo gate.
AEC="${TARGET_HOME:-/Users/mac}/projects/meetings-aec/meetings-aec"
if [ -x "$AEC" ]; then export MEETINGS_AEC_BIN="$AEC"; else export MEETINGS_AEC_BIN=""; fi
export MEETINGS_STT_URL="http://127.0.0.1:${VOICESTT_PUBLIC_PORT:-5006}/v1/audio/transcriptions"

exec /usr/bin/python3 /usr/local/libexec/meetings-server.py
