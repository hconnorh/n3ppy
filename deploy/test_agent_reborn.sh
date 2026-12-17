#!/usr/bin/env bash
# test_agent_reborn.sh — the agent's `reborn` command (agent-reborn.sh) against
# a throwaway bare repo, with no network. Two clones share `dev`: the agent's
# and the operator's. Checks that pushes are never forced (nobody's work is
# lost), that concurrent pushes rebase, and that conflicts stop cleanly.
#
#     bash deploy/test_agent_reborn.sh        (or: make test-deploy)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
T="$(mktemp -d)"
trap '[ -n "${KEEP:-}" ] || rm -rf "${T:?}"' EXIT

export GIT_CONFIG_GLOBAL="$T/gitconfig"
git config --global user.name test
git config --global user.email test@example.com
git config --global init.defaultBranch n3ppy
unset SLACK_BOT_TOKEN SLACK_CHANNEL_ID GITHUB_PAT WORK_BRANCH DEPLOY_BRANCH

pass=0
ok()   { pass=$((pass+1)); echo "  ok   $*"; }
fail() { echo "  FAIL $*"; cat "$T/out" 2>/dev/null; exit 1; }
eq()   { [ "$1" = "$2" ] || fail "$3: got '$1', want '$2'"; ok "$3"; }

sed -e 's#__SELF_DIR__#n3ppy#g' -e 's#__WORK_BRANCH__#dev#g' -e 's#__DEPLOY_BRANCH__#n3ppy#g' \
  "$HERE/agent-reborn.sh" >"$T/reborn"

git init -q --bare "$T/origin.git"
git clone -q "$T/origin.git" "$T/seed" 2>/dev/null
( cd "$T/seed" && printf 'a\nb\nc\n' >f.txt && git add f.txt && git commit -qm base \
  && git push -q origin n3ppy && git push -q origin n3ppy:refs/heads/dev )

mkdir -p "$T/ws/repos"
git clone -q "$T/origin.git" "$T/ws/repos/n3ppy"      # the agent's clone (default branch n3ppy)
git clone -q -b dev "$T/origin.git" "$T/op"           # the operator's clone
A="$T/ws/repos/n3ppy"
export REPO="$A" DEPLOY_DIR="$T/deploy"

reborn()  { sh "$T/reborn" "$@" >"$T/out" 2>&1; }
origin()  { git -C "$T/origin.git" rev-parse "$1"; }
acommit() { (cd "$A" && echo "$1" >>"${2:-f.txt}" && git add -A && git commit -qm "$1"); }
ocommit() { (cd "$T/op" && git pull -q --rebase origin dev && echo "$1" >>"${2:-g.txt}" && git add -A && git commit -qm "$1" && git push -q origin dev); }

echo "pull"
reborn pull || fail "pull"
eq "$(git -C "$A" rev-parse --abbrev-ref HEAD)" "dev" "pull puts the agent on dev"

echo "push"
acommit "agent 1"
reborn push || fail "push"
eq "$(origin dev)" "$(git -C "$A" rev-parse HEAD)" "push lands on origin/dev"
reborn push || fail "push with nothing new"
grep -q "nothing to push" "$T/out" || fail "says nothing to push"
ok "says nothing to push"

echo "the operator pushes meanwhile"
ocommit "operator 1"
op_sha="$(origin dev)"
acommit "agent 2"
reborn push || fail "push after the operator moved dev"
git -C "$T/origin.git" merge-base --is-ancestor "$op_sha" dev || fail "operator's commit kept"
ok "the operator's commit is kept (no force push)"
eq "$(git -C "$T/origin.git" log -1 --format=%s dev)" "agent 2" "the agent's commit is rebased on top"

echo "uncommitted changes"
echo dirty >>"$A/f.txt"
reborn push && fail "push with uncommitted changes should fail"
ok "push refuses uncommitted changes"
git -C "$A" checkout -q -- f.txt

echo "a conflict"
(cd "$T/op" && git pull -q --rebase origin dev && sed -i.bak 's/^a$/A-operator/' f.txt && rm -f f.txt.bak \
  && git commit -qam "operator edits line a" && git push -q origin dev)
before="$(origin dev)"
(cd "$A" && sed -i.bak 's/^a$/A-agent/' f.txt && rm -f f.txt.bak && git commit -qam "agent edits line a")
reborn push && fail "conflicting push should fail"
grep -q "CONFLICT" "$T/out" || fail "names the conflict"
ok "a conflict stops the push and says so"
eq "$(origin dev)" "$before" "origin/dev is untouched"
reborn push && fail "push during a rebase should fail"
grep -q "rebase is in progress" "$T/out" || fail "says a rebase is in progress"
ok "refuses to push mid-rebase"
(cd "$A" && printf 'A-both\nb\nc\nagent 1\nagent 2\n' >f.txt && git add f.txt && GIT_EDITOR=true git rebase --continue >/dev/null)
reborn push || fail "push after resolving"
eq "$(git -C "$T/origin.git" log -1 --format=%s dev)" "agent edits line a" "pushes once resolved"

echo "deploy"
reborn deploy && fail "deploy without a reason should fail"
ok "deploy needs a reason"
reborn deploy "ship it" || fail "deploy"
grep -q "merge dev into n3ppy" "$T/out" || fail "non-GitHub origin: asks to merge dev into n3ppy"
ok "non-GitHub origin: asks to merge dev into n3ppy"
git -C "$T/origin.git" update-ref refs/heads/n3ppy "$(origin dev)"   # as if merged
reborn deploy "again" && fail "deploy with nothing new should fail"
grep -q "nothing to deploy" "$T/out" || fail "says nothing to deploy"
ok "says nothing to deploy once n3ppy has it all"

echo "status"
reborn status
grep -q "no deploy has run yet" "$T/out" || fail "status before any deploy"
ok "status before any deploy"

echo ""
echo "test_agent_reborn: $pass passed"
