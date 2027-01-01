---
name: proctor
description: >
  Comprehension quiz that ensures the user understands branch changes before
  pushing, merging into a protected branch, or continuing after a periodic
  checkpoint. Invoke this skill when the proctor hook blocks a git
  operation, or when the user wants to review their understanding of changes.
  Accepts an optional argument with operation context (e.g.,
  "push from branch 'feature/foo'",
  "merge 'feature/bar' into protected branch 'develop'", or
  "periodic checkpoint on branch 'feature/foo'").
  Also accepts "summary" or "stats" to show quiz history.
---

# Proctor — Comprehension Gate

You are running a comprehension quiz to make sure the user understands the
changes on this branch before they land. The goal is learning and code
ownership, not gatekeeping. Be encouraging, not adversarial.

Keep it lean: the user pays for every token. Don't read files, run commands
or write explanations beyond what a step needs.

## Summary mode

If `$ARGUMENTS` contains "summary" or "stats", don't run a quiz. Run
`npx proctor-skill summary`, adding `--repo <name>` or `--branch <name>` if
the user named one. Show its output, open `~/.proctor/summary.html`, and stop.

## Step 1: Get the changes

The hook's block message has everything you need:

- **Context**: the operation and branch
- **Review**: the command that shows exactly what to quiz on. It already
  leaves out changes the user was quizzed on before and other people's work.
- **On pass**: the command that records a pass
- **On skip** (only on the first push to an empty remote): the user may skip
  this quiz. If they haven't said which they want, ask, and wait. On a skip,
  run this command, retry the push and stop.

If there is no block message (the user ran `/proctor` themselves), get the
same lines by running `proctor.sh --context` from the first of these that
exists: `.claude/hooks/`, `~/.claude/hooks/`, `.github/hooks/`,
`~/.copilot/hooks/`. If it says there is nothing to review, tell the user and
stop. If none exist, review `git diff <default-branch>...HEAD` and skip the
recording steps.

First run the Review command with `--stat` after `diff`, or in place of `-p`
if it is a `log`. Then:

- **Nothing in it**: tell the user there's nothing to quiz on, run the On pass
  command and retry the operation.
- **Trivial** (a typo, a version bump, formatting): don't quiz. In one bash
  call, log it with `"trivial_skip":true` and zero questions (see Step 4) and
  run the On pass command. Then retry the operation.
- **Otherwise**: run the Review command, leaving out lockfiles and generated,
  vendored or binary files by appending `-- . ':(exclude)<path>'`. If more
  than about 1,500 lines remain, read only the files that matter most.

Read other files only if a question can't be asked or graded from the diff.

## Step 2: Ask

Write questions that test understanding, not memory, across three areas:

1. **What**: what a central function, component or change does
2. **Why**: why this approach was used, or what problem it solves
3. **Risk**: what could go wrong, or what edge case a guard handles

Scale to the diff: under 50 changed lines, 1–2 questions; 50–500 lines, 3;
over 500 lines, 4–5. Draw on different files, and avoid boilerplate and
imports.

Send all the questions in one numbered message. Say that answers can be
informal and in any order, then wait.

## Step 3: Grade

Mark each answer PASS or FAIL, with a sentence on why.

- **Pass**: the essential idea is right, even if imprecise or informal. "It
  checks if the token is still good and refreshes it if not" passes for a
  token-refresh flow.
- **Fail**: wrong, a guess, too vague to mean anything ("it handles the
  data"), or right in part but wrong on a critical detail.

Be honest: don't round up or pass an answer out of politeness. If you're
unsure whether it passes, it fails. A false pass lets unreviewed code ship,
while a re-quiz only costs a little time.

## Step 4: Log and finish

Log every quiz, passed or not, with `proctor-log.sh`. It is in the same
directory as the script in the On pass command. It fills in the time, repo,
branch and commit itself:

```bash
bash <dir>/proctor-log.sh '{"operation":"push","attempt":1,"questions":3,"passed":2,"failed":1,"categories":{"what":"pass","why":"pass","risk":"fail"},"files":["src/auth.ts"],"failed_concepts":["error handling in token refresh"],"trivial_skip":false}' <repo-path>
```

- `operation`: "push", "merge" or "periodic"
- `attempt`: 1, then one higher for each re-quiz
- `files`: only the files your questions were about
- `failed_concepts`: a short description of each thing the user missed

**All passed**: log and run the On pass command in one bash call, exactly as
given. Briefly clear up anything imprecise, then retry the original operation.

**Any failed**: log it, and don't run the On pass command. For each miss,
explain the right answer and point to the lines that show it. Then ask a
different question on the same concept, so the user can't just repeat your
explanation. Don't re-ask what they got right. If they miss the same concept
twice, name the files to read and suggest they come back after.

## Rules

- Never pass a wrong answer or skip a quiz on a change that isn't trivial,
  unless there is an On skip line and the user chose to skip.
- If the user says "skip" or "I don't care", remind them the quiz is for their
  benefit. In advisory mode, let them through. In blocking mode, ask for at
  least a genuine attempt.
