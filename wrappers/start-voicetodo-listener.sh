#!/usr/bin/env bash
# Run by VoiceTodo.app (LaunchAgent com.local.voicetodo.bridge in the auto-login session
# of VOICETODO_SESSION_USER) when VOICETODO_LISTEN=1. The app holds the macOS microphone
# permission; this listener and its ffmpeg inherit it. Over SSH or from a LaunchDaemon,
# macOS refuses microphone access outright ("background session").
# Wake word → command → com.local.voicetodo; see services/voicetodo-listener.py.
set -u

CONF=/usr/local/etc/macstudio.conf
set -a                       # the listener reads its settings from the environment
[ -r "$CONF" ] && . "$CONF"
set +a

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
umask 002   # run/ is shared with the service's user (group staff)

PY=/usr/local/libexec/voicetodo-venv/bin/python
if [ ! -x "$PY" ]; then
  echo "$(/bin/date '+%F %T') listener: venv missing ($PY) — run: sudo bash setup.sh --apply"
  sleep 60
  exit 1
fi
exec "$PY" /usr/local/libexec/voicetodo-listener.py
