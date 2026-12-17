#!/usr/bin/env bash
# runner — the host's deploy watcher, run every 60 s by n3ppy-reborn.timer.
#
# The deploy branch (DEPLOY_BRANCH, default n3ppy) is the deployed state. Each
# tick fetches it; if it moved past the last commit deployed, the runner deploys
# the new tip with deploy/reborn.sh, which rolls back to the last good commit if
# the new one isn't healthy. Slack hears about each step (the agent can't
# report: its container is recreated mid-deploy).
#
#     runner.sh          one tick, as the timer runs it
#     runner.sh --now    deploy the tip even if it failed before (make reborn)
#     runner.sh --now --accept
#                        ...and skip the REBORN_APPROVER check: you, on the
#                        host, vouch for the tip (make reborn ACCEPT=1)
#
# Host state lives in deploy/.state/ (gitignored, outside the agent's reach):
#   deployed   the commit the stack is running, known healthy
#   failed     a tip that failed or was refused; skipped until the branch moves
#   pending    a tip GitHub has no activity record for yet (REBORN_APPROVER only)
#   warned     a tip Slack was already warned about (GitHub unreachable)
# What the agent sees is sandbox/deploy/status.json and last.log.
#
# The body is one function so bash has parsed the whole file before the deploy
# checks out a new version of it.
set -euo pipefail

# Post to the agent's channel. Best effort: a Slack failure is logged to the
# journal and never changes the deploy result.
notify() {
  [ -n "${SLACK_BOT_TOKEN:-}" ] && [ -n "${SLACK_CHANNEL_ID:-}" ] || return 0
  TEXT="$1" python3 - <<'PY' || true
import json, os, sys, urllib.request
try:
    req = urllib.request.Request(
        "https://slack.com/api/chat.postMessage",
        data=json.dumps({"channel": os.environ["SLACK_CHANNEL_ID"], "text": os.environ["TEXT"]}).encode(),
        headers={"Authorization": "Bearer " + os.environ["SLACK_BOT_TOKEN"],
                 "Content-Type": "application/json; charset=utf-8"})
    resp = json.load(urllib.request.urlopen(req, timeout=15))
    if not resp.get("ok"):
        print(f"runner: WARN slack refused the message: {resp.get('error')}", file=sys.stderr)
except Exception as e:  # missing env, network, DNS, timeout — never fatal
    print(f"runner: WARN slack post failed: {e!r}", file=sys.stderr)
PY
}

# Write sandbox/deploy/status.json — what `reborn status` shows the agent.
write_status() {
  RESULT="$1" BRANCH="$BRANCH" TIP="$tip" RUNNING="$(cat "$STATE/deployed" 2>/dev/null || true)" \
  SUBJECT="${subject:-}" DETAIL="${2:-}" STARTED="${started:-}" FINISHED="$(date -u +%FT%TZ)" \
  LOG="$log" OUT="$DEPLOY_DIR/status.json" python3 - <<'PY'
import json, os
try:
    log = open(os.environ["LOG"], errors="replace").read().splitlines()
except FileNotFoundError:
    log = []
status = {
    "result":      os.environ["RESULT"],
    "branch":      os.environ["BRANCH"],
    # The branch tip this run was about, and what the stack runs afterwards.
    "tip":         os.environ["TIP"],
    "subject":     os.environ["SUBJECT"],
    "running":     os.environ["RUNNING"],
    "detail":      os.environ["DETAIL"],
    "started_at":  os.environ["STARTED"],
    "finished_at": os.environ["FINISHED"],
    # Enough to diagnose without reading the full log.
    "log_tail":    log[-25:],
}
os.makedirs(os.path.dirname(os.environ["OUT"]), exist_ok=True)
tmp = os.environ["OUT"] + ".tmp"
with open(tmp, "w") as f:
    json.dump(status, f, indent=2)
os.replace(tmp, os.environ["OUT"])
PY
  chmod 644 "$DEPLOY_DIR/status.json" "$log" 2>/dev/null || true
}

main() {
  ROOT="$(cd "$(dirname "$0")/.." && pwd)"
  STATE="$ROOT/deploy/.state"
  DEPLOY_DIR="${REBORN_STATUS_DIR:-$ROOT/sandbox/deploy}"
  log="$DEPLOY_DIR/last.log"
  force="" accept=""
  for arg in "$@"; do
    case "$arg" in
      --now)    force=1 ;;
      --accept) force=1; accept=1 ;;
      *)        echo "runner: unknown argument $arg" >&2; exit 2 ;;
    esac
  done

  cd "$ROOT"
  mkdir -p "$STATE" "$DEPLOY_DIR"

  # One run at a time: `make reborn` by hand can overlap a timer tick.
  if command -v flock >/dev/null 2>&1; then
    exec 9>"$STATE/lock"
    flock -n 9 || { echo "runner: another run is in progress"; exit 0; }
  fi

  set -a; . ./.env; set +a
  BRANCH="${DEPLOY_BRANCH:-n3ppy}"
  export DEPLOY_BRANCH="$BRANCH"

  # git with the PAT injected per call, never written to .git/config.
  gitx() {
    if [ -n "${GITHUB_PAT:-}" ]; then
      git -c "url.https://x-access-token:$GITHUB_PAT@github.com/.insteadOf=https://github.com/" "$@"
    else
      git "$@"
    fi
  }

  if ! gitx fetch -q origin "+refs/heads/$BRANCH:refs/remotes/origin/$BRANCH" 2>/dev/null; then
    # Transient (network) or the branch doesn't exist yet. Retry next tick.
    echo "runner: WARN could not fetch origin/$BRANCH — will retry" >&2
    exit 0
  fi
  tip="$(git rev-parse --verify "refs/remotes/origin/$BRANCH^{commit}")"
  short="${tip:0:7}"

  # First run: whatever the host has checked out is taken as what's running.
  if [ ! -s "$STATE/deployed" ]; then
    git rev-parse HEAD >"$STATE/deployed"
    echo "runner: first run — recording $(git rev-parse --short HEAD) as the deployed commit"
  fi
  deployed="$(cat "$STATE/deployed")"

  if [ "$tip" = "$deployed" ]; then
    rm -f "$STATE/pending" "$STATE/warned"
    [ -z "$force" ] || echo "runner: $BRANCH is at $short, which is already deployed — nothing to do"
    exit 0
  fi
  if [ -z "$force" ] && [ "$(cat "$STATE/failed" 2>/dev/null)" = "$tip" ]; then
    exit 0   # already tried; waiting for the branch to move again
  fi
  [ -z "$force" ] || echo "runner: deploying $BRANCH at $short over ${deployed:0:7} — follow it in sandbox/deploy/last.log"

  subject="$(git log -1 --format=%s "$tip")"
  started=""

  # --- optional: only the approver may move the branch ----------------------
  if [ -n "${REBORN_APPROVER:-}" ] && [ -n "$accept" ]; then
    echo "runner: ACCEPT — skipping the $REBORN_APPROVER check for $short"
  elif [ -n "${REBORN_APPROVER:-}" ]; then
    set +e
    verdict="$(python3 deploy/who-moved.py "$BRANCH" "$tip" "$deployed" 2>&1)"
    rc=$?
    set -e

    if [ "$rc" = 10 ]; then
      # GitHub records moves within seconds; give it 10 minutes before refusing.
      p_sha=""; p_at=0
      [ -f "$STATE/pending" ] && read -r p_sha p_at <"$STATE/pending"
      if [ "$p_sha" != "$tip" ]; then
        echo "$tip $(date +%s)" >"$STATE/pending"
        exit 0
      fi
      if [ $(( $(date +%s) - p_at )) -lt 600 ]; then
        exit 0
      fi
      rc=20
    fi
    rm -f "$STATE/pending"

    if [ "$rc" = 1 ] || [ "$rc" = 2 ]; then
      echo "runner: WARN $verdict — will retry" >&2
      if [ "$(cat "$STATE/warned" 2>/dev/null)" != "$tip" ]; then
        echo "$tip" >"$STATE/warned"
        notify ":warning: \`$BRANCH\` moved to \`$short\`, but I can't check who moved it: ${verdict#who-moved: }. Nothing is deployed until I can; retrying every minute."
      fi
      exit 0
    fi
    rm -f "$STATE/warned"

    if [ "$rc" != 0 ]; then
      echo "$tip" >"$STATE/failed"
      echo "$verdict" >"$log"
      write_status refused "${verdict#who-moved: }"
      notify ":no_entry: not deploying \`$BRANCH\` at \`$short\` ($subject): ${verdict#who-moved: }. Only $REBORN_APPROVER's merges and pushes deploy. Nothing was rebuilt or restarted; the stack stays on \`${deployed:0:7}\`. Later merges stay blocked until you either reset \`$BRANCH\` to \`${deployed:0:7}\` (\`git push --force origin ${deployed:0:7}:$BRANCH\`), or, if you've reviewed what's on it, run \`make reborn ACCEPT=1\` on the server."
      exit 0
    fi
  fi

  # --- deploy ----------------------------------------------------------------
  notify ":arrows_counterclockwise: \`$BRANCH\` moved to \`$short\` ($subject) — deploying. n3ppy is offline while the stack is rebuilt and health-checked; the verdict follows here."
  started="$(date -u +%FT%TZ)"

  set +e
  deploy/reborn.sh "$tip" "$deployed" >"$log" 2>&1
  rc=$?
  set -e

  case "$rc" in
    0)
      echo "$tip" >"$STATE/deployed"
      rm -f "$STATE/failed"
      # Move the agent's clone forward so its next branch starts from here.
      # Best effort: a failed sync doesn't fail a healthy deploy.
      if make repos-sync >>"$log" 2>&1; then
        echo "runner: agent clone synced" >>"$log"
      else
        echo "runner: WARN repos-sync failed after a healthy deploy — run 'make repos-sync'" >>"$log"
      fi
      write_status ok
      notify ":white_check_mark: n3ppy is back on \`$short\` ($subject)." ;;
    3)
      echo "$tip" >"$STATE/failed"
      write_status rolled-back "$short failed; rolled back to ${deployed:0:7}"
      notify ":x: \`$short\` ($subject) failed, so I rolled back to \`${deployed:0:7}\`, which is live and healthy. \`$BRANCH\` is now ahead of what's running: revert it or merge a fix, and the next move deploys again.
\`\`\`$(grep -m1 -B6 '^reborn: FAIL' "$log")\`\`\`" ;;
    4)
      echo "$tip" >"$STATE/failed"
      write_status down "$short failed, and the rollback to ${deployed:0:7} failed too"
      notify ":rotating_light: \`$short\` ($subject) failed, and rolling back to \`${deployed:0:7}\` failed too — n3ppy may be down. On the server: \`tail -60 sandbox/deploy/last.log\`, then \`make build up wait\`.
\`\`\`$(tail -n 8 "$log")\`\`\`" ;;
    2)
      echo "$tip" >"$STATE/failed"
      write_status refused "$(grep -m1 'FAIL' "$log" || true)"
      notify ":x: couldn't deploy \`$short\` ($subject) — refused before anything changed; the stack stays on \`${deployed:0:7}\`. Fix it on the server, then \`make reborn\`.
\`\`\`$(tail -n 4 "$log")\`\`\`" ;;
    *)
      echo "$tip" >"$STATE/failed"
      write_status failed "$short failed with no rollback; host left on it"
      notify ":x: \`$short\` ($subject) failed and there was nothing to roll back to — the host is left on it. On the server: \`tail -60 sandbox/deploy/last.log\`.
\`\`\`$(tail -n 8 "$log")\`\`\`" ;;
  esac

  # Only "the stack may be down" is an error for systemd's purposes.
  [ "$rc" != 4 ]
}

main "$@"
