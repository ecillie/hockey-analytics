#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
repo_root=$(pwd)
reuse_scratch=$(mktemp -d)
trap 'rm -rf "$reuse_scratch"' EXIT
bash -n scripts/find-reusable-ci.sh

# gh stub: serves $TEST_RUNS_DIR/<sha>.json for the head_sha in the request.
cat > "$reuse_scratch/gh" <<'STUB'
#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> "$TEST_CALLS"
if [ "$TEST_API_FAILURE" = true ]; then exit 17; fi
sha=${2#*head_sha=}
sha=${sha%%&*}
if [ -f "$TEST_RUNS_DIR/$sha.json" ]; then
  cat "$TEST_RUNS_DIR/$sha.json"
else
  printf '{"workflow_runs":[]}\n'
fi
STUB
chmod +x "$reuse_scratch/gh"
mkdir "$reuse_scratch/runs"

git_in() { git -C "$reuse_scratch/repo" -c user.name=t -c user.email=t@example.com "$@"; }

run_json() { # name event status conclusion
  printf '{"workflow_runs":[{"name":"%s","event":"%s","status":"%s","conclusion":%s}]}\n' "$1" "$2" "$3" "$4"
}

new_repo() {
  rm -rf "$reuse_scratch/repo"
  rm -f "$reuse_scratch"/runs/*
  git init -q -b Dev "$reuse_scratch/repo"
  echo base > "$reuse_scratch/repo/a.txt"
  git_in add a.txt
  git_in commit -q -m base
  git_in checkout -q -b feature
  echo feature > "$reuse_scratch/repo/b.txt"
  git_in add b.txt
  git_in commit -q -m feature
  git_in checkout -q Dev
}

api_failure=false
check() { # name sha expected-prefix
  local name="$1" sha="$2" expected="$3" output
  : > "$reuse_scratch/calls"
  output=$(cd "$reuse_scratch/repo" && env PATH="$reuse_scratch:$PATH" GITHUB_REPOSITORY=ecillie/hockey-analytics \
    DEV_REF=Dev TEST_CALLS="$reuse_scratch/calls" TEST_RUNS_DIR="$reuse_scratch/runs" \
    TEST_API_FAILURE="$api_failure" bash "$repo_root/scripts/find-reusable-ci.sh" "$sha")
  if [ "$(printf '%s\n' "$output" | wc -l | tr -d ' ')" -ne 1 ] || [[ "$output" != "$expected"* ]]; then
    echo "FAIL $name: expected '$expected...', got '$output'" >&2
    exit 1
  fi
  printf 'PASS %s\n' "$name"
}

# Dev tip with the feature tree; its full push run passed.
dev_commit_with_feature() { # style
  case "$1" in
    merge) git_in merge -q --no-ff -m merge feature > /dev/null ;;
    squash) git_in merge -q --squash feature > /dev/null && git_in commit -q -m squash > /dev/null ;;
    ff) git_in merge -q --ff-only feature > /dev/null ;;
  esac
  git_in rev-parse HEAD
}

promoted_commit() { # makes a release-style merge commit with the same tree
  git_in checkout -q -b release
  git_in commit -q --allow-empty -m 'release bump'
  git_in merge -q --no-ff -m 'promote' Dev -X theirs
  git_in rev-parse HEAD
}

for style in merge squash ff; do
  new_repo
  dev_sha=$(dev_commit_with_feature "$style")
  run_json Dev push completed '"success"' > "$reuse_scratch/runs/$dev_sha.json"
  case "$style" in
    ff) later=$dev_sha ;;
    *) later=$(git_in commit-tree "$dev_sha^{tree}" -p "$dev_sha" -m same-tree) ;;
  esac
  check "reuse-$style-same-tree" "$later" "reuse $dev_sha"
done

new_repo
dev_sha=$(dev_commit_with_feature merge)
run_json Dev push completed '"success"' > "$reuse_scratch/runs/$dev_sha.json"
release_sha=$(promoted_commit)
check reuse-promotion-merge-commit "$release_sha" "reuse $dev_sha"

new_repo
dev_sha=$(dev_commit_with_feature merge)
same_tree_sha=$(git_in commit-tree "$(git_in rev-parse feature^{tree})" -m x)
echo different > "$reuse_scratch/repo/c.txt"
git_in add c.txt
git_in commit -q -m different
different_sha=$(git_in rev-parse HEAD)
check no-reuse-no-matching-tree "$different_sha" 'no-reuse'

run_json Dev push completed '"failure"' > "$reuse_scratch/runs/$dev_sha.json"
check no-reuse-failed-run "$same_tree_sha" 'no-reuse'
run_json Dev push in_progress null > "$reuse_scratch/runs/$dev_sha.json"
check no-reuse-pending-run "$same_tree_sha" 'no-reuse'
rm "$reuse_scratch/runs/$dev_sha.json"
check no-reuse-missing-run "$same_tree_sha" 'no-reuse'
run_json Dev pull_request completed '"success"' > "$reuse_scratch/runs/$dev_sha.json"
check no-reuse-pull-request-run "$same_tree_sha" 'no-reuse'
run_json 'Dev Selective' push completed '"success"' > "$reuse_scratch/runs/$dev_sha.json"
check no-reuse-other-workflow "$same_tree_sha" 'no-reuse'
printf 'not json\n' > "$reuse_scratch/runs/$dev_sha.json"
check no-reuse-unreadable-result "$same_tree_sha" 'no-reuse'
run_json Dev push completed '"success"' > "$reuse_scratch/runs/$dev_sha.json"
api_failure=true
check no-reuse-api-failure "$same_tree_sha" 'no-reuse'
api_failure=false
check reuse-after-recovery "$same_tree_sha" "reuse $dev_sha"
