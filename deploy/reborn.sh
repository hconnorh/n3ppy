#!/usr/bin/env bash
# reborn — deploy one commit of the deploy branch, and roll back if it isn't
# healthy. Called by deploy/runner.sh; not meant to be run by hand (use
# `make reborn`, which goes through the runner and its bookkeeping).
#
#     reborn.sh <sha> [<rollback-sha>]
#
# Order: checkout -> build -> up -> wait -> health gate. On any failure, and if
# a rollback commit is given, it checks that out and runs the same steps.
#
# Exit codes (the runner turns them into Slack messages):
#   0  <sha> is live and healthy
#   2  refused before anything changed (dirty tree, unknown commit)
#   3  <sha> failed; rolled back, and <rollback-sha> is live and healthy
#   4  <sha> failed; the rollback failed too — the stack may be down
#   5  <sha> failed; no rollback commit given — host left on <sha>
set -euo pipefail

# Re-run from a copy outside the work tree: the checkout below may replace this
# file, and bash reads scripts lazily.
if [ "${REBORN_REEXEC:-}" != "1" ]; then
  REBORN_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
  copy="$(mktemp "${TMPDIR:-/tmp}/reborn.XXXXXX")"
  cp "$0" "$copy"
  chmod +x "$copy"
  export REBORN_REEXEC=1 REBORN_ROOT
  exec "$copy" "$@"
fi
trap 'rm -f "$0"' EXIT

cd "$REBORN_ROOT"
DEPLOY_BRANCH="${DEPLOY_BRANCH:-n3ppy}"

say() { echo "reborn: $*"; }

SHA_IN="${1:-}"
ROLLBACK_IN="${2:-}"
[ -n "$SHA_IN" ] || { say "FAIL usage: reborn.sh <sha> [<rollback-sha>]"; exit 2; }

SHA="$(git rev-parse --verify -q "$SHA_IN^{commit}")" \
  || { say "FAIL $SHA_IN is not a commit in this clone — was it fetched?"; exit 2; }
ROLLBACK=""
if [ -n "$ROLLBACK_IN" ]; then
  ROLLBACK="$(git rev-parse --verify -q "$ROLLBACK_IN^{commit}")" \
    || say "WARN rollback commit $ROLLBACK_IN is not in this clone — no rollback possible"
fi

# A dirty tree means hand edits on the server; don't deploy over them.
[ -z "$(git status --porcelain)" ] \
  || { say "FAIL working tree at $REBORN_ROOT is dirty — commit, stash or clean it, then run: make reborn"; exit 2; }

short() { git rev-parse --short "$1"; }

# Put the host on <commit> and bring the stack up on it. Prints the failing
# stage and returns 1 on failure. The local deploy branch always names what
# the host is running, so `git status` shows how far origin is ahead.
bring_up() {
  local sha="$1" stage
  git checkout -q -B "$DEPLOY_BRANCH" "$sha" || { say "FAIL checkout of $(short "$sha") failed"; return 1; }
  for stage in build up wait health-gate; do
    if ! make "$stage"; then
      say "FAIL 'make $stage' failed on $(short "$sha")"
      return 1
    fi
  done
}

say "deploying $(short "$SHA") ($(git log -1 --format=%s "$SHA"))${ROLLBACK:+ over $(short "$ROLLBACK")}"
if bring_up "$SHA"; then
  say "OK $(short "$SHA") is live and healthy"
  exit 0
fi

if [ -z "$ROLLBACK" ] || [ "$ROLLBACK" = "$SHA" ]; then
  say "FAIL no rollback commit — host left on $(short "$SHA")"
  exit 5
fi

echo ""
say "rolling back to $(short "$ROLLBACK")"
if bring_up "$ROLLBACK"; then
  say "ROLLED BACK $(short "$ROLLBACK") is live and healthy; $(short "$SHA") is not deployed"
  exit 3
fi

say "FAIL the rollback to $(short "$ROLLBACK") failed too — the stack may be down"
exit 4
