#!/usr/bin/env bash
# Prints "reuse <sha>" when an earlier Dev commit with the same git tree as the
# given commit passed the full Dev push run, otherwise "no-reuse <reason>".
# Any error prints no-reuse; the script always exits 0.
set -uo pipefail

lookup() {
  local commit="${1:-}" dev_ref="${DEV_REF:-origin/Dev}" tree candidates candidate runs found
  [ -n "$commit" ] || { echo "no-reuse missing commit argument"; return; }
  tree=$(git rev-parse --verify --quiet "${commit}^{tree}") || { echo "no-reuse unknown commit"; return; }
  candidates=$(git log --format='%H %T' "$dev_ref" 2> /dev/null) || { echo "no-reuse cannot read Dev history"; return; }
  candidates=$(awk -v tree="$tree" '$2 == tree { print $1 }' <<< "$candidates")
  [ -n "$candidates" ] || { echo "no-reuse no Dev commit has the same tree"; return; }
  while IFS= read -r candidate; do
    runs=$(gh api "repos/${GITHUB_REPOSITORY:-}/actions/runs?head_sha=${candidate}&event=push&branch=Dev" 2> /dev/null) \
      || { echo "no-reuse workflow run lookup failed"; return; }
    found=$(jq -r '[.workflow_runs[]? | select(.name == "Dev" and .event == "push" and .status == "completed" and .conclusion == "success")] | length' <<< "$runs" 2> /dev/null) \
      || { echo "no-reuse workflow run result unreadable"; return; }
    case "$found" in
      '' | *[!0-9]*) echo "no-reuse workflow run result unreadable"; return ;;
    esac
    if [ "$found" -gt 0 ]; then
      echo "reuse $candidate"
      return
    fi
  done <<< "$candidates"
  echo "no-reuse no successful full Dev run for the same tree"
}

lookup "${1:-}" || echo "no-reuse internal error"
exit 0
