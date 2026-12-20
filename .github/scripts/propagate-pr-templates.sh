#!/usr/bin/env bash
# Propagates PR and Issue template files from Cratis/Workflows to a single
# target repository in the Cratis organization, pushing the commit directly to
# the default branch (no PR).
# Called by .github/workflows/propagate-pr-templates.yml for each matrix job
# (one per target repository).
#
# Expects:
#   GH_TOKEN    - PAT with Contents (r/w).  The PAT owner must be a bypass
#                 actor on the target repository's branch protection ruleset
#                 so that the direct push to the default branch is allowed.
#   TARGET_REPO - target repository name (e.g. Chronicle)

set -euo pipefail

# Extract a SHA from a gh api JSON response.  Returns empty string if:
#   - the response is empty
#   - the jq path does not exist
#   - the value is not a valid 40-char hex SHA
# Usage: sha=$(extract_sha "$response" '.sha')
extract_sha() {
  local response="$1" jq_path="${2:-.sha}"
  local val
  val=$(echo "$response" | jq -r "$jq_path // empty" 2>/dev/null || true)
  # Validate: must look like a git SHA (40 or 64 hex chars)
  if [[ "$val" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; then
    echo "$val"
  fi
}

# Keep branch ref identity separate from the segment-encoded URL path.
branch_path() {
  git check-ref-format "refs/heads/$1" || return 1
  jq -ner --arg branch "$1" '$branch | split("/") | map(@uri) | join("/")'
}

ref_commit() {
  jq -esr --arg ref "refs/heads/$1" '
    select(length == 1) | .[0]
    | select(.ref == $ref and .object.type == "commit") | .object.sha
    | select(type == "string" and (length == 40 or length == 64) and test("^[0-9a-f]+$"))' <<<"$2"
}

source_repo="Cratis/Workflows"
repo="${TARGET_REPO:?TARGET_REPO must be set}"

# Resolve the current trusted default branch after the matrix job gets its lock.
# Neither the triggering event SHA nor the script checkout selects the templates.
resolve_tip() {
  local repository="$1" branch path response
  branch=$(gh api "repos/$repository" --jq '.default_branch | select(type == "string" and length > 0)') || return 1
  path=$(branch_path "$branch") || return 1
  response=$(gh api "repos/$repository/git/ref/heads/$path") || return 1
  tip_sha=$(ref_commit "$branch" "$response") || return 1
  tip_branch="$branch"
  tip_path="$path"
}

if ! resolve_tip "$source_repo"; then
  echo "::error::Could not confirm the source default branch ref."
  exit 1
fi
source_branch="$tip_branch"
source_sha="$tip_sha"
echo "Fetching PR and Issue template files from ${source_repo}..."
if ! source_tree_raw=$(gh api "repos/${source_repo}/git/trees/${source_sha}?recursive=1") ||
  ! template_files=$(jq -ce '
    select(.truncated == false and (.tree | type) == "array") |
    [.tree[] | select(.type == "blob") |
    select(.path | test("^\\.github/(ISSUE_TEMPLATE/|pull_request_template\\.md$)")) |
    {path: .path, sha: .sha}]' <<<"$source_tree_raw"); then
  echo "::error::Could not fetch a complete template tree from ${source_repo}."
  exit 1
fi
if [ "$template_files" = "[]" ]; then
  echo "No template files found in ${source_repo} — nothing to propagate."
  exit 0
fi
echo "✓ Found $(echo "$template_files" | jq 'length') template file(s) in ${source_repo}"

echo "Processing Cratis/${repo}..."
if ! resolve_tip "Cratis/$repo"; then
  echo "::error::Could not confirm the target default branch ref for ${repo}."
  exit 1
fi
default_branch="$tip_branch"
default_branch_path="$tip_path"
head_sha="$tip_sha"

# ----------------------------------------------------------------
# 2. Get the commit's tree SHA and current full tree
# ----------------------------------------------------------------
tree_sha_error=$(mktemp)
_tree_sha_resp=$(gh api "repos/Cratis/${repo}/git/commits/${head_sha}" \
  2>"$tree_sha_error" || true)
tree_sha=$(extract_sha "$_tree_sha_resp" '.tree.sha')
if [ -z "$tree_sha" ]; then
  tree_sha_api_error=$(cat "$tree_sha_error" 2>/dev/null || true)
  echo "::error::Could not get tree SHA for ${repo}"
  [ -n "$tree_sha_api_error" ] && echo "  API error: $tree_sha_api_error"
  rm -f "$tree_sha_error"
  exit 1
fi
rm -f "$tree_sha_error"

subtree_error=$(mktemp)
subtree=$(gh api "repos/Cratis/${repo}/git/trees/${tree_sha}?recursive=1" \
  2>"$subtree_error") && subtree_ok=true || subtree_ok=false
# A very large repository's recursive tree comes back truncated. That is a complete answer to
# "can the tree be read", but not to "what does the tree hold", so each template path is then
# looked up on its own at the commit being rewritten. An unreadable tree still stops the run.
tree_truncated=false
if [ "$subtree_ok" = "true" ] && jq -e '.truncated == true and (.tree | type == "array")' <<<"$subtree" >/dev/null 2>&1; then
  tree_truncated=true
fi
if [ "$tree_truncated" != "true" ] && { [ "$subtree_ok" != "true" ] \
  || ! jq -e '.truncated == false and (.tree | type == "array")' <<<"$subtree" >/dev/null 2>&1; }; then
  subtree_api_error=$(cat "$subtree_error" 2>/dev/null || true)
  echo "::error::Could not get tree for ${repo}"
  [ -n "$subtree_api_error" ] && echo "  API error: $subtree_api_error"
  rm -f "$subtree_error"
  exit 1
fi
rm -f "$subtree_error"

# ----------------------------------------------------------------
# 3. Check whether all template files are already up to date
#    (git blob SHAs are content-addressed across repositories)
# ----------------------------------------------------------------
files_up_to_date=true
while IFS=' ' read -r chk_path chk_sha; do
  [ -z "$chk_path" ] && continue
  if [ "$tree_truncated" = "true" ]; then
    existing_sha=$(gh api "repos/Cratis/${repo}/contents/${chk_path}?ref=${head_sha}" \
      --jq '.sha // empty' 2>/dev/null || true)
  else
    existing_sha=$(echo "$subtree" | jq -r \
      --arg p "$chk_path" \
      '.tree[] | select(.path == $p) | .sha // empty' 2>/dev/null || true)
  fi
  if [ "$existing_sha" != "$chk_sha" ]; then
    files_up_to_date=false
    break
  fi
done <<< "$(echo "$template_files" | jq -r '.[] | .path + " " + .sha' 2>/dev/null || true)"

if [ "$files_up_to_date" = "true" ]; then
  echo "ℹ No changes needed for ${repo} (files already up to date)"
  exit 0
fi

# ----------------------------------------------------------------
# 4. Create blobs in the target repository for each source file
# ----------------------------------------------------------------
new_tree_json=$(jq -n --arg base_tree "$tree_sha" \
  '{"base_tree": $base_tree, "tree": []}')

while IFS=' ' read -r src_path src_sha; do
  [ -z "$src_path" ] && continue

  # Fetch blob content from source repo (returned as base64 by API).
  # NOTE: zero-byte files return {"content":"","encoding":"base64"} — the
  # content field is legitimately empty.  We must check whether the API call
  # itself succeeded (non-empty JSON response), not whether content is empty.
  blob_error=$(mktemp)
  blob_resp=$(gh api "repos/${source_repo}/git/blobs/${src_sha}" \
    2>"$blob_error") && blob_ok=true || blob_ok=false
  blob_api_error=$(cat "$blob_error" 2>/dev/null || true)
  rm -f "$blob_error"

  if [ "$blob_ok" != "true" ] \
    || ! jq -e '(.content | type == "string") and .encoding == "base64"' <<<"$blob_resp" >/dev/null 2>&1; then
    echo "::error::Could not fetch blob for ${src_path} from ${source_repo}"
    [ -n "$blob_api_error" ] && echo "  API error: $blob_api_error"
    exit 1
  fi

  # Extract content; empty string is valid for zero-byte files
  blob_content=$(echo "$blob_resp" | jq -r '.content' 2>/dev/null || true)

  # Strip embedded newlines that the API inserts into base64 output
  clean_b64=$(echo "$blob_content" | tr -d '\n')

  target_blob_error=$(mktemp)
  _target_blob_resp=$(jq -n \
    --arg content "$clean_b64" \
    '{"content": $content, "encoding": "base64"}' | \
    gh api -X POST "repos/Cratis/${repo}/git/blobs" \
    --input - \
    2>"$target_blob_error" || true)
  target_blob_api_error=$(cat "$target_blob_error" 2>/dev/null || true)
  rm -f "$target_blob_error"
  target_blob_sha=$(extract_sha "$_target_blob_resp")

  if [ -z "$target_blob_sha" ]; then
    echo "::error::Could not create blob for ${src_path} in ${repo}"
    [ -n "$target_blob_api_error" ] && echo "  API error: $target_blob_api_error"
    exit 1
  fi
  if [ "$target_blob_sha" != "$src_sha" ]; then
    echo "::error::Blob for ${src_path} in ${repo} (${target_blob_sha}) does not match source ${src_sha}; refusing to write"
    exit 1
  fi

  new_tree_json=$(echo "$new_tree_json" | jq \
    --arg p "$src_path" \
    --arg s "$target_blob_sha" \
    '.tree += [{path: $p, mode: "100644", type: "blob", sha: $s}]')
done <<< "$(echo "$template_files" | jq -r '.[] | .path + " " + .sha' 2>/dev/null || true)"

# ----------------------------------------------------------------
# 5. Create new tree and commit
# ----------------------------------------------------------------
new_tree_error=$(mktemp)
_new_tree_resp=$(echo "$new_tree_json" | \
  gh api -X POST "repos/Cratis/${repo}/git/trees" \
  --input - 2>"$new_tree_error" || true)
new_tree_sha=$(extract_sha "$_new_tree_resp")

if [ -z "$new_tree_sha" ]; then
  new_tree_api_error=$(cat "$new_tree_error" 2>/dev/null || true)
  echo "::error::Could not create tree for ${repo}"
  [ -n "$new_tree_api_error" ] && echo "  API error: $new_tree_api_error"
  rm -f "$new_tree_error"
  exit 1
fi
rm -f "$new_tree_error"

commit_error=$(mktemp)
_commit_resp=$(jq -n \
  --arg msg  "Sync PR and Issue templates from ${source_repo}" \
  --arg tree "$new_tree_sha" \
  --arg parent "$head_sha" \
  '{"message": $msg, "tree": $tree, "parents": [$parent]}' | \
  gh api -X POST "repos/Cratis/${repo}/git/commits" \
  --input - 2>"$commit_error" || true)
new_commit_sha=$(extract_sha "$_commit_resp")

if [ -z "$new_commit_sha" ]; then
  commit_api_error=$(cat "$commit_error" 2>/dev/null || true)
  echo "::error::Could not create commit for ${repo}"
  [ -n "$commit_api_error" ] && echo "  API error: $commit_api_error"
  rm -f "$commit_error"
  exit 1
fi
rm -f "$commit_error"

echo "✓ Created commit ${new_commit_sha} in ${repo}"

# ----------------------------------------------------------------
# 6. Push commit directly to the default branch
#
# A fast-forward (non-force) PATCH updates the ref only if the new
# commit is a descendant of the current HEAD — safe against races.
# The PAT owner must be configured as a bypass actor on the target
# repository's branch protection ruleset for this push to succeed.
# ----------------------------------------------------------------
if ! resolve_tip "Cratis/$repo" || [ "$tip_branch" != "$default_branch" ] || [ "$tip_sha" != "$head_sha" ]; then
  echo "::error::The target branch could not be confirmed at its inspected tip. Start a fresh template propagation run."
  exit 1
fi
if ! resolve_tip "$source_repo" || [ "$tip_branch" != "$source_branch" ] || [ "$tip_sha" != "$source_sha" ]; then
  echo "::error::The template source could not be confirmed at its inspected tip. Start a fresh template propagation run."
  exit 1
fi
if ! push_result=$(gh api -X PATCH "repos/Cratis/${repo}/git/refs/heads/${default_branch_path}" \
  -f sha="$new_commit_sha" -F force=false); then
  echo "::error::The target ref was not updated. Start a fresh template propagation run."
  exit 1
fi
if [ "$(ref_commit "$default_branch" "$push_result")" != "$new_commit_sha" ]; then
  echo "::error::The updated ref did not match the template commit. Inspect the target before rerunning."
  exit 1
fi

echo "✓ Pushed PR and Issue templates directly to ${default_branch} in ${repo}"
