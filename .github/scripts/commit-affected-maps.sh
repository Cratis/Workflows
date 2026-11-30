#!/usr/bin/env bash
# Copyright (c) Cratis. All rights reserved.
# Licensed under the MIT license. See LICENSE file in the project root for full license information.
#
# Commits the coverage maps a merge-time run wrote, and pushes them to the default branch.
#
# - Nothing changed: nothing is committed.
# - The branch has moved past the commit that was tested by something other than coverage maps: nothing is committed;
#   the newer run updates the maps. Map commits of sibling jobs of the same run are not such a move.
# - The push is rejected because the branch moved meanwhile: fetch, merge, push again. Never rebase, amend or force-push.
# - No `[skip ci]`: the downstream run is the only check that sees the merged result.
# - A map that could not be committed is never fatal. A missing or stale map makes the selector run more tests, not fewer.
#
# Environment:
#   BRANCH        the branch to push to (required)
#   TESTED_SHA    the commit that was tested (required)
#   REMOTE        the remote name (default origin)
#   MAX_ATTEMPTS  how many times to try the push (default 6)
#   RETRY_JITTER  the most seconds, at random, to wait before a retry, so sibling jobs do not collide (default 5)
set -euo pipefail

: "${BRANCH:?BRANCH is required}"
: "${TESTED_SHA:?TESTED_SHA is required}"
maps_path=".cratis/affected/maps"
map_pathspec=":(top,glob)$maps_path/**/*.json"
remote="${REMOTE:-origin}"
max_attempts="${MAX_ATTEMPTS:-6}"
jitter="${RETRY_JITTER:-5}"

git check-ref-format "refs/heads/$BRANCH"
if [[ ! "$TESTED_SHA" =~ ^[0-9a-f]{40}$ ]] || [ "$(git rev-parse HEAD)" != "$TESTED_SHA" ]; then
  echo "::error title=affected-maps::The checkout is not at the tested commit."
  exit 1
fi
cd "$(git rev-parse --show-toplevel)"
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
export GIT_INDEX_FILE="$scratch/index"

git read-tree "$TESTED_SHA"
if [ -d "$maps_path" ] || [ -n "$(git ls-files -- "$map_pathspec")" ]; then
  # An existing folder can contain only untracked, non-map output. Such files are not candidates.
  if [ -n "$(git ls-files --cached --others --exclude-standard -- "$map_pathspec")" ]; then
    git add --all -- "$map_pathspec"
  fi
fi

map_diff_only() {
  git diff --name-only --no-renames -z "$@" > "$scratch/paths" || return 1
  while IFS= read -r -d '' changed; do
    case "$changed" in
      "$maps_path"/*.json) ;;
      *) return 1 ;;
    esac
  done < "$scratch/paths"
}

if ! map_diff_only --cached "$TESTED_SHA"; then
  echo "::error title=affected-maps::The staged changes are not limited to coverage maps."
  exit 1
fi
if [ ! -s "$scratch/paths" ]; then
  echo "Coverage maps are unchanged; nothing to commit."
  exit 0
fi

git fetch --quiet --no-tags "$remote" "$BRANCH"
tip="$(git rev-parse FETCH_HEAD)"
if [ "$tip" != "$TESTED_SHA" ]; then
  # Sibling jobs may have published their maps. Only map changes are allowed before the initial push.
  if ! git merge-base --is-ancestor "$TESTED_SHA" "$tip" || ! map_diff_only "$TESTED_SHA" "$tip"; then
    echo "::notice title=affected-maps::$BRANCH moved past the tested commit ($tip is not $TESTED_SHA); the newer run will update the maps."
    exit 0
  fi
fi

map_commit() {
  git -c user.name="github-actions[bot]" -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
    commit-tree "$@"
}

tree=$(git write-tree)
candidate=$(map_commit "$tree" -p "$TESTED_SHA" -m "Update affected-tests coverage maps" -m "Built from ${TESTED_SHA}.")
if ! map_diff_only "$TESTED_SHA" "$candidate"; then
  echo "::error title=affected-maps::The candidate commit is not limited to coverage maps."
  exit 1
fi

for attempt in $(seq 1 "$max_attempts"); do
  if git push --quiet "$remote" "$candidate:refs/heads/$BRANCH"; then
    echo "Pushed the coverage maps to $BRANCH (attempt $attempt)."
    exit 0
  fi
  [ "$attempt" -lt "$max_attempts" ] || break
  echo "Push rejected on attempt $attempt; merging $remote/$BRANCH and trying again."
  if [ "$jitter" -gt 0 ]; then
    sleep "$(( (RANDOM % jitter) + 1 ))"
  fi
  git fetch --quiet --no-tags "$remote" "$BRANCH"
  tip="$(git rev-parse FETCH_HEAD)"
  if git merge-base --is-ancestor "$tip" "$candidate"; then
    continue
  fi
  if git merge-base --is-ancestor "$candidate" "$tip"; then
    echo "The coverage maps are already on $BRANCH."
    exit 0
  fi
  # Merge in the isolated index; neither the build's index nor its worktree may feed the result.
  base=$(git merge-base "$tip" "$candidate")
  git read-tree --reset "$tip"
  if ! git read-tree -m "$base" "$tip" "$candidate" || ! tree=$(git write-tree); then
    echo "::warning title=affected-maps::Could not merge the coverage maps; the next merge run will update them."
    exit 0
  fi
  merged=$(map_commit "$tree" -p "$tip" -p "$candidate" -m "Merge affected-tests coverage maps")
  if ! map_diff_only "$tip" "$merged"; then
    echo "::error title=affected-maps::The merged candidate is not limited to coverage maps."
    exit 1
  fi
  candidate="$merged"
done

echo "::warning title=affected-maps::Could not push the coverage maps after $max_attempts attempts; the next merge run will update them."
exit 0
