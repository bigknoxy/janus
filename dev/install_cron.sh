#!/usr/bin/env bash
# Install the nightly dogfood on this host (laptop). Idempotent.
# Runs 03:17 local time. Env overrides allowed in the user crontab entry.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
# The cron redirect targets $HERE/logs/cron.log: create it now so the first
# scheduled run on a fresh checkout does not fail before dogfood_nightly
# gets a chance to mkdir it.
mkdir -p "$HERE/logs"
LINE="17 3 * * * JANUS_S1_BACKEND=laya JANUS_S2_BASE_URL=http://127.0.0.1:8081/v1 JANUS_MAX_REPAIR_ATTEMPTS=2 JANUS_S2_LOADAVG_LIMIT=3.5 $HERE/dev/dogfood_nightly.sh >> $HERE/logs/cron.log 2>&1"
PRUNE="3 4 1 * * rm -rf ~/.cache/pip/*"
( { crontab -l 2>/dev/null || true; } | grep -v "dogfood_nightly.sh\|cache/pip" || true; echo "$LINE"; echo "$PRUNE" ) | crontab -
echo "installed:"; crontab -l | grep -E "dogfood|pip"
