#!/usr/bin/env bash
# Install the dogfood schedule on this host (laptop). Idempotent.
# Two tiers: the fast tier (~25 min on the authors' laptop) runs twice
# daily; the history tier (mined SWE-bench-class fixtures, hours long, never
# in the ledger) runs weekly — Saturday 01:17, so it is done before the
# 12:30 fast slot. Env overrides allowed in the user crontab entry.
set -euo pipefail
HERE="$(cd "$(dirname "$0")/.." && pwd)"
# The cron redirect targets $HERE/logs/cron.log: create it now so the first
# scheduled run on a fresh checkout does not fail before dogfood_nightly
# gets a chance to mkdir it.
mkdir -p "$HERE/logs"
ENV="JANUS_S1_BACKEND=laya JANUS_S2_BASE_URL=http://127.0.0.1:8081/v1 JANUS_MAX_REPAIR_ATTEMPTS=2 JANUS_S2_LOADAVG_LIMIT=3.5"
# Optional memory handoff: DOGFOOD_FREE_UNIT=<systemd unit> in this
# script's environment is carried into all three cron lines.
if [ -n "${DOGFOOD_FREE_UNIT:-}" ]; then ENV="$ENV DOGFOOD_FREE_UNIT=$DOGFOOD_FREE_UNIT"; fi
CMD="$HERE/dev/dogfood_nightly.sh >> $HERE/logs/cron.log 2>&1"
FAST_1="17 3 * * * $ENV DOGFOOD_TIER=fast $CMD"
FAST_2="30 12 * * * $ENV DOGFOOD_TIER=fast $CMD"
HISTORY="17 1 * * 6 $ENV DOGFOOD_TIER=history $CMD"
PRUNE="3 4 1 * * rm -rf ~/.cache/pip/*"
( { crontab -l 2>/dev/null || true; } | grep -v "dogfood_nightly.sh\|cache/pip" || true
  echo "$FAST_1"; echo "$FAST_2"; echo "$HISTORY"; echo "$PRUNE" ) | crontab -
echo "installed:"; crontab -l | grep -E "dogfood|pip"
