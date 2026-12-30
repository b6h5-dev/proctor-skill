#!/bin/bash
#
# Log a proctor quiz result to ~/.proctor/history.jsonl
#
# Usage: proctor-log.sh '<json-entry>' [repo-path]
# Example: proctor-log.sh '{"operation":"push","questions":1,"passed":1,"failed":0}' /path/to/repo
#
# The time, repo, branch and commit are filled in when the entry leaves them
# out. repo-path defaults to the current directory.

set -euo pipefail

ENTRY="${1:-}"
if [ -z "$ENTRY" ]; then
  echo "Usage: proctor-log.sh '<json-entry>' [repo-path]" >&2
  exit 1
fi

if [ -n "${2:-}" ]; then
  cd "$2"
fi

LINE=$(python3 -c '
import json, sys
try:
    entry = json.loads(sys.argv[1])
except ValueError as error:
    sys.exit(f"Invalid JSON: {error}")
defaults = dict(zip(("timestamp", "repo", "branch", "commit"), sys.argv[2:]))
print(json.dumps({**defaults, **entry}))
' "$ENTRY" \
  "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  "$(git rev-parse --show-toplevel 2>/dev/null || true)" \
  "$(git branch --show-current 2>/dev/null || true)" \
  "$(git rev-parse HEAD 2>/dev/null || true)")

mkdir -p ~/.proctor
printf '%s\n' "$LINE" >> ~/.proctor/history.jsonl
