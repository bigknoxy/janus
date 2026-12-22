#!/usr/bin/env bash
# Dogfood check-in: pulls the laptop's latest nightly report and posts a
# one-line status to Pulse (this box) AND Telegram (allowedUserId profile).
# Laptop dogfood turns at 03:17 UTC; this runs ~07:30 UTC on the dev box.
#
# Git safety (#103): ledger sync never checks out, resets, or force-pushes in
# the caller's repository. It builds the commit in an isolated temporary
# worktree/branch and pushes HEAD:refs/heads/ledger-update (fast-forward only),
# leaving the original branch/worktree byte-for-byte untouched on every exit.
set -u

HERE="$(cd "$(dirname "$0")/.." && pwd)"
REPO_ROOT="${JANUS_REPO_ROOT:-$HERE}"
REMOTE_HOST="${JANUS_REMOTE_HOST:-llm-jk}"
REMOTE_ROOT="${JANUS_REMOTE_ROOT:-/home/josh/janus}"
TG_PROFILE="${PI_TELEGRAM_PROFILE:-${JANUS_TG_PROFILE:-${HOME:-/root}/.pi/agent/telegram.json}}"

notify_pulse() {
  curl -s -X POST http://localhost:31337/notify -H 'Content-Type: application/json' \
    -d "$(printf '{"message": "%s"}' "$(printf '%s' "$1" | tr '"' "'")")" >/dev/null 2>&1 || true
}

notify_telegram() {
  [ -f "$TG_PROFILE" ] || return 0
  local token chat
  token=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["profiles"]["default"]["botToken"])' "$TG_PROFILE" 2>/dev/null) || return 0
  chat=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["profiles"]["default"]["allowedUserId"])' "$TG_PROFILE" 2>/dev/null) || return 0
  [ -n "$token" ] && [ -n "$chat" ] || return 0
  curl -s -X POST "https://api.telegram.org/bot${token}/sendMessage" \
    -d chat_id="$chat" --data-urlencode "text=$1" >/dev/null 2>&1 || true
}

notify() { notify_pulse "$1"; notify_telegram "$1"; }

TMP=$(mktemp -d)
LEDGER_WT=""
LEDGER_LOCAL_BRANCH=""
SYNCED_PR_URL=""
cleanup() {
  if [ -n "${LEDGER_WT:-}" ] && [ -d "$LEDGER_WT" ]; then
    git -C "$REPO_ROOT" worktree remove --force "$LEDGER_WT" >/dev/null 2>&1 || rm -rf "$LEDGER_WT"
    git -C "$REPO_ROOT" worktree prune >/dev/null 2>&1 || true
  fi
  if [ -n "${LEDGER_LOCAL_BRANCH:-}" ]; then
    git -C "$REPO_ROOT" branch -D "$LEDGER_LOCAL_BRANCH" >/dev/null 2>&1 || true
  fi
  rm -rf "$TMP"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

LATEST=$(ssh -o ConnectTimeout=10 "$REMOTE_HOST" "ls -t '$REMOTE_ROOT/logs/' 2>/dev/null | grep dogfood | grep '\.md$' | head -1") || LATEST=""
if [ -z "$LATEST" ]; then
  notify "DOGFOOD: no report found on laptop — nightly cron did not fire"
  exit 1
fi
scp -q "$REMOTE_HOST:$REMOTE_ROOT/logs/$LATEST" "$TMP/report.md" || {
  notify "DOGFOOD: report fetch failed ($LATEST)"
  exit 1
}

SUMMARY=$(tail -5 "$TMP/report.md" | tr '\n' ' ' | head -c 400)

# Pull the fine-tune corpus count (laptop-side accumulator)
FT_COUNT=$(ssh -o ConnectTimeout=10 "$REMOTE_HOST" "cat '$REMOTE_ROOT/logs/finetune_count.txt' 2>/dev/null || echo 0" 2>/dev/null)
FT_LINE=""
[ -n "$FT_COUNT" ] && [ "$FT_COUNT" != "0" ] && FT_LINE=" | finetune corpus: $FT_COUNT decisions"

# Sync the ledger in an isolated worktree; never touch the caller's checkout.
sync_ledger() {
  local src="$1"
  SYNCED_PR_URL=""
  if ! git -C "$REPO_ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    echo "notifier: WARN $REPO_ROOT is not a git repo — skipping ledger PR" >&2
    return 0
  fi
  if ! git -C "$REPO_ROOT" fetch -q origin main 2>/dev/null; then
    echo "notifier: WARN could not fetch origin main — skipping ledger PR" >&2
    return 0
  fi
  local base="origin/main"
  if git -C "$REPO_ROOT" fetch -q origin ledger-update 2>/dev/null; then
    base="origin/ledger-update"
  fi

  local wt="$TMP/ledger-worktree"
  local branch="ledger-sync-$$-$(date +%s)"
  rm -rf "$wt"
  if ! git -C "$REPO_ROOT" worktree add -q -b "$branch" "$wt" "$base" >/dev/null 2>&1; then
    echo "notifier: WARN could not create isolated ledger worktree — skipping PR" >&2
    return 0
  fi
  LEDGER_WT="$wt"
  LEDGER_LOCAL_BRANCH="$branch"

  cp "$src" "$wt/eval_ledger.json"
  if ! git -C "$wt" diff --quiet -- eval_ledger.json; then
    git -C "$wt" add eval_ledger.json
    if ! git -C "$wt" -c user.name=janus-bot \
         -c user.email=janus-bot@users.noreply.github.com \
         commit -qm "chore: eval ledger update ($(date -u +%Y-%m-%d))" >/dev/null 2>&1; then
      echo "notifier: WARN ledger commit failed — remote untouched" >&2
      return 0
    fi
    # Never force-push: a rejected push leaves the remote branch untouched.
    if ! git -C "$wt" push -q origin "HEAD:refs/heads/ledger-update" 2>/dev/null; then
      echo "notifier: WARN ledger push rejected (non-fast-forward) — remote untouched" >&2
      return 0
    fi
  fi

  local existing pr_url
  if ! existing=$(cd "$REPO_ROOT" && gh pr list --head ledger-update --json number --jq '.[0].number' 2>/dev/null); then
    echo "notifier: WARN gh pr list failed after ledger branch push — PR not refreshed" >&2
    return 0
  fi
  if [ -z "$existing" ]; then
    if ! pr_url=$(cd "$REPO_ROOT" && gh pr create --title "chore: eval ledger update" --body "Auto: nightly dogfood metrics → eval_ledger.json (Pages Ledger reads this at view time)." --base main --head ledger-update 2>/dev/null | tail -1) || [ -z "$pr_url" ]; then
      echo "notifier: WARN gh pr create failed after ledger branch push — no PR opened" >&2
      return 0
    fi
  else
    if ! pr_url=$(cd "$REPO_ROOT" && gh pr view "$existing" --json url --jq .url 2>/dev/null) || [ -z "$pr_url" ]; then
      echo "notifier: WARN gh pr view failed for ledger PR #$existing" >&2
      return 0
    fi
  fi
  SYNCED_PR_URL="$pr_url"
}

# Ledger PR: if the laptop's eval_ledger.json differs from ours, open/refresh a PR.
LEDGER_PR=""
if scp -q "$REMOTE_HOST:$REMOTE_ROOT/eval_ledger.json" "$TMP/ledger.json" 2>/dev/null; then
  if ! cmp -s "$TMP/ledger.json" "$REPO_ROOT/eval_ledger.json" 2>/dev/null; then
    sync_ledger "$TMP/ledger.json"
    [ -n "$SYNCED_PR_URL" ] && LEDGER_PR=" | ledger PR: $SYNCED_PR_URL"
  fi
else
  echo "notifier: WARN could not fetch remote eval_ledger.json — skipping ledger PR check" >&2
fi

notify "DOGFOOD ($LATEST): $SUMMARY$FT_LINE$LEDGER_PR"
echo "dogfood check-in posted (pulse + telegram)"
