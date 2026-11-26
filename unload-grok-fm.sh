#!/bin/bash
# Stop grok-fm and the on-device model proxy. Does not stop the signed-in `grok` command.
set -euo pipefail

ROOT="${HOME}/grok-fm"

stop_grok_fm() {
  if [ -e "${ROOT}/bin/grok-fm-bin" ]; then
    pkill -f "${ROOT}/bin/grok-fm-bin" >/dev/null 2>&1 || true
  fi
  pkill -f "${ROOT}/bin/grok-fm " >/dev/null 2>&1 || true
}

stop_proxy() {
  AGENT="${HOME}/Library/LaunchAgents/com.grok-fm.serve.plist"
  DOMAIN="gui/$(id -u)"
  if [ -f "$AGENT" ]; then
    launchctl bootout "$DOMAIN" "$AGENT" >/dev/null 2>&1 || true
  fi
  pkill -f "${ROOT}/bin/fm_openai_proxy.py" >/dev/null 2>&1 || true
  # The proxy owns fm serve on 19761. Stop a leftover listener if the proxy died first.
  listener="$(lsof -nP -iTCP:19761 -sTCP:LISTEN -t 2>/dev/null || true)"
  if [ -n "$listener" ]; then
    kill $listener >/dev/null 2>&1 || true
  fi
  i=0
  while [ "$i" -lt 20 ]; do
    if ! curl -fsS --max-time 1 "http://127.0.0.1:19760/health" >/dev/null 2>&1; then
      return 0
    fi
    i=$((i + 1))
    sleep 1
  done
  echo "The system model proxy is still answering on 127.0.0.1:19760." >&2
  return 1
}

stop_grok_fm
stop_proxy

if pgrep -f "${ROOT}/bin/grok-fm-bin" >/dev/null 2>&1; then
  echo "grok-fm is still running." >&2
  exit 1
fi
echo "grok-fm and the system model proxy are stopped."
