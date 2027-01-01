#!/bin/bash
#
# Post release messages to Slack. Used by publish.sh.
#
# Usage:
#   ./notify_slack.sh test               # send a test message
#   ./notify_slack.sh published 0.0.11   # wait until 0.0.11 is live on npm, then announce it
#
# Setup on a new Mac: copy the webhook URL from the Slack app's settings, under
# Incoming Webhooks, then run this and paste the URL when asked:
#
#   security add-generic-password -U -a "$USER" -s proctor-skill-slack-webhook -w
#
# The webhook URL is a secret: anyone who has it can post to the channel. It is
# read from the macOS Keychain and handed to curl on stdin, so it never appears
# in the repo, in the output or in the process list. If it leaks, remove that
# webhook in the Slack app's settings, add a new one and save it the same way.
#
# A Slack problem must never affect a publish, so publish.sh ignores the result
# of these functions.

SLACK_KEYCHAIN_ITEM="proctor-skill-slack-webhook"
SLACK_URL_PREFIX="https://hooks.slack.com/"
NPM_CHECKS=60
NPM_CHECK_SECONDS=15

# Post one line of text, with an optional link at the end. Returns 1 with a
# warning if it couldn't be sent.
#   slack_post <text> [link-url link-label]
slack_post() {
  local text=$1 link_url=${2:-} link_label=${3:-} url payload http_code

  url=$(security find-generic-password -a "${USER:-$(id -un)}" -s "$SLACK_KEYCHAIN_ITEM" -w 2>/dev/null) || url=""
  if [[ -z "$url" ]]; then
    echo "Slack: not sent, no webhook URL in the Keychain (see notify_slack.sh)" >&2
    return 1
  fi
  # Also stops a mistyped entry from being used as a curl option or another address.
  if [[ "$url" != "$SLACK_URL_PREFIX"* || "$url" == *[[:space:]\"\\]* ]]; then
    echo "Slack: not sent, the Keychain entry isn't a Slack webhook URL" >&2
    return 1
  fi

  # Slack needs &, < and > escaped.
  payload=$(jq -cn --arg text "$text" --arg url "$link_url" --arg label "$link_label" \
    '($text | gsub("&"; "&amp;") | gsub("<"; "&lt;") | gsub(">"; "&gt;"))
     | {text: (if $url == "" then . else "\(.) · <\($url)|\($label)>" end)}') || {
    echo "Slack: not sent, couldn't build the message (is jq installed?)" >&2
    return 1
  }

  # -q ignores ~/.curlrc, which could turn on output that includes the URL.
  # printf is built into bash, so the URL isn't in the process list.
  http_code=$(printf 'url = "%s"\n' "$url" | curl -q --silent --config - \
    --max-time 10 --output /dev/null --write-out '%{http_code}' \
    --header 'Content-Type: application/json' --data-raw "$payload") || http_code="no response"

  if [[ "$http_code" != "200" ]]; then
    echo "Slack: not sent ($http_code)" >&2
    return 1
  fi
  echo "Slack: message sent"
}

# npm validates a version after accepting it, so it isn't available right away.
# Returns 1 if it still isn't live after about 15 minutes.
#   wait_until_live <version>
wait_until_live() {
  local version=$1 check
  for ((check = 1; check <= NPM_CHECKS; check++)); do
    if curl -q --silent --fail --max-time 10 --output /dev/null \
      "https://registry.npmjs.org/proctor-skill/$version"; then
      return 0
    fi
    [[ "$check" -gt 1 ]] || echo "Waiting for npm to make $version available. Ctrl-C is safe: it only skips the Slack message."
    [[ "$check" -eq "$NPM_CHECKS" ]] || sleep "$NPM_CHECK_SECONDS"
  done
  return 1
}

# Announce a version once it can be installed.
#   notify_published <version>
notify_published() {
  local version=$1
  if ! wait_until_live "$version"; then
    echo "Slack: not sent, $version isn't live on npm yet. Once it is, run:" >&2
    echo "  ./notify_slack.sh published $version" >&2
    return 1
  fi
  slack_post "✅ *proctor-skill* · $version published to npm" \
    "https://www.npmjs.com/package/proctor-skill/v/$version" "view on npm"
}

#   notify_failed <version>
notify_failed() {
  slack_post "❌ *proctor-skill* · publishing $1 to npm failed or was cancelled"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  case "${1:-}:${2:-}" in
    test:) slack_post "👋 Test message from proctor-skill releases" ;;
    published:?*) notify_published "$2" ;;
    *)
      echo "Usage: $0 test | published <version>"
      exit 1
      ;;
  esac
fi
