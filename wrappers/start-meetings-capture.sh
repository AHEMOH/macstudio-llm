#!/usr/bin/env bash
# Run by MeetingRecorder.app (LaunchAgent com.local.meetings.capture in the
# auto-login session of MEETINGS_SESSION_USER). The app holds the macOS
# microphone permission; this loop and its ffmpeg inherit it. Over SSH or from a
# LaunchDaemon, macOS refuses microphone access outright ("background session").
#
# Records MEETINGS_DEVICE whenever it is plugged in and recording is not paused,
# as MEETINGS_CHUNK_SEC-second 16 kHz mono WAV chunks into $MEETINGS_DATA_DIR/spool.
# com.local.meetings (meetings-server.py) transcribes and removes them.
# Control files in $MEETINGS_DATA_DIR/run (written by the server):
#   paused   exists = don't record        rotate   close the current chunk now
# State for the server/web page: run/capture = "<epoch> <state> <detail>".
# bash 3.2 (macOS /bin/bash).
set -u

CONF=/usr/local/etc/macstudio.conf
[ -r "$CONF" ] && . "$CONF"

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
umask 002   # spool/run are shared with the server's user (group staff)

DATA="${MEETINGS_DATA_DIR:-/Users/Shared/meetings}"
SPOOL="$DATA/spool"
RUN="$DATA/run"
DEVICE="${MEETINGS_DEVICE:-ReSpeaker}"
CHUNK="${MEETINGS_CHUNK_SEC:-10}"
case "$CHUNK" in ''|*[!0-9]*) CHUNK=10 ;; esac
FFMPEG=/opt/homebrew/bin/ffmpeg
STALL_SEC=20

/bin/mkdir -p "$SPOOL" "$RUN"

log() { echo "$(/bin/date '+%F %T') capture: $*"; }
status() {
  printf '%s %s %s\n' "$(/bin/date +%s)" "$1" "${2:-}" >"$RUN/capture.tmp" \
    && /bin/mv -f "$RUN/capture.tmp" "$RUN/capture"
}

# Index of the first AVFoundation AUDIO device whose name contains $DEVICE.
# Lines look like: [AVFoundation indev @ 0x…] [0] ReSpeaker 4 Mic Array (UAC1.0)  [uid:…]
device_index() {
  "$FFMPEG" -hide_banner -f avfoundation -list_devices true -i "" 2>&1 \
    | /usr/bin/awk -v want="$DEVICE" '
        /AVFoundation audio devices/ { a = 1; next }
        a && match($0, /\] \[[0-9]+\] /) {
          rest = substr($0, RSTART + 3); idx = rest; sub(/\].*/, "", idx)
          name = substr(rest, length(idx) + 3)
          if (index(tolower(name), tolower(want))) { print idx; exit }
        }'
}

# "<name> <size>" of the newest chunk — the stall watchdog compares it over time.
newest_chunk() {
  local f
  f=$(/bin/ls -t "$SPOOL"/*.wav 2>/dev/null | /usr/bin/head -1)
  [ -n "$f" ] && /usr/bin/stat -f '%N %z' "$f" 2>/dev/null
}

pid=""
stop_rec() {
  [ -n "$pid" ] || return 0
  kill -INT "$pid" 2>/dev/null   # ffmpeg finalizes the current WAV on SIGINT
  local i=0
  while kill -0 "$pid" 2>/dev/null && [ "$i" -lt 20 ]; do sleep 0.5; i=$((i + 1)); done
  kill -9 "$pid" 2>/dev/null
  wait "$pid" 2>/dev/null
  pid=""
}
trap 'stop_rec; status stopped; exit 0' TERM INT

log "started (device '$DEVICE', ${CHUNK}s chunks, spool $SPOOL)"
while true; do
  perm=$(/bin/cat "$RUN/mic_access" 2>/dev/null || echo unknown)
  if [ "$perm" != granted ]; then status no-permission "$perm"; sleep 5; continue; fi
  if [ -e "$RUN/paused" ]; then status paused; sleep 3; continue; fi
  idx=$(device_index)
  if [ -z "$idx" ]; then status no-mic "$DEVICE"; sleep 5; continue; fi

  /bin/rm -f "$RUN/rotate"
  log "recording audio device $idx"
  # -flush_packets 1: without it the segment muxer keeps the audio in its buffer, the
  # file does not grow, and both the stall watchdog below and the server (which treats
  # an unchanged file as finished) misjudge it — seen live on the first deploy.
  "$FFMPEG" -hide_banner -nostdin -nostats -loglevel error -f avfoundation -i ":$idx" \
    -ac 1 -ar 16000 -c:a pcm_s16le -flush_packets 1 \
    -f segment -segment_time "$CHUNK" -reset_timestamps 1 -strftime 1 \
    "$SPOOL/%Y%m%d-%H%M%S.wav" &
  pid=$!
  started=$(/bin/date +%s); last_sig=""; last_change=$started
  status recording "$idx"
  while kill -0 "$pid" 2>/dev/null; do
    sleep 2
    now=$(/bin/date +%s)
    if [ -e "$RUN/paused" ]; then log "paused"; stop_rec; break; fi
    if [ -e "$RUN/rotate" ]; then log "chunk rotation requested"; stop_rec; /bin/rm -f "$RUN/rotate"; break; fi
    sig=$(newest_chunk)
    if [ "$sig" != "$last_sig" ]; then last_sig=$sig; last_change=$now; fi
    if [ $((now - last_change)) -gt "$STALL_SEC" ]; then
      log "no audio data for ${STALL_SEC}s (unplugged?) — stopping ffmpeg"
      stop_rec; break
    fi
    status recording "$idx"
  done
  if [ -n "$pid" ]; then
    wait "$pid"; rc=$?; pid=""
    log "ffmpeg exited ($rc)"
    if [ $(( $(/bin/date +%s) - started )) -lt 10 ]; then status error "ffmpeg exited $rc"; sleep 10; fi
  fi
done
