#!/usr/bin/env bash
# test_runner.sh — deploy/runner.sh end to end, with no network and no Docker.
#
# A throwaway bare repo stands in for GitHub, a host clone runs the real
# runner/reborn/who-moved scripts, and a stub Makefile stands in for the stack:
# `build` fails if the commit has a BROKEN file, `health-gate` fails if it has
# UNHEALTHY. A local HTTP server serves canned repository activity for the
# REBORN_APPROVER check.
#
#     bash deploy/test_runner.sh        (or: make test-deploy)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
T="$(mktemp -d)"
cleanup() { [ -n "${srv:-}" ] && kill "$srv" 2>/dev/null; [ -n "${KEEP:-}" ] || rm -rf "${T:?}"; }
trap cleanup EXIT

export GIT_CONFIG_GLOBAL="$T/gitconfig"
git config --global user.name test
git config --global user.email test@example.com
git config --global init.defaultBranch n3ppy
git config --global advice.detachedHead false

pass=0
ok()   { pass=$((pass+1)); echo "  ok   $*"; }
fail() { echo "  FAIL $*"; cat "$T/runner.out" 2>/dev/null; echo "--- last.log"; cat "$T/status/last.log" 2>/dev/null || true; exit 1; }
eq()   { [ "$1" = "$2" ] || fail "$3: got '$1', want '$2'"; ok "$3"; }

# --- the "GitHub" remote and a developer clone --------------------------------
git init -q --bare "$T/origin.git"
git clone -q "$T/origin.git" "$T/dev" 2>/dev/null
cd "$T/dev"
mkdir -p deploy
cp "$HERE/runner.sh" "$HERE/reborn.sh" "$HERE/who-moved.py" deploy/
printf '.env\ndeploy/.state/\n' >.gitignore
cat >Makefile <<'MK'
build:
	@test -z "$$FAIL_ALL" || { echo "build: FAIL_ALL set"; exit 1; }
	@test ! -f BROKEN || { echo "build: BROKEN present"; exit 1; }
	@echo "build ok"
up:
	@git rev-parse HEAD >>"$$UP_LOG"
wait:
	@echo "all healthy"
health-gate:
	@test ! -f UNHEALTHY || { echo "health-gate: FAIL /health returned 503 (want 200)"; exit 1; }
	@echo "health-gate: OK"
repos-sync:
	@echo "synced"
MK
git add -A && git commit -qm "c1: base" && git push -q origin n3ppy

commit() {  # commit <message> [add <file> | rm <file>]
  cd "$T/dev"
  case "${2:-}" in
    add) echo x >"$3"; git add "$3" ;;
    rm)  git rm -q "$3" ;;
    *)   echo "$1" >>log.txt; git add log.txt ;;
  esac
  git commit -qm "$1" && git push -q origin n3ppy
  git rev-parse HEAD
}

# --- the host -------------------------------------------------------------------
git clone -q "$T/origin.git" "$T/host"
H="$T/host"
: >"$H/.env"
export UP_LOG="$T/up.log" REBORN_STATUS_DIR="$T/status"
: >"$UP_LOG"

run()      { (cd "$H" && deploy/runner.sh "$@") >"$T/runner.out" 2>&1; }
state()    { cat "$H/deploy/.state/$1" 2>/dev/null || echo "-"; }
result()   { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["result"])' "$T/status/status.json"; }
head_sha() { git -C "$H" rev-parse HEAD; }
ups()      { wc -l <"$UP_LOG" | tr -d ' '; }

C1="$(git -C "$T/dev" rev-parse HEAD)"

echo "first run"
run
eq "$(state deployed)" "$C1" "first run records the checked-out commit as deployed"
eq "$(ups)" "0" "first run deploys nothing when the branch is already there"

echo "a good commit"
C2="$(commit c2)"
run
eq "$(state deployed)" "$C2" "deployed"
eq "$(head_sha)" "$C2" "host is on it"
eq "$(git -C "$H" rev-parse --abbrev-ref HEAD)" "n3ppy" "host is on the local deploy branch"
eq "$(result)" "ok" "status ok"
run
eq "$(ups)" "1" "nothing to do on the next tick"

echo "a commit that fails to build"
C3="$(commit c3 add BROKEN)"
run
eq "$(state deployed)" "$C2" "deployed stays the last good commit"
eq "$(state failed)" "$C3" "the bad commit is marked failed"
eq "$(head_sha)" "$C2" "host rolled back"
eq "$(result)" "rolled-back" "status rolled-back"
n="$(ups)"
run
eq "$(ups)" "$n" "a failed commit is not retried every tick"

echo "a fix on top"
C4="$(commit c4 rm BROKEN)"
run
eq "$(state deployed)" "$C4" "the fix deploys"
eq "$(state failed)" "-" "failed is cleared"

echo "a commit that builds but fails the health gate"
C5="$(commit c5 add UNHEALTHY)"
run
eq "$(state deployed)" "$C4" "rolled back after the health gate failed"
eq "$(state failed)" "$C5" "marked failed"
grep -q 'health-gate: FAIL' "$T/status/last.log" || fail "log names the health gate"
ok "log names the health gate"
n="$(ups)"
run --now
[ "$(ups)" -gt "$n" ] || fail "--now retries a failed commit"
ok "--now retries a failed commit"
eq "$(head_sha)" "$C4" "and rolls back again"

echo "a commit whose rollback fails too"
C6="$(commit c6 rm UNHEALTHY)"
set +e; FAIL_ALL=1 run; rc=$?; set -e
[ "$rc" != 0 ] || fail "the runner exits non-zero when the stack may be down"
ok "the runner exits non-zero when the stack may be down"
eq "$(result)" "down" "status down"
eq "$(state deployed)" "$C4" "deployed is unchanged"
run --now
eq "$(state deployed)" "$C6" "make reborn recovers it once builds work"

echo "a dirty tree on the host"
C7="$(commit c7)"
echo hand-edit >"$H/hand-edit.txt"
run
eq "$(result)" "refused" "refused before anything changed"
eq "$(head_sha)" "$C6" "host untouched"
rm "$H/hand-edit.txt"
run --now
eq "$(state deployed)" "$C7" "deploys once it's clean"

echo "REBORN_APPROVER: who moved the branch"
mkdir -p "$T/api/repos/o/r"
port=18555
(cd "$T/api" && exec python3 -m http.server "$port" --bind 127.0.0.1) >/dev/null 2>&1 &
srv=$!
for _ in 1 2 3 4 5 6 7 8 9 10; do
  python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$port/')" 2>/dev/null && break
  sleep 0.3
done
printf 'REBORN_APPROVER=owner\nGITHUB_REPO=o/r\nGITHUB_API=http://127.0.0.1:%s\n' "$port" >"$H/.env"
activity() {  # activity <before> <after> <actor>
  printf '[{"before":"%s","after":"%s","activity_type":"pr_merge","actor":{"login":"%s"}}]' "$1" "$2" "$3" \
    >"$T/api/repos/o/r/activity"
}

C8="$(commit c8)"
activity "$C7" "$C8" "agent-bot"
run
eq "$(result)" "refused" "a move by the bot is refused"
eq "$(head_sha)" "$C7" "nothing deployed"
eq "$(state failed)" "$C8" "and not re-checked every tick"

C9="$(commit c9)"
activity "$C7" "$C8" "agent-bot"   # no record of C9 yet
run
eq "$(state pending | cut -d' ' -f1)" "$C9" "no record yet: pending, not refused"
eq "$(head_sha)" "$C7" "still nothing deployed"

printf '[{"before":"%s","after":"%s","activity_type":"pr_merge","actor":{"login":"Owner"}},
         {"before":"%s","after":"%s","activity_type":"pr_merge","actor":{"login":"agent-bot"}}]' \
  "$C8" "$C9" "$C7" "$C8" >"$T/api/repos/o/r/activity"
run
eq "$(head_sha)" "$C7" "the approver's merge on top of the bot's is still refused"
run
eq "$(head_sha)" "$C7" "and stays refused"
run --now --accept
eq "$(state deployed)" "$C9" "make reborn ACCEPT=1 deploys it anyway"

C10="$(commit c10)"
printf '[{"before":"%s","after":"%s","activity_type":"push","actor":{"login":"owner"}},
         {"before":"%s","after":"%s","activity_type":"force_push","actor":{"login":"owner"}}]' \
  "$C9" "$C10" "$C7" "$C9" >"$T/api/repos/o/r/activity"
run
eq "$(state deployed)" "$C10" "deploys when every move since the last deploy was the approver's"

kill "$srv" 2>/dev/null; wait "$srv" 2>/dev/null || true; srv=""
C11="$(commit c11)"
run
eq "$(head_sha)" "$C10" "GitHub unreachable: nothing deployed"
eq "$(state warned)" "$C11" "warned once"

echo ""
echo "test_runner: $pass passed"
