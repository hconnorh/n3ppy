# shellcheck shell=sh
# repos-sync — clone or fast-forward every repo the agent may work on into its
# workspace. Piped into the container (the workspace is mode 700, uid 1000).
# Idempotent and cheap. The PAT is passed per call, never written to .git/config.
set -eu

test -n "${GITHUB_PAT:-}" || { echo "repos-sync: FAIL GITHUB_PAT unset"; exit 1; }
SELF_REPO="${1:-}"
# The self repo's working branch (WORK_BRANCH): the agent's clone sits on it.
SELF_BRANCH="${2:-dev}"

ROOT="$OPENCLAW_WORKSPACE_DIR/repos"
mkdir -p "$ROOT"

# Keep the clones out of the workspace repo's own commits.
IGNORE="$OPENCLAW_WORKSPACE_DIR/.gitignore"
if ! grep -qxF 'repos/' "$IGNORE" 2>/dev/null; then
  printf '# Cloned by `make repos-sync` -- each is its own repo with its own remote.\nrepos/\n' >> "$IGNORE"
  echo "repos-sync: added repos/ to $(basename "$IGNORE")"
fi

# Every repo the PAT can reach, on any account: its scope is the allowlist.
# One page of 100; the count at the end shows if that ever truncates.
list_repos() {
  curl -sS --max-time 30 \
    -H "Authorization: Bearer $GITHUB_PAT" \
    -H "Accept: application/vnd.github+json" \
    "https://api.github.com/user/repos?per_page=100&affiliation=owner,collaborator,organization_member" \
  | node -e '
      let s = "";
      process.stdin.on("data", d => s += d).on("end", () => {
        let j;
        try { j = JSON.parse(s); } catch { console.error("repos-sync: FAIL unparseable response from GitHub"); process.exit(1); }
        if (!Array.isArray(j)) { console.error("repos-sync: FAIL " + (j.message || "unexpected response")); process.exit(1); }
        // Archived repos are read-only upstream; cloning them just wastes disk.
        j.filter(r => !r.archived).forEach(r => console.log(r.full_name));
      });
    '
}

# Put the self repo on $SELF_BRANCH, unless it holds unmerged work (this runs
# after every deploy and must not yank the agent off a task).
self_branch() {
  [ "$1" = "$SELF_REPO" ] || return 0
  [ -n "$SELF_BRANCH" ] || return 0
  cur=$(git -C "$2" rev-parse --abbrev-ref HEAD)
  [ "$cur" != "$SELF_BRANCH" ] || return 0
  # Safe to switch only if everything on the current branch is already on
  # origin (any branch: a deploy merge commit on the deploy branch counts).
  if [ -z "$(git -C "$2" branch -r --contains HEAD 2>/dev/null)" ]; then
    echo "        keeping $cur (has commits not on origin)"
    return 0
  fi
  if [ -n "$(git -C "$2" status --porcelain)" ]; then
    echo "        keeping $cur (has uncommitted changes)"
    return 0
  fi
  # Never reset an existing $SELF_BRANCH: it may hold unpushed commits.
  if git -C "$2" rev-parse -q --verify "refs/heads/$SELF_BRANCH" >/dev/null; then
    git -C "$2" checkout -q "$SELF_BRANCH" 2>/dev/null \
      && { git -C "$2" merge --ff-only -q "refs/remotes/origin/$SELF_BRANCH" 2>/dev/null || true; }
  else
    git -C "$2" checkout -q -b "$SELF_BRANCH" "refs/remotes/origin/$SELF_BRANCH" 2>/dev/null
  fi
  if [ "$(git -C "$2" rev-parse --abbrev-ref HEAD)" = "$SELF_BRANCH" ]; then
    echo "        -> on $SELF_BRANCH (was $cur)"
  else
    echo "        WARN could not put $1 on $SELF_BRANCH (still $cur)"
  fi
}

# The harness repo is always synced, even if the listing misses it.
{ list_repos; [ -n "$SELF_REPO" ] && echo "$SELF_REPO"; } | sort -u | while read -r full; do
  [ -n "$full" ] || continue
  name="${full##*/}"
  dir="$ROOT/$name"
  auth="https://x-access-token:$GITHUB_PAT@github.com/$full.git"

  if [ -d "$dir/.git" ]; then
    # Keep the commit identity current: GIT_NOREPLY_EMAIL can change after cloning.
    git -C "$dir" config user.name "n3ppy"
    [ -z "${GIT_NOREPLY_EMAIL:-}" ] || git -C "$dir" config user.email "$GIT_NOREPLY_EMAIL"
    # Fetch every head, then fast-forward from the tracking ref. Not `git pull
    # <url>`, which pulls the remote's default branch and can silently do nothing.
    if ! git -C "$dir" fetch -q "$auth" '+refs/heads/*:refs/remotes/origin/*' 2>/dev/null; then
      echo "  SKIP  $full — fetch failed"
      continue
    fi
    br=$(git -C "$dir" rev-parse --abbrev-ref HEAD)
    if ! git -C "$dir" rev-parse --verify -q "refs/remotes/origin/$br" >/dev/null; then
      # A local-only branch: the agent's unpushed work. Nothing to do.
      echo "  keep  $full (local-only branch $br, nothing to pull)"
      self_branch "$full" "$dir" "$auth"
    elif out=$(git -C "$dir" merge --ff-only -q "refs/remotes/origin/$br" 2>&1); then
      echo "  pull  $full ($(git -C "$dir" rev-parse --short HEAD))"
      self_branch "$full" "$dir" "$auth"
    else
      # --ff-only, so a diverged working tree fails loudly instead of being merged.
      echo "  SKIP  $full — $(echo "$out" | tail -1)"
    fi
  elif [ -e "$dir" ]; then
    # Probably an old non-git fixture; reported, not deleted.
    echo "  SKIP  $full — $dir exists but is not a git repo (stale fixture? remove it)"
  else
    git clone -q "$auth" "$dir"
    git -C "$dir" remote set-url origin "https://github.com/$full.git"
    git -C "$dir" config user.name "n3ppy"
    git -C "$dir" config user.email "$GIT_NOREPLY_EMAIL"
    echo "  clone $full"
    self_branch "$full" "$dir" "$auth"
  fi
done

echo "repos-sync: $(ls -1 "$ROOT" | wc -l | tr -d ' ') repo(s) under $ROOT"
