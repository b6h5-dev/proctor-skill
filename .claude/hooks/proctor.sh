#!/bin/bash
#
# Proctor — PreToolUse hook for Claude Code
#
# Blocks git push, merges into protected branches, and git commit when
# periodic quiz thresholds are exceeded — until the user passes a
# comprehension quiz via /proctor.
#
# Every block costs the user tokens, so the hook only blocks when there are
# changes the user has not been quizzed on. The block message carries the exact
# diff to review and the command that records a pass, so the skill doesn't have
# to work them out.
#
# Markers store the quizzed commit hash and a diff content hash. The commit
# hash is the fast path; the diff hash is a fallback so that content-preserving
# rebases don't invalidate a passed quiz.
#
# Usage:
#   proctor.sh            - run as a hook (reads the tool call from stdin)
#   proctor.sh --context  - print what a quiz on the current branch should cover
#
# Environment variables:
#   PROCTOR_MODE                - "blocking" (default) or "advisory"
#   PROCTOR_PROTECTED_BRANCHES  - comma-separated branch patterns (default: main,master,develop,release/*)
#   PROCTOR_COMMIT_INTERVAL     - quiz every N commits (default: 0 = disabled)
#   PROCTOR_CHANGE_THRESHOLD    - quiz when lines changed since last checkpoint exceeds N (default: 0 = disabled)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
MODE="${PROCTOR_MODE:-blocking}"
PROTECTED="${PROCTOR_PROTECTED_BRANCHES:-main,master,develop,release/*}"
COMMIT_INTERVAL="${PROCTOR_COMMIT_INTERVAL:-0}"
CHANGE_THRESHOLD="${PROCTOR_CHANGE_THRESHOLD:-0}"
MARKER_BASE="${PROCTOR_MARKER_DIR:-$HOME/.proctor/markers}"
EMPTY_TREE=4b825dc642cb6eb9a060e54bf8d69288fbee4904

# Fetches made by this hook must never wait for a password
export GIT_TERMINAL_PROMPT=0

# Reads the hook input and prints the git operations the command would really
# run, one per line: operation, directory and arguments, separated by \x1f.
# Git commands that only appear in quoted text, heredocs or comments are not
# operations, and neither are ones that publish no code (dry runs, deletions).
read -r -d '' PARSER <<'PY' || true
import json, os, re, sys

RESERVED = {"if", "then", "elif", "else", "do", "while", "until", "!", "{", "time"}
WRAPPERS = {"command", "builtin", "env", "sudo", "nohup", "exec", "noglob", "timeout"}
SHELLS = {"bash", "sh", "zsh", "dash"}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
TAKES_VALUE = {
    "push": {"-o", "--push-option", "--receive-pack", "--exec", "--repo"},
    "merge": {"-m", "-F", "--file", "-s", "--strategy", "-X",
              "--strategy-option", "--cleanup", "--into-name"},
    "fetch": {"--depth", "--deepen", "--shallow-since", "--shallow-exclude",
              "-o", "--server-option", "-j", "--jobs", "--upload-pack", "--refmap"},
}
TAKES_VALUE["pull"] = TAKES_VALUE["merge"] | TAKES_VALUE["fetch"]


class Shell:
    """Splits a shell command into the argument lists of its commands."""

    def __init__(self, text):
        self.s, self.i, self.commands, self.heredocs = text, 0, [], []
        while self.i < len(self.s):
            self.parse()

    def balanced(self, opening, closing):
        depth = 1
        while self.i < len(self.s) and depth:
            depth += {opening: 1, closing: -1}.get(self.s[self.i], 0)
            self.i += 1

    def expansion(self):
        """Skip a $ or ` expansion, collecting any commands inside it."""
        s = self.s
        if s.startswith("$((", self.i):
            self.i += 2
            self.balanced("(", ")")
        elif s.startswith("$(", self.i):
            self.i += 2
            self.parse()
        elif s.startswith("${", self.i):
            self.i += 2
            self.balanced("{", "}")
        elif s[self.i] == "`":
            end = self.i + 1
            while end < len(s) and s[end] != "`":
                end += 2 if s[end] == "\\" else 1
            self.commands += Shell(s[self.i + 1:end].replace("\\`", "`")).commands
            self.i = end + 1
        else:
            self.i += 1
        return "$"

    def quoted(self):
        """Read a quoted string starting at the current quote."""
        quote, out = self.s[self.i], ""
        self.i += 1
        while self.i < len(self.s) and self.s[self.i] != quote:
            c = self.s[self.i]
            if quote == '"' and c == "\\":
                out += self.s[self.i + 1:self.i + 2]
                self.i += 2
            elif quote == '"' and c in "$`":
                out += self.expansion()
            else:
                out += c
                self.i += 1
        self.i += 1
        return out

    def skip_heredocs(self):
        for word, tabs in self.heredocs:
            while self.i < len(self.s):
                end = self.s.find("\n", self.i)
                end = len(self.s) if end < 0 else end
                line = self.s[self.i:end]
                self.i = end + 1
                if (line.lstrip("\t") if tabs else line) == word:
                    break
        self.heredocs = []

    def parse(self):
        """Collect commands up to the closing parenthesis or the end."""
        s = self.s
        words, word, target = [], None, False

        def end_word():
            nonlocal word, target
            if word is not None:
                if target:
                    target = False
                else:
                    words.append(word)
            word = None

        def end_command():
            nonlocal words, target
            end_word()
            if words:
                self.commands.append(words)
            words, target = [], False

        while self.i < len(s):
            c = s[self.i]
            if c == "\\":
                if s[self.i + 1:self.i + 2] != "\n":
                    word = (word or "") + s[self.i + 1:self.i + 2]
                self.i += 2
            elif s.startswith("$'", self.i):
                self.i += 2
                word = word or ""
                while self.i < len(s) and s[self.i] != "'":
                    self.i += 1 if s[self.i] == "\\" else 0
                    word += s[self.i:self.i + 1]
                    self.i += 1
                self.i += 1
            elif c in "'\"":
                word = (word or "") + self.quoted()
            elif c in "$`":
                word = (word or "") + self.expansion()
            elif c == "#" and word is None:
                while self.i < len(s) and s[self.i] != "\n":
                    self.i += 1
            elif c in " \t\r":
                end_word()
                self.i += 1
            elif c == "\n":
                end_command()
                self.i += 1
                self.skip_heredocs()
            elif c in "<>" or s.startswith("&>", self.i):
                if word is not None and word.isdigit():
                    word = None
                end_word()
                if s.startswith(("<(", ">("), self.i):
                    self.i += 2
                    self.parse()
                    word = "$"
                elif s.startswith("<<", self.i) and not s.startswith("<<<", self.i):
                    tabs = s.startswith("<<-", self.i)
                    m = re.compile(r"<<-?[ \t]*((?:'[^']*'|\"[^\"]*\"|\\.|[^\s;&|<>()])*)").match(s, self.i)
                    self.heredocs.append((re.sub(r"['\"\\]", "", m.group(1)), tabs))
                    self.i = m.end()
                else:
                    self.i = re.compile(r"&>>?|<<<|[<>][<>&|]?").match(s, self.i).end()
                    target = True
            elif c in ";&|":
                end_command()
                self.i += 1
            elif c == "(":
                end_command()
                self.i += 1
                if s.startswith("(", self.i):
                    self.balanced("(", ")")
                else:
                    self.parse()
            elif c == ")":
                end_command()
                self.i += 1
                return
            else:
                word = (word or "") + c
                self.i += 1
        end_command()


def positionals(args, takes_value=frozenset()):
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a in takes_value:
            skip = True
        elif a == "-" or not a.startswith("-"):
            out.append(a)
    return out


def join(cwd, path):
    new = os.path.normpath(os.path.join(cwd, os.path.expanduser(path)))
    return new if os.path.isdir(new) else cwd


def emit(op, cwd, args=()):
    print("\x1f".join([op, cwd, " ".join(re.sub(r"\s", "_", a) for a in args)]))


def git(args, cwd):
    while args and args[0].startswith("-"):
        if args[0] == "-C" and len(args) > 1:
            cwd = join(cwd, args[1])
        takes = args[0] in {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
        args = args[2 if takes else 1:]
    if not args:
        return
    op, args = args[0], args[1:]
    if {"--help", "-h"} & set(args):
        return
    rest = positionals(args, TAKES_VALUE.get(op, frozenset()))
    if op == "push":
        short = "".join(a[1:] for a in args if re.fullmatch(r"-[a-np-zA-Z46]+", a))
        if {"--dry-run", "--delete"} & set(args) or set("nd") & set(short):
            return
        refs, it = [], iter(rest[1:])
        for ref in it:
            if ref == "tag":
                next(it, None)
            elif not re.match(r"\+?(refs/tags/|:.)", ref):
                refs.append(ref)
        # Only tags or deletions
        if not refs and (len(rest) > 1 or "--tags" in args):
            return
        emit(op, cwd, rest[:1] + refs)
    elif op == "merge":
        if not {"--abort", "--continue", "--quit"} & set(args):
            emit(op, cwd, rest)
    elif op in ("pull", "fetch"):
        if "--dry-run" not in args:
            emit(op, cwd, ["--all"] if op == "fetch" and "--all" in args else rest)
    elif op == "commit":
        if "--dry-run" not in args:
            emit(op, cwd)
    elif op in ("checkout", "switch") and "--" not in args:
        create = {"-b", "-B", "-c", "-C", "--orphan", "--create", "--force-create"}
        new = [b for a, b in zip(args, args[1:]) if a in create]
        if new:
            emit("create", cwd, new[:1])
        elif rest:
            emit("checkout", cwd, ["@{-1}" if rest[0] == "-" else rest[0]])


def run(text, cwd):
    for words in Shell(text).commands:
        while words and (words[0] in RESERVED or ASSIGNMENT.match(words[0])):
            words = words[1:]
        while words and os.path.basename(words[0]) in WRAPPERS:
            timeout = os.path.basename(words[0]) == "timeout"
            words = words[1:]
            while words and (words[0].startswith("-") or ASSIGNMENT.match(words[0])):
                words = words[2 if words[0] in ("-u", "-k", "-s") else 1:]
            words = words[1:] if timeout else words
        if not words:
            continue
        name, args = os.path.basename(words[0]), words[1:]
        if name == "git":
            git(args, cwd)
        elif name in ("cd", "pushd"):
            cwd = join(cwd, (positionals(args) or ["~"])[0])
        elif name == "eval":
            cwd = run(" ".join(args), cwd)
        elif name in SHELLS:
            for flag, script in zip(args, args[1:]):
                if re.fullmatch(r"-[a-z]*c", flag):
                    run(script, cwd)
                    break
    return cwd


data = json.load(sys.stdin)
tool = data.get("tool_input") or {}
command = tool.get("command") or ""
if isinstance(command, str):
    run(command, tool.get("cwd") or data.get("cwd") or os.getcwd())
PY

is_protected() {
  local branch="$1" pattern
  IFS=',' read -ra PATTERNS <<< "$PROTECTED"
  for pattern in "${PATTERNS[@]}"; do
    pattern=$(echo "$pattern" | xargs)
    case "$branch" in
      $pattern) return 0 ;;
    esac
  done
  return 1
}

# Sanitize branch names for use in file paths (replace / with --)
sanitize() {
  printf '%s' "$1" | sed 's|/|--|g'
}

is_ancestor() {
  git merge-base --is-ancestor "$1" "$2" 2>/dev/null
}

commit_of() {
  git rev-parse -q --verify "$1^{commit}" 2>/dev/null || true
}

# Resolve a branch name to a commit, falling back to origin's copy when the
# branch has not been checked out locally yet.
branch_commit() {
  local commit
  commit=$(commit_of "refs/heads/$1")
  [ -n "$commit" ] || commit=$(commit_of "refs/remotes/origin/$1")
  printf '%s' "$commit"
}

# Find where a commit's unpublished work starts: the closest point it shares
# with the remote copies of the protected branches. Local copies only count when
# there are no remote ones, since they can hold commits that were never reviewed
# or be behind and make other people's commits look like the user's.
# Keep in sync with proctor-write-marker.sh.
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

# Hash what changed between two commits, ignoring line numbers and blob ids so
# that unrelated upstream changes to the same files don't alter it.
# Keep in sync with proctor-write-marker.sh.
diff_hash() {
  git diff --no-ext-diff --no-textconv --no-color --binary "$1" "$2" \
    | LC_ALL=C sed -e '/^index /d' -e 's/^@@ -[0-9,]* +[0-9,]* @@.*/@@/' \
    | git hash-object --stdin
}

# Print the given line of every marker
marker_lines() {
  awk -v n="$1" 'FNR == n && length($0) > 0' /dev/null "$MARKER_DIR"/* 2>/dev/null || true
}

# True if a passed quiz covers these changes: the named marker is for this
# commit, or any marker has the same diff content. The latter lets a quiz pass
# on feature/foo carry over to release/2.0.0 when the content is identical, and
# is recorded so that the commit itself counts as quizzed from then on.
already_quizzed() {
  local name="$1" commit="$2" base="$3" hash
  if [ "$(sed -n '1p' "$MARKER_DIR/$name" 2>/dev/null || true)" = "$commit" ]; then
    return 0
  fi
  [ -n "$base" ] || return 1
  hash=$(diff_hash "$base" "$commit")
  if marker_lines 2 | grep -Fx "$hash" >/dev/null; then
    printf '%s\n%s\n%s\n' "$commit" "$hash" "$base" > "$MARKER_DIR/$name"
    return 0
  fi
  return 1
}

# Work out what to review on a branch, as git arguments in REVIEW. Covers only
# changes the user hasn't been quizzed on: commits that came in from a protected
# branch, that a rebase merely replayed, or that were quizzed on another branch
# before being merged are left out. When that takes a log rather than a plain
# diff, RANGE holds its commit range. Returns 1 if there is nothing to review.
find_review() {
  local branch="$1" commit="$2" base="$3" checkpoint quizzed="" elsewhere=""
  RANGE=()
  checkpoint=$(sed -n '1p' "$MARKER_DIR/checkpoint-$(sanitize "$branch")" 2>/dev/null || true)
  [ -z "$checkpoint" ] || checkpoint=$(commit_of "$checkpoint")

  if [ -n "$base" ]; then
    # Quizzed commits that are part of this branch, and those of them that the
    # branch's own checkpoint doesn't already include
    quizzed=$(git rev-list "$base..$commit" | grep -Fx -f <(marker_lines 1) || true)
    elsewhere="$quizzed"
    if [ -n "$quizzed" ] && [ -n "$checkpoint" ]; then
      elsewhere=$(printf '%s\n' "$quizzed" | grep -vFx -f <(git rev-list "$base..$checkpoint") || true)
    fi
  fi

  if [ -n "$checkpoint" ] && [ -z "$elsewhere" ] && { [ -z "$base" ] || is_ancestor "$base" "$checkpoint"; }; then
    REVIEW=(diff "$checkpoint" "$commit")
  elif [ -n "$checkpoint$elsewhere" ] && git log -1 --remerge-diff --format= "$base" >/dev/null 2>&1; then
    if [ -n "$checkpoint" ]; then
      RANGE=(--cherry-pick --right-only "$checkpoint...$commit")
    else
      RANGE=("$commit")
    fi
    RANGE+=(--not "$base")
    if [ -n "$elsewhere" ]; then
      # shellcheck disable=SC2046,SC2086 # one argument per commit
      RANGE+=($(git merge-base --independent $elsewhere))
    fi
    REVIEW=(log -p --remerge-diff "${RANGE[@]}")
    [ -n "$(git "${REVIEW[@]}" --format= | head -c 1 | tr -d '\0')" ] || return 1
    return 0
  elif [ -n "$base" ]; then
    REVIEW=(diff "$base" "$commit")
  else
    REVIEW=(diff "$(commit_of "$commit~5")" "$commit")
    [ -n "${REVIEW[1]}" ] || REVIEW[1]="$EMPTY_TREE"
  fi
  ! git diff --quiet "${REVIEW[1]}" "${REVIEW[2]}"
}

# List the commits that passed quizzes covered, out of those in <commits> (the
# ones being merged from <commit> into <target-commit>). A quiz covers what lies
# between lines 3 and 1 of its marker, and nothing below that: a quiz on a branch
# says nothing about other people's work it was started from.
covered_commits() {
  local commits="$1" commit="$2" target_commit="$3" name quizzed start
  shift 3
  while read -r quizzed start; do
    if [ -n "$start" ] && printf '%s\n' "$commits" | grep -Fx "$quizzed" >/dev/null; then
      git rev-list "$start..$quizzed" 2>/dev/null || true
    fi
  done < <(awk 'FNR == 1 {c = $1} FNR == 3 && c && $1 {print c, $1}' /dev/null "$MARKER_DIR"/* 2>/dev/null | sort -u)

  # Commits that a rebase replayed since the quizzes recorded in these markers,
  # recognised by having the same patch as a commit the quiz covered
  for name in "$@"; do
    quizzed=$(sed -n '1p' "$MARKER_DIR/$name" 2>/dev/null || true)
    start=$(sed -n '3p' "$MARKER_DIR/$name" 2>/dev/null || true)
    if [ -n "$start" ] && [ -n "$(commit_of "$quizzed")" ] && ! is_ancestor "$quizzed" "$commit"; then
      awk 'NR == FNR {seen[$1] = 1; next} $1 in seen {print $2}' \
        <(patch_ids "$start..$quizzed") <(patch_ids "$target_commit..$commit")
    fi
  done
}

# Print "<patch id> <commit>" for each commit in a range
patch_ids() {
  git log -p --no-merges --no-ext-diff --no-textconv --no-color --binary "$1" 2>/dev/null | git patch-id --stable
}

# Narrow REVIEW, the full diff of a merge, down to the commits the user hasn't
# been quizzed on: <marker> <incoming> <target> <commit> <target-commit>. Leaves
# it alone if there is nothing to leave out, or too many commits remain to list.
# Returns 1 if there is nothing to review.
find_merge_review() {
  local marker="$1" incoming="$2" target="$3" commit="$4" target_commit="$5" all remaining listed
  all=$(git rev-list "$target_commit..$commit")
  # What is already on a remote's copy of the target has landed
  remaining=$(git rev-list "$target_commit..$commit" --not --glob="refs/remotes/*/$target" \
    | grep -vFx -f <(covered_commits "$all" "$commit" "$target_commit" "$marker" "checkpoint-$(sanitize "$incoming")") || true)
  [ "$remaining" != "$all" ] || return 0
  [ -n "$remaining" ] || return 1

  # Leave out commits without changes of their own, such as clean merges
  listed=$(printf '%s\n' "$remaining" \
    | git log --stdin --no-walk --remerge-diff --format='%x01%h' --name-only 2>/dev/null) || return 0
  listed=$(printf '%s\n' "$listed" | awk '/^\001/ {c = substr($0, 2); next} NF && c {print c; c = ""}')
  [ -n "$listed" ] || return 1
  if [ "$(printf '%s\n' "$listed" | wc -l)" -le 40 ]; then
    # shellcheck disable=SC2206 # one argument per commit
    REVIEW=(log -p --remerge-diff --no-walk $listed)
  fi
}

respond() {
  if [ "$CONTEXT_ONLY" = true ] || [ "$MODE" = "advisory" ]; then
    echo "$1"
    exit 0
  fi
  echo "$1" >&2
  exit 2
}

# Ask for a quiz: <context> <marker-name> <commit> [target-branch]
require_quiz() {
  local context="$1" marker="$2" commit="$3" target="${4:-}" repo review pass
  local intro="BLOCKED: these changes need a quiz first. Invoke the /proctor skill now. Do not skip it, work around it, or suggest the user runs the command manually. "
  [ "$CONTEXT_ONLY" = false ] || intro=""
  repo=$(printf '%q' "$REPO_ROOT")
  review="git -C $repo ${REVIEW[*]}"
  pass="bash $(printf '%q' "$SCRIPT_DIR/proctor-write-marker.sh") $marker $repo $commit${target:+ $target}"
  respond "${intro}Context: ${context}.
Review: ${review}
On pass: ${pass}"
}

# True if the remote has no branches yet, so that this push is its first one:
# <remote>. Only asks the remote when there are no remote-tracking branches, so
# ordinary pushes don't pay for a network call. A remote that can't be reached
# counts as empty: it may be added by the same command.
is_first_push() {
  local remote="$1"
  [ -z "$(git for-each-ref --count=1 refs/remotes)" ] || return 1
  if [ -z "$remote" ]; then
    remote=$(git config "branch.$HEAD_BRANCH.pushRemote" \
      || git config remote.pushDefault \
      || git config "branch.$HEAD_BRANCH.remote" \
      || echo origin)
  fi
  [ -z "$(GIT_TERMINAL_PROMPT=0 git ls-remote --heads -- "$remote" </dev/null 2>/dev/null | head -n 1)" ]
}

# Gate the first push to an empty remote. It can be a whole project worth
# reviewing or just generated scaffolding, so the user chooses between a quiz
# and skipping it. Returns if it may proceed.
gate_first_push() {
  local branch="$1" commit="$2" quizzed start marker repo pass log
  quizzed=$(marker_lines 1)
  while IFS= read -r start; do
    if [ -n "$start" ] && is_ancestor "$commit" "$start"; then
      return 0
    fi
  done <<< "$quizzed"

  # Start from the last quiz or skip on this branch, or else the closest one it
  # contains, or else the beginning
  start=$(sed -n '1p' "$MARKER_DIR/checkpoint-$(sanitize "$branch")" 2>/dev/null || true)
  [ -z "$start" ] || start=$(commit_of "$start")
  if [ -z "$start" ] && [ -n "$quizzed" ]; then
    start=$(git rev-list "$commit" | grep -Fx -m 1 -f <(printf '%s\n' "$quizzed") || true)
  fi
  REVIEW=(diff "${start:-$EMPTY_TREE}" "$commit")
  if git diff --quiet "${REVIEW[1]}" "$commit"; then
    return 0
  fi

  marker="push-$(sanitize "$branch")"
  if [ "$CONTEXT_ONLY" = true ]; then
    require_quiz "push from branch '${branch}'" "$marker" "$commit"
  fi
  repo=$(printf '%q' "$REPO_ROOT")
  pass="bash $(printf '%q' "$SCRIPT_DIR/proctor-write-marker.sh") $marker $repo $commit"
  log="bash $(printf '%q' "$SCRIPT_DIR/proctor-log.sh") '{\"operation\":\"push\",\"questions\":0,\"skipped\":true,\"commit\":\"$commit\"}' $repo"
  respond "BLOCKED: this is the first push to an empty remote, so the user chooses: take a quiz on it, or skip the quiz this once. Ask them and wait for the answer; never choose for them. Quiz: invoke the /proctor skill. Skip: run the On skip command, then push again.
Context: first push from branch '${branch}'.
Review: git -C $repo ${REVIEW[*]}
On pass: ${pass}
On skip: ${log} && ${pass}"
}

# True if the ref is a remote's copy of the target branch (origin/develop for
# develop), so merging it only updates the local copy.
is_remote_copy() {
  local incoming="$1" target="$2" remote
  while IFS= read -r remote; do
    [ -n "$remote" ] || continue
    case "$incoming" in
      "$remote/$target"|"remotes/$remote/$target"|"refs/remotes/$remote/$target") return 0 ;;
    esac
  done < <(git remote 2>/dev/null)
  return 1
}

# True if the commit has already landed on a remote's copy of the target branch.
has_landed() {
  local commit="$1" target="$2" remote
  while IFS= read -r remote; do
    [ -n "$remote" ] || continue
    if is_ancestor "$commit" "refs/remotes/$remote/$target"; then
      return 0
    fi
  done < <(git remote 2>/dev/null)
  return 1
}

# If the command fetches before it merges, the local remote-tracking refs and
# FETCH_HEAD may be out of date by the time the merge runs. Do the same fetches
# now so the merge is judged on what it will actually bring in. Refspec
# destinations are dropped so that no local branch is updated.
refresh_fetched_refs() {
  local line ref
  local args sources
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    read -ra args <<< "${line#x}"
    sources=()
    if [ "${#args[@]}" -gt 0 ]; then
      for ref in "${args[@]}"; do
        # The first argument is the remote, which may be a URL with a colon
        if [ "${#sources[@]}" -gt 0 ]; then
          ref="${ref#+}"
          ref="${ref%%:*}"
        fi
        sources+=("$ref")
      done
    fi
    git fetch ${sources[@]+"${sources[@]}"} </dev/null >/dev/null 2>&1 || true
  done <<< "$FETCHES"
  FETCHES=""
}

# Gate bringing an incoming ref into a protected branch. Returns if it may
# proceed. Merge markers are tied to the incoming commit, so new commits on the
# incoming branch need a new quiz.
gate_merge() {
  local incoming="$1" target="$2" commit target_commit base="" marker

  # No ref, or @{u}, means the target's configured upstream
  case "$incoming" in
    ""|"@{u}"|"@{upstream}")
      incoming=$(git rev-parse --abbrev-ref "${target}@{u}" 2>/dev/null || true)
      [ -n "$incoming" ] || return 0
      ;;
  esac

  if is_remote_copy "$incoming" "$target"; then
    return 0
  fi

  if [ -z "$(commit_of "refs/heads/$incoming")" ]; then
    refresh_fetched_refs
  fi
  commit=$(commit_of "$incoming")
  if [ "$incoming" = "FETCH_HEAD" ] && [ -n "$commit" ]; then
    # Any later fetch overwrites FETCH_HEAD, so refer to it by commit
    incoming="$commit"
  fi

  marker="merge-$(sanitize "$incoming")-into-$(sanitize "$target")"
  REVIEW=(diff "$target...$incoming")
  if [ -n "$commit" ]; then
    if has_landed "$commit" "$target"; then
      return 0
    fi
    target_commit=$(branch_commit "$target")
    [ -z "$target_commit" ] || base=$(git merge-base "$target_commit" "$commit" 2>/dev/null || true)
    if [ -n "$base" ]; then
      if git diff --quiet "$base" "$commit"; then
        return 0
      fi
      REVIEW=(diff "$base" "$commit")
    fi
    if already_quizzed "$marker" "$commit" "$base"; then
      return 0
    fi
    if [ -n "$base" ] && ! find_merge_review "$marker" "$incoming" "$target" "$commit" "$target_commit"; then
      return 0
    fi
  fi
  require_quiz "merge '${incoming}' into protected branch '${target}'" "$marker" "${commit:-$incoming}" "$target"
}

# Gate publishing a branch: <branch> <commit> <destination> [remote]. Returns if
# it may proceed.
gate_push() {
  local branch="$1" commit="$2" destination="$3" remote="${4:-}" base marker
  [ -n "$commit" ] || return 0

  # Already on the remote, so the push publishes nothing new. For a protected
  # branch it has to be on that branch, not just on any.
  if [ "$CONTEXT_ONLY" = false ]; then
    if is_protected "$destination"; then
      ! has_landed "$commit" "$destination" || return 0
    elif [ -n "$(git for-each-ref --count=1 --contains "$commit" refs/remotes)" ]; then
      return 0
    fi
    if is_first_push "$remote"; then
      gate_first_push "$branch" "$commit"
      return 0
    fi
  fi

  base=$(review_base "$commit")
  if [ "$base" = "$commit" ]; then
    if [ "$CONTEXT_ONLY" = true ] && is_first_push "$remote"; then
      gate_first_push "$branch" "$commit"
    fi
    return 0
  fi
  marker="push-$(sanitize "$branch")"
  if already_quizzed "$marker" "$commit" "$base" || ! find_review "$branch" "$commit" "$base"; then
    return 0
  fi
  require_quiz "push from branch '${branch}'" "$marker" "$commit"
}

# Periodic quiz, when the branch has gathered enough changes since the last one
gate_commit() {
  local base count lines="" reasons="" safe
  [ -n "$HEAD_COMMIT" ] || return 0
  safe=$(sanitize "$HEAD_BRANCH")
  base=$(review_base "$HEAD_COMMIT")
  if [ "$(sed -n '1p' "$MARKER_DIR/periodic-$safe" 2>/dev/null || true)" = "$HEAD_COMMIT" ]; then
    return 0
  fi
  find_review "$HEAD_BRANCH" "$HEAD_COMMIT" "$base" || return 0

  if [ "$COMMIT_INTERVAL" -gt 0 ]; then
    case "${REVIEW[0]}" in
      log) count=$(git rev-list --count --no-merges "${RANGE[@]}") ;;
      *) count=$(git rev-list --count --no-merges "${REVIEW[1]}..$HEAD_COMMIT" 2>/dev/null || git rev-list --count --no-merges "$HEAD_COMMIT") ;;
    esac
    if [ "$count" -ge "$COMMIT_INTERVAL" ]; then
      reasons="$count commits since last quiz (threshold: $COMMIT_INTERVAL)"
    fi
  fi
  if [ "$CHANGE_THRESHOLD" -gt 0 ]; then
    lines=$(git "${REVIEW[@]}" --numstat | awk 'NF >= 3 && $1 ~ /^[0-9]+$/ && $2 ~ /^[0-9]+$/ {n += $1 + $2} END {print n + 0}')
    if [ "$lines" -ge "$CHANGE_THRESHOLD" ]; then
      reasons="${reasons:+$reasons, }$lines lines changed since last quiz (threshold: $CHANGE_THRESHOLD)"
    fi
  fi
  if [ -n "$reasons" ]; then
    require_quiz "periodic checkpoint on branch '${HEAD_BRANCH}', ${reasons}" "periodic-$safe" "$HEAD_COMMIT"
  fi
}

# Set up for the repository in the current directory. Returns 1 if there is none.
load_repo() {
  local legacy dest
  REPO_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || return 1
  MARKER_DIR="$MARKER_BASE/$(printf '%s' "$REPO_ROOT" | shasum -a 256 | cut -c1-12)"
  mkdir -p "$MARKER_DIR"

  # Migrate markers from the legacy flat directory (no repo scoping) and from
  # legacy /tmp/proctor/
  for legacy in "$MARKER_BASE"/push-* "$MARKER_BASE"/merge-* "$MARKER_BASE"/periodic-* "$MARKER_BASE"/checkpoint-* "$MARKER_BASE"/pull-on-* /tmp/proctor/*; do
    [ -f "$legacy" ] || continue
    dest="$MARKER_DIR/$(basename "$legacy")"
    [ -f "$dest" ] || mv "$legacy" "$dest" 2>/dev/null || true
  done
  rmdir /tmp/proctor 2>/dev/null || true

  # The branch HEAD will be on when the next operation runs
  HEAD_BRANCH=$(git branch --show-current 2>/dev/null || true)
  HEAD_COMMIT=$(commit_of HEAD)
}

CONTEXT_ONLY=false
if [ "${1:-}" = "--context" ]; then
  CONTEXT_ONLY=true
  if load_repo; then
    gate_push "${HEAD_BRANCH:-HEAD}" "$HEAD_COMMIT" "$HEAD_BRANCH"
  fi
  echo "Nothing to review: no changes on this branch since the last quiz."
  exit 0
fi

INPUT=$(cat)

# Quick exit for tool calls that can't be a gated git operation, before paying
# for python3.
case "$INPUT" in
  *'"command"'*) ;;
  *) exit 0 ;;
esac
case "$INPUT" in
  *git*push*|*git*merge*|*git*pull*|*git*commit*) ;;
  *) exit 0 ;;
esac

OPERATIONS=$(printf '%s' "$INPUT" | python3 -c "$PARSER")

LOADED_DIR=""
FETCHES=""
COMMITS_FIRST=false
while IFS=$'\x1f' read -r OP DIR ARGS; do
  [ -n "$OP" ] || continue
  if [ "$DIR" != "$LOADED_DIR" ]; then
    cd "$DIR" 2>/dev/null || continue
    LOADED_DIR="$DIR"
    FETCHES=""
    COMMITS_FIRST=false
    load_repo || REPO_ROOT=""
  fi
  [ -n "$REPO_ROOT" ] || continue
  read -ra REFS <<< "$ARGS"
  COUNT="${#REFS[@]}"

  case "$OP" in
    checkout)
      # Ignore anything that isn't a branch, such as a file being restored
      BRANCH="${REFS[0]}"
      [ "$BRANCH" != "@{-1}" ] || BRANCH=$(git rev-parse --abbrev-ref "@{-1}" 2>/dev/null || true)
      COMMIT=$(branch_commit "$BRANCH")
      if [ -n "$COMMIT" ]; then
        HEAD_BRANCH="$BRANCH"
        HEAD_COMMIT="$COMMIT"
      fi
      ;;
    create)
      HEAD_BRANCH="${REFS[0]}"
      ;;
    fetch)
      # The prefix keeps fetches without arguments from being empty lines
      FETCHES="${FETCHES}x${ARGS}"$'\n'
      ;;
    commit)
      COMMITS_FIRST=true
      if [ "$COMMIT_INTERVAL" -gt 0 ] || [ "$CHANGE_THRESHOLD" -gt 0 ]; then
        gate_commit
      fi
      ;;
    push)
      if [ "$COMMITS_FIRST" = true ]; then
        respond "BLOCKED: this commits and pushes in one command, so proctor can't see what would be pushed. Run the commit on its own, then push as a separate command. No quiz is needed yet."
      fi
      if [ "$COUNT" -le 1 ]; then
        gate_push "${HEAD_BRANCH:-HEAD}" "$HEAD_COMMIT" "$HEAD_BRANCH" "${REFS[0]:-}"
        continue
      fi
      for ref in "${REFS[@]:1}"; do
        ref="${ref#+}"
        SOURCE="${ref%%:*}"
        SOURCE="${SOURCE#refs/heads/}"
        DESTINATION="${ref##*:}"
        DESTINATION="${DESTINATION#refs/heads/}"
        COMMIT=$(commit_of "refs/heads/$SOURCE")
        if [ -n "$COMMIT" ] && [ "$SOURCE" != "$HEAD_BRANCH" ]; then
          gate_push "$SOURCE" "$COMMIT" "$DESTINATION" "${REFS[0]}"
        elif [ -z "$COMMIT" ] && git rev-parse -q --verify "refs/tags/$SOURCE" >/dev/null; then
          # Tags are pointers to existing commits, not new changes
          continue
        else
          # HEAD, the current branch, or something only the shell can resolve
          [ "$DESTINATION" != "$SOURCE" ] || DESTINATION="$HEAD_BRANCH"
          gate_push "${HEAD_BRANCH:-HEAD}" "$HEAD_COMMIT" "$DESTINATION" "${REFS[0]}"
        fi
      done
      ;;
    merge)
      if is_protected "$HEAD_BRANCH"; then
        if [ "$COUNT" -eq 0 ]; then
          gate_merge "" "$HEAD_BRANCH"
          continue
        fi
        for ref in "${REFS[@]}"; do
          gate_merge "$ref" "$HEAD_BRANCH"
        done
      fi
      ;;
    pull)
      # Pulling a branch's own remote copy only brings down code that has
      # already landed. Pulling a different branch in is a merge.
      FETCHES="${FETCHES}x${ARGS}"$'\n'
      if is_protected "$HEAD_BRANCH"; then
        if [ "$COUNT" -eq 0 ]; then
          gate_merge "" "$HEAD_BRANCH"
          continue
        fi
        for ref in "${REFS[@]:1}"; do
          # Reduce a refspec (+src:dst) to its source branch
          ref="${ref#+}"
          ref="${ref%%:*}"
          ref="${ref#refs/heads/}"
          if [ "${REFS[0]}" = "." ]; then
            gate_merge "$ref" "$HEAD_BRANCH"
            continue
          fi
          [ "$ref" != "$HEAD_BRANCH" ] || continue
          INCOMING="${REFS[0]}/$ref"
          # Fetch first so the quiz covers what the pull would actually bring in
          if git fetch "${REFS[0]}" "$ref" </dev/null >/dev/null 2>&1 \
            && [ -z "$(commit_of "$INCOMING")" ]; then
            # No tracking branch (a URL or a tag), so refer to it by commit
            INCOMING=$(git rev-parse FETCH_HEAD)
          fi
          gate_merge "$INCOMING" "$HEAD_BRANCH"
        done
      fi
      ;;
  esac
done <<< "$OPERATIONS"

exit 0
