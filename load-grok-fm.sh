#!/bin/bash
# Start the on-device system model proxy and, in a terminal, replace the shell with grok-fm.
set -euo pipefail

ROOT="${HOME}/grok-fm"
export GROK_HOME="${HOME}/.grok-fm"
export PATH="${ROOT}/bin:${PATH}"

if [ ! -x "${ROOT}/bin/grok-fm" ] || [ ! -f "${ROOT}/bin/fm_openai_proxy.py" ]; then
  echo "grok-fm is not installed. Run install_grok_fm_system.sh from the mac_shop package." >&2
  exit 1
fi

start_proxy() {
  if curl -fsS --max-time 2 "http://127.0.0.1:19760/health" >/dev/null 2>&1; then
    return 0
  fi
  AGENT="${HOME}/Library/LaunchAgents/com.grok-fm.serve.plist"
  DOMAIN="gui/$(id -u)"
  if [ -f "$AGENT" ]; then
    launchctl bootstrap "$DOMAIN" "$AGENT" >/dev/null 2>&1 || true
    launchctl kickstart -k "${DOMAIN}/com.grok-fm.serve" >/dev/null 2>&1 || true
  else
    mkdir -p "${ROOT}/logs"
    python3 "${ROOT}/bin/fm_openai_proxy.py" >>"${ROOT}/logs/proxy.log" 2>&1 &
  fi
  i=0
  while [ "$i" -lt 40 ]; do
    if curl -fsS --max-time 2 "http://127.0.0.1:19760/health" >/dev/null 2>&1; then
      return 0
    fi
    i=$((i + 1))
    sleep 1
  done
  echo "The system model proxy did not start on 127.0.0.1:19760." >&2
  return 1
}

start_proxy
echo "Apple system model is answering on 127.0.0.1:19760."

if [ -t 0 ] && [ -t 1 ]; then
  echo "Starting grok-fm."
  exec "${ROOT}/bin/grok-fm" "$@"
fi

echo "grok-fm is ready. Open a terminal and run: ${ROOT}/bin/grok-fm"
"${ROOT}/bin/grok-fm" --version
