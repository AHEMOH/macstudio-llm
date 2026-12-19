#!/usr/bin/env bash
# Launched by com.local.docsearch — own search index over the paperless-ngx documents
# (services/docsearch.py): change detection, LLM enrichment in DOCSEARCH_WORK_HOURS,
# search page + API + MCP on DOCSEARCH_PORT. Reads paperless with the paperless-ocr
# service's URL + token (read only use). stdlib-only, macOS' own python3.
# Settings that change behaviour are in the plist's environment (reload on change);
# the rest comes from the conf here.
set -eu

CONF=/usr/local/etc/macstudio.conf
[ -r "$CONF" ] && . "$CONF"

export PATH="/usr/bin:/bin"
# Under launchd these come from the plist; a manual run (--eval) gets them from the conf.
export DOCSEARCH_PORT DOCSEARCH_DATA_DIR DOCSEARCH_TOKEN DOCSEARCH_WORK_HOURS DOCSEARCH_ENRICH
export DOCSEARCH_EMBED_ID="${DOCSEARCH_EMBED_ID:-${ALIAS_EMBED:-}}"
export DOCSEARCH_GATEWAY="http://127.0.0.1:${LITELLM_PORT:-11434}"
export DOCSEARCH_PAPERLESS_URL="${DOCSEARCH_PAPERLESS_URL:-${PAPERLESS_OCR_URL:-}}"
export DOCSEARCH_PAPERLESS_TOKEN="${PAPERLESS_OCR_TOKEN:-}"
# Documents the paperless-ocr worker is about to replace (retro-fix) stay out of the index.
export DOCSEARCH_EXCLUDE_TAGS="${DOCSEARCH_EXCLUDE_TAGS:-${PAPERLESS_OCR_SUPERSEDED_TAG:-ocr:superseded}}"
# Documents still carrying a paperless-ocr trigger tag get re-OCRed soon: index them, but
# wait with the LLM enrichment until the tag is gone.
if [ "${INSTALL_PAPERLESS_OCR:-0}" = 1 ]; then
  export DOCSEARCH_WAIT_TAGS="${PAPERLESS_OCR_TRIGGER_TAG:-ocr:apple},${PAPERLESS_OCR_TRIGGER_FORCE_TAG:-ocr:apple-force},${PAPERLESS_OCR_VLM_FORCE_TAG:-ocr:vlm-force}"
fi
# Pause the enrichment while the meeting recorder captures a meeting.
if [ "${INSTALL_MEETINGS:-0}" = 1 ]; then
  export DOCSEARCH_MEETINGS_URL="http://127.0.0.1:${MEETINGS_PORT:-8765}/api/status"
fi
umask 077   # the index holds the full text of every document

exec /usr/bin/python3 /usr/local/libexec/docsearch.py "$@"
