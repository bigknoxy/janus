#!/usr/bin/env bash
# Nightly dogfood: run an eval tier on the laptop against the real local
# models. Output: $JANUS_HOME/logs/dogfood[-history]-<date>.{md,json}
# Tiers (DOGFOOD_TIER, default fast): fast = everything but history, ~25 min, twice
# daily; history = the mined SWE-bench-class family, weekly.
# Exit 1 on any CORRUPT / INFRA / BAD-FIXTURE row; exit 3 on disk-guard
# abort. Install: dev/install_cron.sh (laptop-side).
set -u
HERE="$(cd "$(dirname "$0")/.." && pwd)"
LOGS="$HERE/logs"
mkdir -p "$LOGS"
STAMP=$(date +%Y%m%d-%H%M)

# Single-flight lock: a manual probing run and the cron run must never
# fight the same single-slot llama-server (2026-09-27 rank-probe collision).
# Manual-launch pattern (2026-09-30 flock lesson): flock must hold the lock
# for the eval's lifetime —
#   nohup flock "$LOGS/.eval.lock" -c "env ... eval.py ... > log 2>&1" &
# never `flock ... -c "nohup eval ... &"` — the inner & releases the lock when
# the wrapper shell exits, and the eval runs outside single-flight.
LOCK="$LOGS/.eval.lock"
exec 9>"$LOCK"
if ! flock -n 9; then
  echo "[skip] another janus eval is running (lock: $LOCK)" >&2
  exit 0
fi

export CUDA_VISIBLE_DEVICES="" USE_TF=0
export JANUS_S2_BASE_URL="${JANUS_S2_BASE_URL:-http://127.0.0.1:8081/v1}"
export JANUS_S1_BACKEND="${JANUS_S1_BACKEND:-laya}"
TIER="${DOGFOOD_TIER:-fast}"
REPORT_PREFIX="dogfood"
[ "$TIER" = history ] && REPORT_PREFIX="dogfood-history"

# Disk pre-flight: this laptop historically runs at 100% — prune the
# re-downloadable pip cache and hard-fail loud if still tight (<800MB
# risks OOM-adjacent writes mid-run).
FREE_MB=$(df -m "$HERE" | awk 'NR==2 {print $4}')
if [ "$FREE_MB" -lt 800 ]; then
  echo "[disk-guard] ${FREE_MB}MB free — pruning pip cache" >&2
  rm -rf ~/.cache/pip/* 2>/dev/null || true
  FREE_MB=$(df -m "$HERE" | awk 'NR==2 {print $4}')
fi
if [ "$FREE_MB" -lt 400 ]; then
  echo "[disk-guard] ABORT: only ${FREE_MB}MB free after prune" >&2
  exit 3
fi

# Memory handoff (optional): a local inference service can hold more RAM
# than the eval's ~1.7GiB Laya checkpoint can spare, and the run then aborts
# at the mem-guard below. Name its systemd unit in DOGFOOD_FREE_UNIT and it
# is stopped for the duration of the run and started again on exit; a unit
# that was already down stays down. Unset = no handoff.
FREE_UNIT="${DOGFOOD_FREE_UNIT:-}"
unit_up() { sudo -n systemctl is-active --quiet "$FREE_UNIT" 2>/dev/null; }
UNIT_WAS_UP=0
NIGHTLY_CORPUS=""
cleanup() {
  [ -n "$NIGHTLY_CORPUS" ] && rm -rf "$NIGHTLY_CORPUS"
  if [ "$UNIT_WAS_UP" = 1 ]; then
    sudo -n systemctl start "$FREE_UNIT" 2>/dev/null || true
    echo "[mem-handoff] restarted $FREE_UNIT"
  fi
}
trap cleanup EXIT
if [ -n "$FREE_UNIT" ] && unit_up; then
  UNIT_WAS_UP=1
  timeout 20 sudo -n systemctl stop "$FREE_UNIT" 2>/dev/null || true
  if unit_up; then
    # a busy inference server can ignore SIGTERM mid-generation; SIGKILL works.
    sudo -n systemctl kill -s SIGKILL "$FREE_UNIT" 2>/dev/null || true
    sleep 2
  fi
  echo "[mem-handoff] stopped $FREE_UNIT for the run ($(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)MB available)"
fi

# Memory pre-flight: llama-4b holds ~2.4GiB; the eval loads a Laya
# checkpoint per fixture (transient ~1.7GiB). Refuse to start under
# 2.5GiB available rather than trigger an OOM storm at 03:17.
AVAIL_MB=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
if [ "$AVAIL_MB" -lt "${DOGFOOD_MIN_FREE_MB:-2500}" ]; then
  echo "[mem-guard] ABORT: only ${AVAIL_MB}MB available (need 2500)" >&2
  exit 4
fi

cd "$HERE"
# Nightly corpus scope: janus fixtures only. eval_corpus/external/ (mined
# fixtures) fails on the janus venv's pinned pydantic-core, and
# eval_corpus/external_raw/ holds 891 raw mined fixtures — the corpus rglob
# catches both (2026-09-30 nightly ran ~18h to a contaminated 53-fixture
# row). Copy to a tempdir minus both.
NIGHTLY_CORPUS=$(mktemp -d /tmp/janus-nightly-XXXXXX)
rsync -a --exclude=external/ --exclude=external_raw/ --exclude=finetune.jsonl \
  eval_corpus/ "$NIGHTLY_CORPUS"/
REPORT="$LOGS/$REPORT_PREFIX-$STAMP"
nice -n 19 .venv/bin/python dev/eval.py \
  --corpus "$NIGHTLY_CORPUS" --tier "$TIER" \
  --md "$REPORT.md" --json "$REPORT.json" "$@"
code=$?
# accumulate fine-tuning corpus from the run (cheap, label-rich)
[ "$TIER" != history ] \
  && nice -n 19 .venv/bin/python dev/build_finetune_corpus.py >> "$LOGS/cron.log" 2>&1 || true
exit $code
