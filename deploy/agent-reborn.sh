#!/bin/sh
# reborn — the agent's side of the deploy loop. Installed into sandbox/deploy/
# by `make reborn-install`; the agent runs:
#
#     sh ~/deploy/reborn pull            switch to dev and rebase it onto origin/dev
#     sh ~/deploy/reborn push            pull, then push dev (never forced)
#     sh ~/deploy/reborn deploy "why"    push, then open (or update) the PR from dev
#                                        into the deploy branch and ask for it in Slack
#     sh ~/deploy/reborn status          what the host deployed last, and how it went
#
# Two branches: dev is the shared working branch (the operator, Claude Code and
# the agent all commit there, and the agent pushes to it freely); the deploy
# branch (n3ppy) is what the server runs. Merging the dev -> n3ppy PR is the
# operator's approval: the host deploys within a minute, and rolls back if the
# new version isn't healthy. The verdict arrives in Slack, and in
# `reborn status` once the agent is back.
#
# Git config never holds the PAT, so a plain `git pull`/`git push` can't
# authenticate; these commands pass it per call.
set -eu

DEPLOY_DIR="${DEPLOY_DIR:-$HOME/deploy}"
REPO="${REPO:-${OPENCLAW_WORKSPACE_DIR:-$HOME/.openclaw/workspace}/repos/__SELF_DIR__}"
# Rendered from the Makefile's WORK_BRANCH and DEPLOY_BRANCH.
WORK="${WORK_BRANCH:-__WORK_BRANCH__}"
BASE="${DEPLOY_BRANCH:-__DEPLOY_BRANCH__}"

die()   { echo "reborn: FAIL $*" >&2; exit 1; }
say()   { echo "reborn: $*"; }
short() { echo "$1" | cut -c1-7; }
g()     { git -C "$REPO" "$@"; }

usage() {
  cat >&2 <<EOF
usage: reborn pull             switch to $WORK and rebase it onto origin/$WORK
       reborn push             pull, then push $WORK (never forced)
       reborn deploy "why"     push, then open or update the PR $WORK -> $BASE, and ask in Slack
       reborn status           the result of the last deploy
EOF
  exit 1
}

# origin's URL with the PAT inline (never saved). Non-GitHub URLs pass through.
auth_url() {
  url="$(g config --get remote.origin.url)"
  case "$url" in
    *github.com*) echo "https://x-access-token:${GITHUB_PAT:-}@github.com/$(echo "$url" | sed -e 's#.*github\.com[:/]##' -e 's#\.git$##').git" ;;
    *)            echo "$url" ;;
  esac
}

# Refresh every remote-tracking ref.
fetch_origin() {
  g fetch -q "$(auth_url)" '+refs/heads/*:refs/remotes/origin/*' 2>/dev/null \
    || die "could not fetch origin — is GITHUB_PAT set and still valid?"
}

# Post to the operator's Slack channel. Best effort.
slack() {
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
        print(f"reborn: WARN slack refused the message: {resp.get('error')}", file=sys.stderr)
except Exception as e:
    print(f"reborn: WARN slack post failed: {e!r}", file=sys.stderr)
PY
}

need_repo() { [ -d "$REPO/.git" ] || die "$REPO is not a git clone — run 'make repos-sync' on the host first"; }

need_no_rebase() {
  if [ -d "$REPO/.git/rebase-merge" ] || [ -d "$REPO/.git/rebase-apply" ]; then
    die "a rebase is in progress in $REPO — resolve the conflicts, 'git add' them, 'git rebase --continue', then run this again"
  fi
}

need_clean() {
  [ -z "$(g status --porcelain)" ] \
    || die "$REPO has uncommitted changes — commit them (or 'git stash') first"
}

# Switch to $WORK and rebase local commits onto origin/$WORK. On a conflict the
# rebase is left in progress for the agent to resolve.
pull() {
  need_repo
  need_no_rebase
  need_clean
  fetch_origin
  g rev-parse -q --verify "refs/remotes/origin/$WORK" >/dev/null || die "origin has no '$WORK' branch"
  if g rev-parse -q --verify "refs/heads/$WORK" >/dev/null; then
    [ "$(g rev-parse --abbrev-ref HEAD)" = "$WORK" ] || g checkout -q "$WORK"
  else
    g checkout -q -b "$WORK" "refs/remotes/origin/$WORK"
  fi
  if ! g rebase -q "refs/remotes/origin/$WORK" >/dev/null 2>&1; then
    echo "reborn: CONFLICT rebasing your $WORK commits onto origin/$WORK. Conflicted files:" >&2
    g diff --name-only --diff-filter=U | sed 's/^/    /' >&2
    die "resolve them, 'git add' them, 'git rebase --continue', then run this again (or 'git rebase --abort' to give up)"
  fi
  ahead="$(g rev-list --count "refs/remotes/origin/$WORK..HEAD")"
  if [ "$ahead" -gt 0 ]; then
    say "$WORK is at $(short "$(g rev-parse HEAD)"): origin's latest plus $ahead commit(s) of yours, not pushed yet"
  else
    say "$WORK is at $(short "$(g rev-parse HEAD)"), current with origin"
  fi
}

# Pull, then push. Never forced: if origin moved between the two, try once more.
push() {
  for _ in 1 2; do
    pull
    if [ "$(g rev-parse HEAD)" = "$(g rev-parse "refs/remotes/origin/$WORK")" ]; then
      say "nothing to push"
      return 0
    fi
    if g push -q "$(auth_url)" "refs/heads/$WORK:refs/heads/$WORK" 2>/dev/null; then
      g update-ref "refs/remotes/origin/$WORK" "$(g rev-parse HEAD)"
      say "pushed $WORK at $(short "$(g rev-parse HEAD)")"
      return 0
    fi
  done
  die "could not push $WORK — origin keeps moving, or GITHUB_PAT can't push. Try again."
}

case "${1:-}" in
  ""|-h|--help) usage ;;

  status)
    [ -f "$DEPLOY_DIR/status.json" ] || { echo "reborn: no deploy has run yet"; exit 0; }
    cat "$DEPLOY_DIR/status.json"
    exit 0 ;;

  pull) pull; exit 0 ;;
  push) push; exit 0 ;;

  deploy) REASON="${2:-}" ;;

  *) usage ;;
esac

# ---------------------------------------------------------------------------
# reborn deploy "why"
# ---------------------------------------------------------------------------
[ -n "$REASON" ] || die "say why: sh ~/deploy/reborn deploy \"what changes and why\" — it goes to the operator"
push

head_sha="$(g rev-parse HEAD)"
base_sha="$(g rev-parse -q --verify "refs/remotes/origin/$BASE")" || die "origin has no '$BASE' branch"
pending="$(g rev-list --count --no-merges "$base_sha..$head_sha")"
[ "$pending" -gt 0 ] || die "$WORK has nothing that $BASE doesn't already have — nothing to deploy"
# What the operator is being asked to deploy, newest first.
commits="$(g log --no-merges --format='• %h %s' "$base_sha..$head_sha" | head -n 15)"
[ "$pending" -le 15 ] || commits="$commits
…and $((pending - 15)) more"

origin_url="$(g config --get remote.origin.url)"
case "$origin_url" in
  *github.com*) ;;
  *)
    say "origin is not GitHub — no PR opened. Ask the operator to merge $WORK into $BASE."
    slack ":inbox_tray: n3ppy wants to deploy \`$WORK\` at \`$(short "$head_sha")\`: $REASON
Merge \`$WORK\` into \`$BASE\` to deploy. $pending commit(s):
$commits"
    exit 0 ;;
esac

# Reuse the open dev -> deploy PR (adding the reason as a comment), or open one.
pr_line="$(ORIGIN="$origin_url" WORK="$WORK" BASE="$BASE" REASON="$REASON" COMMITS="$commits" python3 - <<'PY'
import json, os, re, sys, urllib.error, urllib.request
m = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?/?$", os.environ["ORIGIN"])
if not m:
    sys.exit(f"cannot read owner/repo from origin {os.environ['ORIGIN']}")
owner, name = m.groups()
def call(method, path, body=None):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{owner}/{name}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": "Bearer " + os.environ.get("GITHUB_PAT", ""),
                 "Accept": "application/vnd.github+json", "Content-Type": "application/json",
                 "User-Agent": "n3ppy-reborn"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)
work, base, reason, commits = (os.environ[k] for k in ("WORK", "BASE", "REASON", "COMMITS"))
footer = (f"\n\n---\nRequested by n3ppy through `reborn deploy`. Merging this PR into `{base}` "
          "deploys it: the host rebuilds the stack within a minute, checks health, and rolls back "
          "to the previous commit if it isn't healthy. Use **Create a merge commit**, not squash, "
          f"so `{work}` and `{base}` stay in step.")
try:
    open_prs = call("GET", f"/pulls?state=open&base={base}&head={owner}:{work}")
    if open_prs:
        pr, verb = open_prs[0], "updated"
        call("POST", f"/issues/{pr['number']}/comments",
             {"body": f"**Deploy request:** {reason}\n\nCommits waiting to deploy:\n{commits}"})
    else:
        pr, verb = call("POST", "/pulls", {
            "title": f"deploy: {reason[:60]}{'…' if len(reason) > 60 else ''}",
            "head": work,
            "base": base,
            "body": f"{reason}\n\nCommits waiting to deploy:\n{commits}{footer}",
        }), "opened"
except urllib.error.HTTPError as e:
    sys.exit(f"GitHub refused ({e.code}): {e.read().decode(errors='replace')[:200]}")
except (urllib.error.URLError, OSError) as e:
    sys.exit(f"could not reach GitHub: {e}")
print(pr["number"], verb, pr["html_url"])
PY
)" || die "could not open the pull request — is GITHUB_PAT allowed to open pull requests?"

PR_NUM="${pr_line%% *}"
rest="${pr_line#* }"
VERB="${rest%% *}"
PR_URL="${rest#* }"

slack ":inbox_tray: n3ppy $VERB PR #$PR_NUM to deploy \`$WORK\` at \`$(short "$head_sha")\`: $REASON
$pending commit(s) waiting:
$commits
Review it, and merge it (merge commit) to deploy: $PR_URL"

say "$VERB PR #$PR_NUM ($WORK -> $BASE at $(short "$head_sha")): $PR_URL"
say "the operator has been asked in Slack. Nothing deploys until they merge it."
echo "        When they do, the host rebuilds within a minute and this container is"
echo "        recreated — the verdict lands in Slack, and in 'reborn status' once you are back."
