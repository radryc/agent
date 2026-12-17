#!/usr/bin/env bash
set -euo pipefail

MODE="${MONOFS_MOUNTER_MODE:-fuse}"
MONOFS_MOUNT="${MONOFS_MOUNT:-/workspace}"
MONOFS_OVERLAY="${MONOFS_OVERLAY:-${MONOFS_OVERLAY_DIR:-/data/monofs-overlay}}"
export MONOFS_OVERLAY_DIR="${MONOFS_OVERLAY_DIR:-$MONOFS_OVERLAY}"

mkdir -p "$MONOFS_MOUNT" "$MONOFS_OVERLAY"

if [ -z "${MONOFS_ROUTER:-}" ]; then
  echo "[monofs-mounter] MONOFS_ROUTER not set; standing by with empty $MONOFS_MOUNT"
  exec tail -f /dev/null
fi

if [ "$MODE" = "headless" ]; then
  echo "[monofs-mounter] Starting unprivileged headless monofs-client: $MONOFS_ROUTER -> $MONOFS_OVERLAY"
  exec monofs-client \
    --router "$MONOFS_ROUTER" \
    --overlay "$MONOFS_OVERLAY" \
    --writable \
    --virtual-monorepo \
    --headless
fi

echo "[monofs-mounter] Starting FUSE monofs-client: $MONOFS_ROUTER -> $MONOFS_MOUNT (overlay: $MONOFS_OVERLAY)"
exec monofs-client \
  --router "$MONOFS_ROUTER" \
  --mount "$MONOFS_MOUNT" \
  --overlay "$MONOFS_OVERLAY" \
  --writable \
  --virtual-monorepo
