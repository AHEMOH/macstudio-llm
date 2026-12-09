#!/usr/bin/env bash
# Launched by com.local.voicetodo — voice to-do logic + LAN API (services/voicetodo.py).
# Keeps the Apple Reminders list VOICETODO_LIST sorted by urgency/effort with the local
# gateway (main-fast). The list itself is reached through the EventKit bridge
# VoiceTodo.app (LaunchAgent com.local.voicetodo.bridge, 127.0.0.1:VOICETODO_BRIDGE_PORT).
# stdlib-only, macOS' own python3. Settings come from the plist's environment.
set -eu

CONF=/usr/local/etc/macstudio.conf
[ -r "$CONF" ] && . "$CONF"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
export VOICETODO_AI_URL="http://127.0.0.1:${LITELLM_PORT:-11434}/v1/chat/completions"
umask 002   # the data dir is shared with the bridge's user (group staff)

exec /usr/bin/python3 /usr/local/libexec/voicetodo.py
