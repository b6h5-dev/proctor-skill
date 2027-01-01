#!/bin/bash
#
# Write a proctor quiz-pass marker.
#
# Usage: proctor-write-marker.sh <marker-name> [repo-path] [commit [target-branch]]
# Example: proctor-write-marker.sh push-main
#          proctor-write-marker.sh push-main /Users/me/source/my-project
#          proctor-write-marker.sh merge-feature--foo-into-main /path/to/repo feature/foo main
#
# The hook's block message contains the exact command to run after a pass.
#
# repo-path defaults to the current directory and commit to HEAD. Merge markers
# need both the incoming commit (or branch) and the target branch.
#
# Push and periodic markers also update the branch's checkpoint, so that the
# next quiz only covers changes made after this one.
#
# Markers are scoped per-repo using a hash of the repo root path,
# so push-main in repo A won't collide with push-main in repo B.

set -euo pipefail

MARKER_BASE="${PROCTOR_MARKER_DIR:-$HOME/.proctor/markers}"
PROTECTED="${PROCTOR_PROTECTED_BRANCHES:-main,master,develop,release/*}"

MARKER_NAME="${1:-}"
if [ -z "$MARKER_NAME" ]; then
  echo "Usage: proctor-write-marker.sh <marker-name> [repo-path] [commit [target-branch]]" >&2
  exit 1
fi

REPO_PATH="${2:-}"
REF="${3:-HEAD}"
TARGET="${4:-}"
case "$MARKER_NAME" in
  merge-*)
    if [ -z "${3:-}" ] || [ -z "$TARGET" ]; then
      echo "Merge markers need the incoming ref and target branch:" >&2
      echo "  proctor-write-marker.sh $MARKER_NAME <repo-path> <incoming-ref> <target-branch>" >&2
      exit 1
    fi
    ;;
esac

if [ -n "$REPO_PATH" ] && [ -d "$REPO_PATH" ]; then
  cd "$REPO_PATH"
fi

REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null || echo "unknown")
REPO_ID=$(printf '%s' "$REPO_ROOT" | shasum -a 256 | cut -c1-12)
MARKER_DIR="$MARKER_BASE/$REPO_ID"
mkdir -p "$MARKER_DIR"

# Find where a commit's unpublished work starts: the closest point it shares
# with the remote copies of the protected branches, or with the local ones if
# there are no remote ones. Keep in sync with proctor.sh.
review_base() {
  local pattern tips
  local locals=() remotes=('refs/remotes/*/HEAD')
  IFS=',' read -ra PATTERNS <<< "develop,main,master,$PROTECTED"
  for pattern in "${PATTERNS[@]}"; do
    pattern="${pattern//[[:space:]]/}"
    [ -n "$pattern" ] || continue
    locals+=("refs/heads/$pattern")
    remotes+=("refs/remotes/*/$pattern")
  done
  tips=$(git for-each-ref --format='%(objectname)' "${remotes[@]}" | sort -u)
  [ -n "$tips" ] || tips=$(git for-each-ref --format='%(objectname)' "${locals[@]}" | sort -u)
  # shellcheck disable=SC2086 # one argument per tip
  [ -z "$tips" ] || git merge-base "$1" $tips 2>/dev/null || true
}

# Hash what changed between two commits, ignoring line numbers and blob ids.
# Keep in sync with proctor.sh.
diff_hash() {
  git diff --no-ext-diff --no-textconv --no-color --binary "$1" "$2" \
    | LC_ALL=C sed -e '/^index /d' -e 's/^@@ -[0-9,]* +[0-9,]* @@.*/@@/' \
    | git hash-object --stdin
}

if ! COMMIT=$(git rev-parse -q --verify "${REF}^{commit}"); then
  echo "Cannot resolve '$REF' to a commit" >&2
  exit 1
fi

if [ -n "$TARGET" ]; then
  TARGET_COMMIT=$(git rev-parse -q --verify "refs/heads/$TARGET^{commit}" || git rev-parse -q --verify "refs/remotes/origin/$TARGET^{commit}" || echo "")
  BASE=""
  if [ -n "$TARGET_COMMIT" ]; then
    BASE=$(git merge-base "$TARGET_COMMIT" "$COMMIT" || echo "")
  fi
else
  BASE=$(review_base "$COMMIT")
fi

# No diff hash when the commit is on the base branch itself: the diff is empty
# by definition, so only the commit can be compared.
DIFF_HASH=""
if [ -n "$BASE" ] && [ "$BASE" != "$COMMIT" ]; then
  DIFF_HASH=$(diff_hash "$BASE" "$COMMIT")
fi

# Line 3 is where the quizzed changes start, so that a merge can leave them out
printf '%s\n%s\n%s\n' "$COMMIT" "$DIFF_HASH" "$BASE" > "$MARKER_DIR/$MARKER_NAME"
case "$MARKER_NAME" in
  push-*|periodic-*)
    cp "$MARKER_DIR/$MARKER_NAME" "$MARKER_DIR/checkpoint-${MARKER_NAME#*-}"
    ;;
esac
