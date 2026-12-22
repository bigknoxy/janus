#!/usr/bin/env bash
# Hourly watcher: posts a compact status of the live janus runs (rank probe,
# external miner) to Telegram until both are finished, then final message
# and self-removal from cron. Used once 2026-09-27 overnight.
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
LN="${JANUS_REPO_ROOT:-$HERE}"
RANK_LOG="${JANUS_RANK_LOG:-$HOME/janus-check.log}"
REMOTE_HOST="${JANUS_REMOTE_HOST:-llm-jk}"
REMOTE_ROOT="${JANUS_REMOTE_ROOT:-/home/josh/janus}"
TG="${JANUS_TG_PROFILE:-${PI_TELEGRAM_PROFILE:-${HOME:-/root}/.pi/agent/telegram.json}}"

ping_tg() {
  [ -f "$TG" ] || return 1
  token=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["profiles"]["default"]["botToken"])' "$TG" 2>/dev/null) || return 1
  chat=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["profiles"]["default"]["allowedUserId"])' "$TG" 2>/dev/null) || return 1
  [ -n "$token" ] && [ -n "$chat" ] || return 1
  curl -fsS -m 20 -X POST "https://api.telegram.org/bot${token}/sendMessage" \
    --data-urlencode "chat_id=$chat" --data-urlencode "text=$1" >/dev/null 2>&1
}

# SSH/transport failure is unknown ("?"), distinct from a real 0 count.
rank_rows="?"
if out=$(ssh -o ConnectTimeout=15 "$REMOTE_HOST" \
    "if [ -f '$REMOTE_ROOT/logs/fresh-rank2-full.log' ]; then grep -cE '^\\[' '$REMOTE_ROOT/logs/fresh-rank2-full.log' || true; else echo '?'; fi" 2>/dev/null); then
  val=$(printf '%s\n' "$out" | tail -1 | tr -d '[:space:]')
  case "$val" in ''|*[!0-9]*) : ;; *) rank_rows="$val" ;; esac
fi

rank_alive="?"
if out=$(ssh -o ConnectTimeout=15 "$REMOTE_HOST" "pgrep -c -f 'dev/eval.py' || true" 2>/dev/null); then
  val=$(printf '%s\n' "$out" | tail -1 | tr -d '[:space:]')
  case "$val" in ''|*[!0-9]*) : ;; *) rank_alive="$val" ;; esac
fi

miner_alive=$(pgrep -f mine_external.py >/dev/null && echo yes || echo no)
miner_done=$(ls "$LN/eval_corpus/external" 2>/dev/null | wc -l | tr -d '[:space:]')

msg="🕐 janus watcher
rank-run rows: ${rank_rows}/23 (proc alive: ${rank_alive})
JB-1 external fixtures: ${miner_done} (miner running: ${miner_alive})"

if [ "$rank_rows" != "?" ] && [ "$rank_alive" != "?" ] \
   && { [ "$rank_rows" = "23" ] || [ "$rank_alive" = "0" ]; }; then
  if [ "$miner_alive" = "no" ]; then
    if ping_tg "✅ both janus runs complete.
rank-run rows: ${rank_rows}/23 · external fixtures: ${miner_done}
details: $REMOTE_ROOT/logs/fresh-rank2-full.md (laptop), eval_corpus/external (dev)
WATCHER DONE."; then
      if crontab -l 2>/dev/null | grep -v hourly_watch.sh | crontab -; then
        exit 0
      fi
      echo "hourly_watch: WARN could not remove cron entry" >&2
      exit 1
    fi
    echo "hourly_watch: WARN completion notification failed; keeping cron entry" >&2
    exit 1
  fi
fi
ping_tg "$msg"

# NOTE: the row count here counts mode-lines (3x fixtures: full/no-gate/no-repair);
# read eval_ledger.json runs for the real count (2026-09-28 lesson).
