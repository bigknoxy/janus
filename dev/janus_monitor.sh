#!/usr/bin/env bash
# janus event monitor — quiet by default (2026-09-29, after the hourly
# watcher was shut off for noise). Cron checks every 20 min; pings Telegram
# ONLY on real events:
#   1. JB-1 sweep transition (miner exit → the yield report, once)
#   2. zero-yield miner exit (a finding, not silence)
#   3. eval process death mid-run (no completed md)
#   4. ledger-PR staleness (laptop ledger ≠ the COMMITTED main ledger —
#      ping ONCE per episode; the old working-tree comparison fired through
#      every rebase — the 2026-10-01 ping storm, one ping per 20-min sweep
#      while a branch's stale ledger sat in the tree)
#   5. repo parked off main → AUTO-FIX (atomic rescue) + ping
# The ledger-PR and eval-death watches stay armed permanently; the sweep
# transition fires once.
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
REPO_ROOT="${JANUS_REPO_ROOT:-$HERE}"
REMOTE_HOST="${JANUS_REMOTE_HOST:-llm-jk}"
REMOTE_ROOT="${JANUS_REMOTE_ROOT:-/home/josh/janus}"
LOGS_DIR="${JANUS_LOGS_DIR:-$REPO_ROOT/logs}"
mkdir -p "$LOGS_DIR" 2>/dev/null || true
STATE="${JANUS_MONITOR_STATE:-$LOGS_DIR/monitor-state.json}"
touch "$STATE" 2>/dev/null || STATE="${TMPDIR:-/tmp}/janus-monitor-state.json"
touch "$STATE" 2>/dev/null || true
TG="${JANUS_TG_PROFILE:-${PI_TELEGRAM_PROFILE:-${HOME:-/root}/.pi/agent/telegram.json}}"

tg() {
  [ -f "$TG" ] || return 0
  token=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["profiles"]["default"]["botToken"])' "$TG" 2>/dev/null) || return 0
  chat=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["profiles"]["default"]["allowedUserId"])' "$TG" 2>/dev/null)
  [ -n "$token" ] && [ -n "$chat" ] || return 1
  curl -fsS -m 20 -X POST "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=$chat" --data-urlencode "text=$1" >/dev/null 2>&1
}

stget() { python3 -c "import json;print(json.load(open('$STATE')).get('$1',''))" 2>/dev/null; }
stset() { python3 - "$STATE" "$1" "$2" <<'PYEOF'
import json, sys
p, k, v = sys.argv[1], sys.argv[2], sys.argv[3]
d = {}
try: d = json.load(open(p))
except Exception: pass
d[k] = v
open(p, "w").write(json.dumps(d))
PYEOF
}

# --- 1+2: miner lifecycle ---
miner_now=$(pgrep -f "dev/mine_external" | head -1 | wc -l | tr -d '[:space:]')
fixtures=$(ls "$REPO_ROOT/eval_corpus/external" 2>/dev/null | wc -l | tr -d '[:space:]')
miner_was=$(stget miner_alive)
miner_alert_ok=1
if [ "$miner_was" = "1" ] && [ "$miner_now" = "0" ]; then
  if [ "$fixtures" = "0" ]; then
    tg "⚠️ janus: JB-1 miner exited with 0 external fixtures — a finding, not silence. Check /tmp/jb1-*.log" || miner_alert_ok=0
  else
    tg "⛏️ janus: JB-1 sweep closed — $fixtures external fixture(s) in eval_corpus/external.
Next: curation (dedupe by test function to the ISC bar) → laptop eval → the claim verdict." || miner_alert_ok=0
  fi
fi
[ "$miner_alert_ok" = "1" ] && stset miner_alive "$miner_now"

# --- 3: eval death mid-run ---
# SSH/transport read failure is UNKNOWN, not process absence: never alert on
# it and never overwrite the last known state with 0.
eval_alive=""
if eval_out=$(ssh -o ConnectTimeout=15 "$REMOTE_HOST" "pgrep -f 'dev/eval.py' | wc -l" 2>/dev/null); then
  eval_alive=$(printf '%s\n' "$eval_out" | tail -1 | tr -d '[:space:]')
  case "$eval_alive" in
    ''|*[!0-9]*) eval_alive="" ;;
  esac
fi
eval_was=$(stget eval_alive)
eval_state_update=1
if [ "$eval_was" = "1" ] && [ "$eval_alive" = "0" ]; then
  if done_out=$(ssh -o ConnectTimeout=15 "$REMOTE_HOST" "ls '$REMOTE_ROOT/logs/fresh-rank2-full.md' 2>/dev/null | wc -l" 2>/dev/null); then
    done_md=$(printf '%s\n' "$done_out" | tail -1 | tr -d '[:space:]')
    case "$done_md" in
      ''|*[!0-9]*) eval_state_update=0 ;;
      0) tg "⚠️ janus: laptop eval process died mid-run (no completed summary). Check $REMOTE_ROOT/logs/" || eval_state_update=0 ;;
    esac
  else
    # Summary read unknown: keep last known state so the 1->0 transition retries.
    eval_state_update=0
  fi
fi
[ -n "$eval_alive" ] && [ "$eval_state_update" = "1" ] && stset eval_alive "$eval_alive"

# --- 4: ledger-PR staleness ---
# Compare against the COMMITTED main ledger, never the working tree: branch
# operations leave stale/conflicted ledgers in the tree and the monitor
# fired through them every sweep (2026-10-01 ping storm). Gated on state:
# ping once per episode; a resolved episode re-arms.
lap=$(mktemp)
# The laptop's COMMITTED ledger, never the working tree (the scp of the
# tree file was the 2026-10-08 false alarm: the working tree holds an
# eval row the moment a run finishes — same class as the 2026-10-01
# branch ping-pong; the comment already said this, the code didn't).
if ssh -o ConnectTimeout=15 "$REMOTE_HOST" "git -C '$REMOTE_ROOT' show main:eval_ledger.json" > "$lap" 2>/dev/null && [ -s "$lap" ]; then
  # Only compare/clear when the local forge/main read also succeeded; a
  # failed local read is unknown, not evidence that the ledger is in sync.
  if git -C "$REPO_ROOT" show main:eval_ledger.json > "$lap.repo" 2>/dev/null && [ -s "$lap.repo" ]; then
    if ! cmp -s "$lap" "$lap.repo"; then
      if [ "$(stget ledger_stale)" != "1" ]; then
        if tg "⏳ janus: laptop ledger differs from the repo's committed ledger — an eval row may be unsynced."; then
          stset ledger_stale 1
        fi
      fi
    else
      [ "$(stget ledger_stale)" = "1" ] && stset ledger_stale 0
    fi
  fi
fi
rm -f "$lap" "$lap.repo" 2>/dev/null

# --- 4b: laptop git frozen (rsync excludes .git) → auto-fix ---
# The rsync syncs code but not .git, so the laptop's main drifts to
# whatever commit it was cloned at while its working tree stays current
# — the committed ledger then never advances and every diff-based check
# reads a stale baseline (2026-10-08: laptop main at the #67 era).
rescue_out=$(ssh -o ConnectTimeout=15 "$REMOTE_HOST" "printf 'SSH_OK\n'; git -C '$REMOTE_ROOT' fetch -q origin && git -C '$REMOTE_ROOT' merge --ff-only -q origin/main" 2>/dev/null)
rescue_rc=$?
if printf '%s\n' "$rescue_out" | grep -qx 'SSH_OK'; then
  if [ "$rescue_rc" -ne 0 ]; then
    if [ "$(stget laptop_git_frozen)" != "1" ]; then
      if tg "🔧 janus: laptop git rescue failed — working tree and committed state may disagree."; then
        stset laptop_git_frozen 1
      fi
    fi
  else
    [ "$(stget laptop_git_frozen)" = "1" ] && stset laptop_git_frozen 0
  fi
else
  : # SSH/transport failure: unknown, do not raise a false rescue alert
fi

# --- 5: repo parked off main → auto-fix ---
branch=$(git -C "$REPO_ROOT" branch --show-current 2>/dev/null)
if [ -n "$branch" ] && [ "$branch" != "main" ] && [ "$branch" != "ledger-update" ]; then
  # untracked files (??) survive the rescue — only modified TRACKED files
  # are work at risk (the 188-fixture false alarm was untracked output)
  if git -C "$REPO_ROOT" status --porcelain 2>/dev/null | grep -vE "^\?\?" | grep -q .; then
    tg "🔧 janus: dev repo parked on '$branch' WITH uncommitted changes — needs a human look (rescue would risk losing work)."
  else
    if git -C "$REPO_ROOT" fetch -q origin \
        && git -C "$REPO_ROOT" checkout -q main \
        && git -C "$REPO_ROOT" reset --hard -q origin/main; then
      tg "🔧 janus: dev repo was parked on '$branch' — auto-returned to main (atomic rescue)."
      [ "$(stget local_rescue_failed)" = "1" ] && stset local_rescue_failed 0
    else
      echo "janus_monitor: WARN could not auto-return $REPO_ROOT from '$branch' to main" >&2
      if [ "$(stget local_rescue_failed)" != "1" ]; then
        if tg "🔧 janus: could not auto-return dev repo from '$branch' to main — needs a human look."; then
          stset local_rescue_failed 1
        fi
      fi
    fi
  fi
else
  if [ "$(stget local_rescue_failed)" = "1" ]; then
    stset local_rescue_failed 0
  fi
fi
