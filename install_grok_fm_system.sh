#!/bin/bash
# Install grok-fm against the on-device Apple system model reported by `fm available`.
# No weights are downloaded. The model stays inside macOS and is reached through `fm serve`.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")" && pwd)"
INSTALLER="$ROOT/install_grok_fm.py"
LOG="$ROOT/logs/install.log"

mkdir -p "$ROOT/logs"

if [[ ! -f "$INSTALLER" ]]; then
  echo "missing installer: $INSTALLER" >&2
  exit 1
fi

available="$(/usr/bin/fm available 2>&1)" || {
  echo "fm available failed: $available" >&2
  exit 1
}
case "$available" in
  *"System model available"*) ;;
  *)
    echo "the system model is not available: $available" >&2
    exit 1
    ;;
esac

license="$(/usr/bin/fm license --status 2>&1)" || {
  echo "fm license --status failed: $license" >&2
  exit 1
}
case "$license" in
  *Agreed*) ;;
  *)
    echo "the Foundation Models license is not agreed. Run: fm license" >&2
    echo "$license" >&2
    exit 1
    ;;
esac

export PYTHONUNBUFFERED=1

{
  echo "=== $(date '+%Y-%m-%d %H:%M:%S') system model ==="
  echo "$available"
  echo "running $INSTALLER"
} | tee -a "$LOG"

python3 -u "$INSTALLER" "$@" 2>&1 | tee -a "$LOG"
