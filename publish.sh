#!/bin/bash
#
# Release proctor-skill: npm, git tag, GitHub release and Slack message.
#
# Usage:
#   bash publish.sh 0.0.3    # bump to 0.0.3 and release it
#   bash publish.sh          # release the version in package.json
#
# Before running it, add the release notes to CHANGELOG.md under "## 0.0.3" and
# push main. Only the version bump is pushed from here, so that everything else
# has been through proctor's quiz.
#
# npm comes first because it is the step that can't be undone: if it fails,
# nothing has been made public. If a later step fails, run the same command
# again and it carries on from there.
#
# The result is announced in Slack (see notify_slack.sh).

set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
# shellcheck source=notify_slack.sh
source ./notify_slack.sh

fail() {
  echo "Error: $1" >&2
  exit 1
}

# Print a version's section of CHANGELOG.md, without its heading
release_notes() {
  awk -v version="$1" '/^## / {found = ($2 == version); next} found' CHANGELOG.md
}

CURRENT=$(node -p "require('./package.json').version")
VERSION="${1:-$CURRENT}"

# Check everything that could stop the release before changing anything

[[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "'$VERSION' is not a version like 0.0.3"
[ -z "$(git status --porcelain)" ] || fail "working tree is not clean. Commit or stash changes first."
[ "$(git branch --show-current)" = main ] || fail "releases are made from main"
NOTES=$(release_notes "$VERSION")
[ -n "${NOTES//[[:space:]]/}" ] || fail "no notes for $VERSION. Add them to CHANGELOG.md under '## $VERSION'."
gh auth status >/dev/null 2>&1 || fail "not logged in to GitHub. Run: gh auth login"

git fetch -q --tags origin
git merge-base --is-ancestor origin/main HEAD || fail "main is behind origin/main. Pull first."
if git log --format=%s origin/main..HEAD | grep -vFx "Bump version to $VERSION" >/dev/null \
  || git diff --name-only origin/main HEAD | grep -vFx package.json >/dev/null; then
  fail "main has commits that aren't on GitHub. Push main first."
fi

# The tag is created once npm has accepted the version, so a tag on this commit
# means an earlier run got that far
TAGGED=$(git rev-parse -q --verify "refs/tags/$VERSION^{commit}" || true)
if [ -n "$TAGGED" ] && [ "$TAGGED" != "$(git rev-parse HEAD)" ]; then
  fail "$VERSION was already released from another commit. Pass a new version."
fi

if [ -n "$TAGGED" ]; then
  echo "npm already has $VERSION, so carrying on from there"
else
  npm whoami >/dev/null 2>&1 || fail "not logged in to npm. Run: npm login"

  if [ "$VERSION" != "$CURRENT" ]; then
    npm version "$VERSION" --no-git-tag-version
    git add package.json
    git commit -q -m "Bump version to $VERSION"
    echo "Bumped to $VERSION"
  fi

  echo "Publishing proctor-skill@$VERSION to npm..."
  STATUS=0
  npm publish || STATUS=$?
  if [ "$STATUS" -ne 0 ]; then
    (notify_failed "$VERSION") || true
    echo "Nothing was pushed to GitHub. To try again, run: bash publish.sh $VERSION" >&2
    exit "$STATUS"
  fi
  git tag "$VERSION"
fi

# The version is on npm now, so a GitHub problem doesn't stop the announcement
STATUS=0
if ! git push --atomic origin main "refs/tags/$VERSION"; then
  STATUS=1
elif gh release view "$VERSION" >/dev/null 2>&1; then
  echo "The GitHub release already exists"
elif ! printf '%s\n' "$NOTES" | gh release create "$VERSION" --verify-tag --title "$VERSION" --notes-file -; then
  STATUS=1
fi

(notify_published "$VERSION") || true

if [ "$STATUS" -ne 0 ]; then
  echo "Error: $VERSION is on npm, but the GitHub part failed. To finish it, run: bash publish.sh $VERSION" >&2
  exit "$STATUS"
fi
echo ""
echo "Done! Released proctor-skill@$VERSION"
