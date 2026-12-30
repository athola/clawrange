#!/bin/sh
# OpenClaw healthcheck — reports whether the gateway is serving.
#
# Reports only. Docker acts on the exit code; a probe must never try to
# restart its own container.
#
# Two checks: the gateway answers, and sync-heartbeat.sh (run in the
# background at start) left no failure marker. It writes one, with the cause
# this script prints, when:
#   - the heartbeat job could not be found, created or capped to the max-ops
#     tools, so no safe heartbeat reaches the proxy;
#   - HEARTBEAT.md could not be loaded into the job's scratch;
#   - another heartbeat job is enabled, which bypasses the proxy;
#   - `openclaw secrets audit` failed or found a plaintext credential.
#
# A stuck Telegram provider is not detected: OpenClaw logs a send only when it
# fails, so silence in the log is normal.

set -e

# /run is a root-owned tmpfs (docker-compose.yml), out of the node user's
# reach. A symlink there is never sync-heartbeat.sh's output, so it is
# ignored rather than read; the read is bounded either way.
MARKER="${SYNC_HEARTBEAT_MARKER:-/run/sync-heartbeat.failed}"

# curl, not wget: OpenClaw 2026.8+ images no longer ship wget.
curl -sf -o /dev/null --max-time 5 http://127.0.0.1:18789/healthz || exit 1

if [ -f "$MARKER" ] && [ ! -L "$MARKER" ]; then
  echo "heartbeat sync failed: $(head -c 512 "$MARKER")"
  exit 1
fi

exit 0
