"""Tests for the proctor hook and its helper scripts.

Run with: python3 -m unittest discover tests
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / ".claude" / "hooks" / "proctor.sh"
WRITE_MARKER = ROOT / "bin" / "proctor-write-marker.sh"


class HookTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("PROCTOR_", "GIT_"))}
        self.env.update(
            PROCTOR_MARKER_DIR=str(self.tmp / "markers"),
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_SYSTEM=os.devnull,
        )
        self.repo = self.tmp / "me"
        self.other = self.tmp / "other"
        self.run_cmd("git", "init", "-q", "--bare", "-b", "develop", str(self.tmp / "remote.git"))
        for path in (self.repo, self.other):
            self.run_cmd("git", "clone", "-q", str(self.tmp / "remote.git"), str(path))
            self.git("config", "user.name", path.name, repo=path)
            self.git("config", "user.email", f"{path.name}@example.com", repo=path)
        self.git("checkout", "-q", "-B", "develop")
        self.commit("base")
        self.git("push", "-q", "-u", "origin", "develop")
        self.git("checkout", "-q", "-b", "feature/foo")
        self.commit("foo")
        self.git("checkout", "-q", "develop")
        self.git("pull", "-q", "origin", "develop", repo=self.other)

    def run_cmd(self, *args, **kwargs):
        return subprocess.run(args, check=True, capture_output=True, text=True, env=self.env, **kwargs)

    def git(self, *args, repo=None):
        return self.run_cmd("git", "-C", str(repo or self.repo), *args).stdout.strip()

    def commit(self, name, repo=None, author=None):
        repo = repo or self.repo
        (repo / name).write_text(name + "\n")
        self.git("add", ".", repo=repo)
        extra = ["--author", author] if author else []
        self.git("commit", "-q", "-m", name, *extra, repo=repo)

    def hook(self, command):
        payload = json.dumps({"tool_input": {"command": command}, "cwd": str(self.repo)})
        return subprocess.run(["bash", str(HOOK)], input=payload, capture_output=True, text=True, env=self.env)

    def assertAllowed(self, command):
        result = self.hook(command)
        self.assertEqual((result.returncode, result.stderr), (0, ""), command)

    def assertBlocked(self, command, incoming="feature/foo", target="develop"):
        result = self.hook(command)
        self.assertEqual(result.returncode, 2, f"{command}: {result.stderr}")
        self.assertIn(f"Context: merge '{incoming}' into protected branch '{target}'.", result.stderr)

    def pass_quiz(self, incoming="feature/foo", target="develop"):
        name = f"merge-{incoming.replace('/', '--')}-into-{target.replace('/', '--')}"
        self.run_cmd("bash", str(WRITE_MARKER), name, str(self.repo), incoming, target)

    # Merging another branch

    def test_merge_while_on_protected_branch_is_blocked(self):
        for command in (
            "git merge feature/foo",
            "git merge --no-ff feature/foo",
            "git merge --no-ff -m 'Merge the foo work' feature/foo",
            "git merge feature/foo 2>&1 | tail -5",
            "git merge feature/foo && echo done",
        ):
            with self.subTest(command):
                self.assertBlocked(command)

    def test_merge_after_checkout_is_blocked(self):
        self.git("checkout", "-q", "feature/foo")
        self.assertBlocked("git checkout develop && git merge feature/foo")

    def test_every_merged_branch_is_checked(self):
        self.git("checkout", "-q", "-b", "feature/bar")
        self.commit("bar")
        self.git("checkout", "-q", "develop")
        self.pass_quiz()
        self.assertBlocked("git merge feature/foo feature/bar", "feature/bar")
        self.assertBlocked("git merge feature/foo && git merge feature/bar", "feature/bar")

    def test_merge_is_allowed_after_quiz(self):
        self.pass_quiz()
        self.assertAllowed("git merge feature/foo")
        self.git("checkout", "-q", "feature/foo")
        self.assertAllowed("git checkout develop && git merge feature/foo")

    def test_quiz_passed_from_the_feature_branch_counts(self):
        self.git("checkout", "-q", "feature/foo")
        self.pass_quiz()
        self.git("checkout", "-q", "develop")
        self.assertAllowed("git merge feature/foo")

    def test_quiz_survives_target_moving(self):
        self.pass_quiz()
        self.commit("more-on-develop")
        self.assertAllowed("git merge feature/foo")

    def test_push_quiz_carries_over_to_merge(self):
        self.git("checkout", "-q", "feature/foo")
        self.run_cmd("bash", str(WRITE_MARKER), "push-feature--foo", str(self.repo))
        self.git("checkout", "-q", "develop")
        self.assertAllowed("git merge feature/foo")

    def test_new_commits_on_incoming_branch_need_a_new_quiz(self):
        self.pass_quiz()
        self.git("checkout", "-q", "feature/foo")
        self.commit("foo2")
        self.git("checkout", "-q", "develop")
        self.assertBlocked("git merge feature/foo")

    def test_merge_with_nothing_new_is_allowed(self):
        self.git("branch", "feature/empty")
        self.assertAllowed("git merge feature/empty")

    def test_merge_control_commands_are_allowed(self):
        self.assertAllowed("git merge --abort")
        self.assertAllowed("git merge --continue")

    def test_merge_into_unprotected_branch_is_allowed(self):
        self.git("checkout", "-q", "-b", "feature/bar")
        self.assertAllowed("git merge feature/foo")

    def test_merge_between_protected_branches_is_blocked(self):
        self.git("branch", "main")
        self.commit("release-me")
        self.git("push", "-q", "origin", "develop")
        self.git("checkout", "-q", "main")
        self.assertBlocked("git merge origin/develop", "origin/develop", "main")

    # Updating the local copy of a branch

    def test_updating_from_own_remote_branch_is_allowed(self):
        self.commit("theirs", repo=self.other)
        self.commit("mine", repo=self.other, author="me <me@example.com>")
        self.git("push", "-q", "origin", "develop", repo=self.other)
        for fetched in (False, True):
            if fetched:
                self.git("fetch", "-q")
            for command in (
                "git pull",
                "git pull --rebase",
                "git pull origin",
                "git pull origin develop",
                "git pull --ff-only origin develop 2>&1",
                "git merge",
                "git merge @{u}",
                "git merge origin/develop",
                "git merge --ff-only origin/develop",
                "git checkout develop && git pull",
            ):
                with self.subTest(command, fetched=fetched):
                    self.assertAllowed(command)

    def test_updating_diverged_local_branch_is_allowed(self):
        self.commit("local-only")
        self.commit("theirs", repo=self.other)
        self.git("push", "-q", "origin", "develop", repo=self.other)
        self.git("fetch", "-q")
        self.assertAllowed("git pull")
        self.assertAllowed("git merge origin/develop")

    def test_updating_from_upstream_remote_is_allowed(self):
        self.git("remote", "add", "upstream", str(self.tmp / "remote.git"))
        self.commit("theirs", repo=self.other)
        self.git("push", "-q", "origin", "develop", repo=self.other)
        self.assertAllowed("git pull upstream develop")
        self.git("fetch", "-q", "upstream")
        self.assertAllowed("git merge upstream/develop")

    def test_merging_branch_that_already_landed_is_allowed(self):
        self.git("push", "-q", "origin", "feature/foo:develop")
        self.git("fetch", "-q")
        self.assertAllowed("git merge feature/foo")

    # Pulling a different branch in

    def test_pulling_another_branch_is_a_merge(self):
        self.git("push", "-q", "origin", "feature/foo")
        self.assertBlocked("git pull origin feature/foo", "origin/feature/foo")
        self.pass_quiz("origin/feature/foo")
        self.assertAllowed("git pull origin feature/foo")

    def test_pull_quiz_covers_commits_not_fetched_yet(self):
        self.git("push", "-q", "origin", "feature/foo")
        self.pass_quiz("origin/feature/foo")
        self.git("fetch", "-q", "origin", "feature/foo", repo=self.other)
        self.git("checkout", "-q", "-b", "feature/foo", "FETCH_HEAD", repo=self.other)
        self.commit("later", repo=self.other)
        self.git("push", "-q", "origin", "feature/foo", repo=self.other)
        self.assertBlocked("git pull origin feature/foo", "origin/feature/foo")

    def test_pulling_another_branch_by_url_can_be_quizzed(self):
        self.git("push", "-q", "origin", "feature/foo")
        commit = self.git("rev-parse", "feature/foo")
        command = f"git pull {self.tmp / 'remote.git'} feature/foo"
        self.assertBlocked(command, commit)
        self.pass_quiz(commit)
        self.assertAllowed(command)

    # Commands chained after a fetch

    def push_feature_from_other_clone(self):
        """Add a commit to origin's feature/foo that self.repo hasn't fetched."""
        self.git("fetch", "-q", "origin", "feature/foo", repo=self.other)
        self.git("checkout", "-q", "-B", "feature/foo", "FETCH_HEAD", repo=self.other)
        self.commit("later", repo=self.other)
        self.git("push", "-q", "origin", "feature/foo", repo=self.other)

    def test_fetch_alone_is_allowed(self):
        self.git("checkout", "-q", "feature/foo")
        for command in ("git fetch", "git fetch --all --prune", "git fetch origin develop && git status"):
            with self.subTest(command):
                self.assertAllowed(command)

    def test_push_after_fetch_is_blocked(self):
        self.git("checkout", "-q", "feature/foo")
        for command in ("git fetch origin && git push", "git fetch; git push -u origin feature/foo"):
            with self.subTest(command):
                result = self.hook(command)
                self.assertEqual(result.returncode, 2)
                self.assertIn("Context: push from branch 'feature/foo'.", result.stderr)
        self.run_cmd("bash", str(WRITE_MARKER), "push-feature--foo", str(self.repo))
        self.assertAllowed("git fetch origin && git push")

    def test_merge_after_fetch_is_blocked(self):
        self.assertBlocked("git fetch origin && git merge feature/foo")
        self.pass_quiz()
        self.assertAllowed("git fetch origin && git merge feature/foo")

    def test_updating_after_fetch_is_allowed(self):
        self.commit("theirs", repo=self.other)
        self.git("push", "-q", "origin", "develop", repo=self.other)
        for command in (
            "git fetch && git merge origin/develop",
            "git fetch origin && git merge --ff-only @{u}",
            "git fetch origin develop && git merge FETCH_HEAD",
            "git fetch && git checkout develop && git pull",
        ):
            with self.subTest(command):
                self.assertAllowed(command)

    def test_fetch_that_brings_new_commits_needs_a_new_quiz(self):
        self.git("push", "-q", "origin", "feature/foo")
        self.pass_quiz("origin/feature/foo")
        self.assertAllowed("git fetch && git merge origin/feature/foo")
        self.push_feature_from_other_clone()
        for command in (
            "git fetch && git merge origin/feature/foo",
            "git fetch --all && git merge origin/feature/foo",
            "git pull && git merge origin/feature/foo",
        ):
            with self.subTest(command):
                self.assertBlocked(command, "origin/feature/foo")

    def test_landed_branch_with_new_commits_after_fetch_is_blocked(self):
        self.git("push", "-q", "origin", "feature/foo", "feature/foo:develop")
        self.git("fetch", "-q")
        self.assertAllowed("git merge origin/feature/foo")
        self.push_feature_from_other_clone()
        self.assertBlocked("git fetch && git merge origin/feature/foo", "origin/feature/foo")

    def test_fetch_head_is_judged_by_what_the_command_fetches(self):
        self.git("push", "-q", "origin", "feature/foo")
        self.git("fetch", "-q", "origin", "develop")
        commit = self.git("rev-parse", "feature/foo")
        command = "git fetch origin feature/foo && git merge FETCH_HEAD"
        self.assertBlocked(command, commit)
        self.pass_quiz(commit)
        self.assertAllowed(command)

    def test_checking_a_fetch_does_not_update_local_branches(self):
        self.git("push", "-q", "origin", "feature/foo")
        self.assertBlocked("git fetch origin feature/foo:copy && git merge origin/feature/foo", "origin/feature/foo")
        self.assertEqual(self.git("branch", "--list", "copy"), "")

    # Only blocking when there is something new to review

    def pass_push_quiz(self, branch="feature/foo"):
        """Record a pass with the command from the hook's own message."""
        result = self.hook("git push")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(f"Context: push from branch '{branch}'.", result.stderr)
        self.run_cmd("bash", "-c", self.line(result.stderr, "On pass"))

    def line(self, output, label):
        return next(x.split(": ", 1)[1] for x in output.splitlines() if x.startswith(label + ": "))

    def review(self, command="git push"):
        """The diff the hook asks the skill to review."""
        result = self.hook(command)
        self.assertEqual(result.returncode, 2, result.stderr)
        return self.run_cmd("bash", "-c", self.line(result.stderr, "Review")).stdout

    def upstream_change(self, name="theirs"):
        self.commit(name, repo=self.other)
        self.git("push", "-q", "origin", "develop", repo=self.other)
        self.git("fetch", "-q")

    def test_commands_only_mentioned_in_text_are_ignored(self):
        self.git("checkout", "-q", "feature/foo")
        for command in (
            'echo "remember to git push later"',
            "echo hi # then git push",
            'git commit -m "Explain; git push && git merge develop"',
            "gh issue create --body 'Run git push to reproduce'",
            "cat > notes.md <<'EOF'\ngit push origin main\nit's (unbalanced\nEOF",
            "git commit -m \"$(cat <<'EOF'\nDon't git push (yet)\n\ngit push\nEOF\n)\"",
            "git log --grep push",
            "git stash push",
            "grep -rn push .git/config",
        ):
            with self.subTest(command):
                self.assertAllowed(command)

    def test_real_pushes_are_caught_however_they_are_written(self):
        self.git("checkout", "-q", "feature/foo")
        for command in (
            "git push",
            "git push -u origin feature/foo 2>&1 | tail -3",
            "git add . && git push",
            "echo $((1 << 2)); git push",
            "cat <<EOF\nhi\nEOF\ngit push",
            "if true; then git push; fi",
            "(git push)",
            'out="$(git push 2>&1)"',
            "GIT_TRACE=1 git push",
            "timeout 30 git push",
            "git --no-pager push",
            "git -c a=b push",
            "/usr/bin/git push",
            'bash -c "git push"',
            "git push origin HEAD",
            "git push origin HEAD:main",
            'git push origin "$(git branch --show-current)"',
            "git push origin main --tags",
            "git push --force-with-lease",
        ):
            with self.subTest(command):
                self.assertEqual(self.hook(command).returncode, 2)

    def test_repository_is_taken_from_the_command(self):
        self.git("checkout", "-q", "feature/foo")
        repo = self.repo
        self.repo = self.tmp
        for command in (f"cd {repo} && git push", f"git -C {repo} push", f"cd {repo}\ngit push"):
            with self.subTest(command):
                self.assertEqual(self.hook(command).returncode, 2)
        self.assertAllowed("git push")  # not a repository

    def test_pushes_that_publish_no_code_are_allowed(self):
        self.git("checkout", "-q", "feature/foo")
        self.git("tag", "0.0.1")
        for command in (
            "git push --dry-run",
            "git push -n",
            "git push origin --delete old",
            "git push -d origin old",
            "git push origin :old",
            "git push --help",
            "git push --tags",
            "git push origin 0.0.1",
            "git push origin refs/tags/0.0.1",
            "git push origin tag 0.0.1",
        ):
            with self.subTest(command):
                self.assertAllowed(command)

    def test_push_of_already_published_commits_is_allowed(self):
        self.git("checkout", "-q", "feature/foo")
        self.git("push", "-q", "origin", "feature/foo")
        self.assertAllowed("git push -u origin feature/foo")
        # Being on some remote branch isn't enough for a protected one
        self.assertEqual(self.hook("git push origin HEAD:develop").returncode, 2)

    def test_push_of_another_branch_is_judged_by_that_branch(self):
        self.assertIn("push from branch 'feature/foo'", self.hook("git push origin feature/foo").stderr)
        self.git("checkout", "-q", "feature/foo")
        self.assertAllowed("git push origin develop")

    def test_push_uses_the_branch_checked_out_in_the_command(self):
        self.assertIn("push from branch 'feature/foo'", self.hook("git checkout feature/foo && git push").stderr)

    def test_restoring_a_file_is_not_a_branch_switch(self):
        self.assertBlocked("git checkout -- base && git merge feature/foo")
        self.assertBlocked("git checkout base && git merge feature/foo")

    def test_commit_and_push_together_asks_for_separate_commands(self):
        self.git("checkout", "-q", "feature/foo")
        self.pass_push_quiz()
        result = self.hook("git commit -am x && git push")
        self.assertEqual(result.returncode, 2)
        self.assertIn("separate command", result.stderr)
        self.assertNotIn("/proctor", result.stderr)

    def test_updating_a_quizzed_branch_needs_no_new_quiz(self):
        self.git("checkout", "-q", "feature/foo")
        self.pass_push_quiz()
        self.upstream_change()
        head = self.git("rev-parse", "HEAD")
        self.git("merge", "-q", "--no-edit", "origin/develop")
        self.assertAllowed("git push")
        self.git("reset", "-q", "--hard", head)
        self.git("rebase", "-q", "origin/develop")
        self.assertAllowed("git push --force-with-lease")

    def test_unrelated_upstream_change_to_the_same_file_needs_no_new_quiz(self):
        lines = [f"line {n}\n" for n in range(60)]
        (self.repo / "big").write_text("".join(lines))
        self.git("add", ".")
        self.git("commit", "-qm", "big")
        self.git("push", "-q", "origin", "develop")
        self.git("pull", "-q", "origin", "develop", repo=self.other)
        self.git("checkout", "-q", "-b", "feature/big")
        (self.repo / "big").write_text("".join(lines[:50] + ["mine\n"] + lines[51:]))
        self.git("commit", "-qam", "mine")
        self.pass_push_quiz("feature/big")
        (self.other / "big").write_text("".join(["theirs\n"] + lines))
        self.git("commit", "-qam", "theirs", repo=self.other)
        self.git("push", "-q", "origin", "develop", repo=self.other)
        self.git("fetch", "-q")
        self.git("rebase", "-q", "origin/develop")
        self.assertAllowed("git push")

    # Pushing a protected branch

    def test_direct_commit_on_protected_branch_needs_a_quiz(self):
        self.assertAllowed("git push")
        self.commit("direct")
        diff = self.review()
        self.assertIn("+direct", diff)
        self.assertNotIn("+base", diff)
        self.assertEqual(self.hook("git push origin develop").returncode, 2)
        self.pass_push_quiz("develop")
        self.assertAllowed("git push")
        self.commit("direct2")
        diff = self.review()
        self.assertIn("+direct2", diff)
        self.assertNotIn("+direct\n", diff)

    def test_push_after_quizzed_merges_needs_no_second_quiz(self):
        self.git("checkout", "-q", "-b", "feature/bar")
        self.commit("bar")
        self.git("checkout", "-q", "develop")
        for branch in ("feature/foo", "feature/bar"):
            self.pass_quiz(branch)
            self.git("merge", "-q", "--no-ff", "--no-edit", branch)
            self.assertAllowed("git push")
        # Direct commits made alongside them are still quizzed
        self.commit("direct")
        diff = self.review()
        self.assertIn("+direct", diff)
        self.assertNotIn("+foo", diff)
        self.assertNotIn("+bar", diff)

    def test_push_after_merging_rebased_quizzed_branches(self):
        self.git("checkout", "-q", "-b", "feature/bar")
        self.commit("bar")
        self.git("checkout", "-q", "feature/foo")
        self.pass_push_quiz("feature/foo")
        self.git("checkout", "-q", "feature/bar")
        self.pass_push_quiz("feature/bar")
        self.upstream_change()
        for branch in ("feature/foo", "feature/bar"):
            self.git("checkout", "-q", branch)
            self.git("rebase", "-q", "origin/develop")
        self.git("checkout", "-q", "develop")
        self.git("merge", "-q", "origin/develop")
        for branch in ("feature/foo", "feature/bar"):
            self.assertAllowed(f"git merge {branch}")
            self.git("merge", "-q", "--no-ff", "--no-edit", branch)
        self.assertAllowed("git push")

    def test_push_after_squash_merge_of_quizzed_branch(self):
        self.pass_quiz()
        self.git("merge", "-q", "--squash", "feature/foo")
        self.git("commit", "-qm", "squashed")
        self.assertAllowed("git push")

    def test_diverged_protected_branch_reviews_only_own_commits(self):
        self.commit("direct")
        self.upstream_change()
        self.git("merge", "-q", "--no-edit", "origin/develop")
        diff = self.review()
        self.assertIn("+direct", diff)
        self.assertNotIn("+theirs", diff)

    def test_unpushed_direct_commits_are_not_hidden_in_a_branch(self):
        self.commit("direct")
        self.git("checkout", "-q", "-b", "feature/bar")
        self.commit("bar")
        self.assertIn("+direct", self.review())

    def test_release_branch_is_compared_with_its_own_remote_copy(self):
        self.git("checkout", "-q", "-b", "release/1.0", repo=self.other)
        self.commit("their-fix", repo=self.other)
        self.git("push", "-q", "origin", "release/1.0", repo=self.other)
        self.git("fetch", "-q")
        self.git("checkout", "-q", "-b", "release/1.0", "origin/release/1.0")
        self.assertAllowed("git push")
        self.commit("my-fix")
        diff = self.review()
        self.assertIn("+my-fix", diff)
        self.assertNotIn("their-fix", diff)

    # Merges review only what hasn't been quizzed on

    def quizzed_foo(self):
        self.git("checkout", "-q", "feature/foo")
        self.pass_push_quiz()

    def test_merge_reviews_only_commits_after_the_push_quiz(self):
        self.quizzed_foo()
        self.commit("foo2")
        self.git("checkout", "-q", "develop")
        diff = self.review("git merge feature/foo")
        self.assertIn("+foo2", diff)
        self.assertNotIn("+foo\n", diff)
        self.run_cmd("bash", "-c", self.line(self.hook("git merge feature/foo").stderr, "On pass"))
        self.assertAllowed("git merge feature/foo")

    def test_merge_reviews_only_commits_after_the_merge_quiz(self):
        self.run_cmd("bash", "-c", self.line(self.hook("git merge feature/foo").stderr, "On pass"))
        self.git("checkout", "-q", "feature/foo")
        self.commit("foo2")
        self.git("checkout", "-q", "develop")
        diff = self.review("git merge feature/foo")
        self.assertIn("+foo2", diff)
        self.assertNotIn("+foo\n", diff)

    def test_merge_after_a_rebase_reviews_only_new_commits(self):
        self.quizzed_foo()
        self.upstream_change()
        self.git("checkout", "-q", "develop")
        self.git("merge", "-q", "origin/develop")
        self.git("rebase", "-q", "develop", "feature/foo")
        self.commit("foo2")
        self.git("checkout", "-q", "develop")
        diff = self.review("git merge feature/foo")
        self.assertIn("+foo2", diff)
        self.assertNotIn("+foo\n", diff)
        self.assertNotIn("theirs", diff)

    def test_merge_of_quizzed_branches_needs_no_quiz(self):
        """A release merge, once every branch in it was quizzed on and has landed."""
        self.git("branch", "main", "develop")
        self.git("push", "-q", "origin", "main")
        for name in ("foo", "bar"):
            self.git("checkout", "-q", "-B", f"feature/{name}", *(["develop"] if name == "bar" else ["feature/foo"]))
            if name == "bar":
                self.commit("bar")
            self.pass_push_quiz(f"feature/{name}")
            self.git("checkout", "-q", "develop")
            self.git("merge", "-q", "--no-ff", "-m", "merge", f"feature/{name}")
            self.git("push", "-q", "origin", "develop")
        self.git("checkout", "-q", "main")
        self.assertAllowed("git merge develop")

    def test_merge_still_reviews_unquizzed_work_under_a_quizzed_branch(self):
        """The quiz on a branch doesn't cover what was on develop before it."""
        self.git("branch", "main", "develop")
        self.git("push", "-q", "origin", "main")
        self.upstream_change()
        self.git("checkout", "-q", "-b", "feature/bar", "origin/develop")
        self.commit("bar")
        self.pass_push_quiz("feature/bar")
        self.git("checkout", "-q", "main")
        diff = self.review("git merge feature/bar")
        self.assertIn("+theirs", diff)
        self.assertNotIn("+bar", diff)

    def test_rebasing_unquizzed_work_does_not_count_as_a_quiz(self):
        self.git("branch", "main", "develop")
        self.upstream_change()
        self.git("checkout", "-q", "-b", "feature/bar", "origin/develop")
        self.commit("bar")
        self.pass_push_quiz("feature/bar")
        self.git("checkout", "-q", "main")
        self.commit("on-main")
        self.git("push", "-q", "origin", "main")
        self.git("rebase", "-q", "main", "feature/bar")
        self.git("checkout", "-q", "main")
        diff = self.review("git merge feature/bar")
        self.assertIn("+theirs", diff)
        self.assertNotIn("+bar", diff)

    def test_merge_leaves_out_what_already_landed_on_the_remote_target(self):
        self.upstream_change()
        self.git("checkout", "-q", "feature/foo")
        self.git("merge", "-q", "-m", "update", "origin/develop")
        self.git("checkout", "-q", "develop")
        diff = self.review("git merge feature/foo")
        self.assertIn("+foo", diff)
        self.assertNotIn("theirs", diff)

    def test_merge_reviews_conflict_resolutions_after_a_quiz(self):
        self.quizzed_foo()
        self.git("checkout", "-q", "develop")
        (self.repo / "foo").write_text("theirs\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "conflict")
        self.git("checkout", "-q", "feature/foo")
        subprocess.run(["git", "-C", str(self.repo), "merge", "develop"], capture_output=True, env=self.env)
        (self.repo / "foo").write_text("resolved\n")
        self.git("add", ".")
        self.git("commit", "-q", "-m", "resolve")
        self.git("checkout", "-q", "develop")
        self.assertIn("+resolved", self.review("git merge feature/foo"))

    def test_markers_from_older_versions_still_work(self):
        self.quizzed_foo()
        for marker in (self.tmp / "markers").glob("*/*"):
            marker.write_text("".join(marker.read_text().splitlines(True)[:2]))
        self.git("checkout", "-q", "develop")
        self.assertAllowed("git merge feature/foo")
        self.git("checkout", "-q", "feature/foo")
        self.commit("foo2")
        self.git("checkout", "-q", "develop")
        self.assertIn("+foo2", self.review("git merge feature/foo"))

    # First push to an empty remote

    def new_repo(self, name="new", remote=True):
        self.repo = self.tmp / name
        self.run_cmd("git", "init", "-q", "-b", "main", str(self.repo))
        self.git("config", "user.name", "me")
        self.git("config", "user.email", "me@example.com")
        if remote:
            self.run_cmd("git", "init", "-q", "--bare", str(self.tmp / f"{name}.git"))
            self.git("remote", "add", "origin", str(self.tmp / f"{name}.git"))
        for n in range(7):
            self.commit(f"start{n}")

    def assertOffered(self, command="git push -u origin main"):
        result = self.hook(command)
        self.assertEqual(result.returncode, 2, command)
        self.assertIn("first push", result.stderr)
        self.assertIn("On pass: ", result.stderr)
        self.assertIn("On skip: ", result.stderr)
        return result.stderr

    def test_first_push_offers_a_quiz_or_a_skip(self):
        self.new_repo()
        output = self.assertOffered()
        diff = self.run_cmd("bash", "-c", self.line(output, "Review")).stdout
        for n in range(7):
            self.assertIn(f"+start{n}", diff)

    def test_first_push_goes_through_after_either_choice(self):
        self.env["HOME"] = str(self.tmp)
        history = self.tmp / ".proctor" / "history.jsonl"
        for choice in ("On pass", "On skip"):
            with self.subTest(choice):
                self.new_repo(choice.replace(" ", ""))
                self.run_cmd("bash", "-c", self.line(self.assertOffered(), choice))
                self.assertAllowed("git push -u origin main")
                self.assertEqual(history.exists(), choice == "On skip")
                self.git("push", "-q", "-u", "origin", "main")
                self.assertAllowed("git push")
                self.commit("later")
                output = self.hook("git push").stderr
                self.assertNotIn("On skip", output)
                diff = self.run_cmd("bash", "-c", self.line(output, "Review")).stdout
                self.assertIn("+later", diff)
                self.assertNotIn("+start", diff)
        entry = json.loads(history.read_text())
        self.assertIs(entry["skipped"], True)
        self.assertEqual(entry["commit"], self.git("rev-parse", "HEAD~1"))

    def test_commits_added_before_the_first_push_are_offered_on_their_own(self):
        self.new_repo()
        self.run_cmd("bash", "-c", self.line(self.assertOffered(), "On pass"))
        self.commit("later")
        diff = self.run_cmd("bash", "-c", self.line(self.assertOffered(), "Review")).stdout
        self.assertIn("+later", diff)
        self.assertNotIn("+start", diff)

    def test_first_push_of_several_branches_is_one_choice(self):
        self.new_repo()
        self.git("branch", "develop", "HEAD~1")
        self.git("branch", "same")
        command = "git push origin main develop same"
        self.run_cmd("bash", "-c", self.line(self.assertOffered(command), "On pass"))
        self.assertAllowed(command)

    def test_first_push_is_recognised_however_it_is_written(self):
        self.new_repo()
        url = str(self.tmp / "new.git")
        for command in ("git push", "git push origin HEAD", f"git push {url} main",
                        "git push -u origin main --force"):
            with self.subTest(command):
                self.assertOffered(command)
        self.git("checkout", "-q", "-b", "feature/foo")
        self.assertOffered("git push -u origin feature/foo")
        self.new_repo("bare", remote=False)
        self.assertOffered(f"git remote add origin {self.tmp / 'new.git'} && git push -u origin main")

    def test_choice_is_only_offered_for_an_empty_remote(self):
        # Another branch is already there, but was never fetched
        self.new_repo()
        self.git("push", "-q", str(self.tmp / "new.git"), "HEAD~1:refs/heads/other")
        self.git("checkout", "-q", "-b", "feature/foo")
        self.commit("foo")
        output = self.hook("git push -u origin feature/foo").stderr
        self.assertIn("On pass", output)
        self.assertNotIn("On skip", output)
        # A second, empty remote for work that is already compared with origin
        self.git("fetch", "-q", "origin")
        self.run_cmd("git", "init", "-q", "--bare", str(self.tmp / "second.git"))
        self.git("remote", "add", "second", str(self.tmp / "second.git"))
        self.assertNotIn("On skip", self.hook("git push second feature/foo").stderr)

    def test_manual_quiz_before_the_first_push(self):
        self.new_repo()
        output = self.context()
        self.assertTrue(output.startswith("Context: "), output)
        self.assertNotIn("On skip", output)

    def test_skips_by_choice_are_not_counted_as_quizzes(self):
        self.env["HOME"] = str(self.tmp)
        (self.tmp / ".proctor").mkdir()
        entries = [
            {"operation": "push", "questions": 2, "passed": 1, "failed": 1},
            {"operation": "push", "questions": 0, "skipped": True},
            {"operation": "push", "questions": 0, "trivial_skip": True},
        ]
        (self.tmp / ".proctor" / "history.jsonl").write_text("".join(json.dumps(e) + "\n" for e in entries))
        report = self.tmp / "report.html"
        output = self.run_cmd("python3", str(ROOT / "bin" / "proctor-summary.py"), "--html", str(report)).stdout
        self.assertIn("Total quizzes: 1 (+ 1 trivial skips, 1 skipped by choice)", output)
        self.assertIn("First-attempt pass rate: 0%", output)
        self.assertIn("skipped by choice", report.read_text())

    # Reviewing only what is new

    def test_first_review_covers_the_whole_branch_and_nothing_else(self):
        self.upstream_change()
        self.git("checkout", "-q", "-b", "feature/bar", "origin/develop")
        for n in range(7):
            self.commit(f"bar{n}")
        diff = self.review()
        for n in range(7):
            self.assertIn(f"+bar{n}", diff)
        self.assertNotIn("theirs", diff)

    def test_base_is_found_without_a_develop_branch(self):
        for name in ("main", "master"):
            with self.subTest(name):
                repo = self.tmp / name
                self.run_cmd("git", "init", "-q", "-b", name, str(repo))
                self.git("config", "user.name", "me", repo=repo)
                self.git("config", "user.email", "me@example.com", repo=repo)
                self.commit("before", repo=repo)
                self.git("update-ref", "refs/remotes/origin/other", "HEAD", repo=repo)
                self.git("checkout", "-q", "-b", "work", repo=repo)
                for n in range(7):
                    self.commit(f"new{n}", repo=repo)
                self.repo = repo
                diff = self.review()
                self.assertEqual(diff.count("+new"), 7)
                self.assertNotIn("before", diff)

    def test_next_review_covers_only_changes_since_the_last_quiz(self):
        self.git("checkout", "-q", "feature/foo")
        self.pass_push_quiz()
        self.commit("second")
        diff = self.review()
        self.assertIn("+second", diff)
        self.assertNotIn("+foo", diff)

    def test_next_review_leaves_out_upstream_changes(self):
        for update in ("merge", "rebase"):
            with self.subTest(update):
                self.git("checkout", "-q", "-B", "feature/" + update, "feature/foo")
                self.commit("own-" + update)
                self.pass_push_quiz("feature/" + update)
                self.upstream_change("theirs-" + update)
                self.git(update, "-q", "origin/develop")
                self.commit("second")
                diff = self.review()
                self.assertIn("+second", diff)
                self.assertNotIn("+theirs", diff)
                self.assertNotIn("+own", diff)

    def test_conflict_resolutions_are_reviewed(self):
        self.git("checkout", "-q", "feature/foo")
        self.commit("clash")
        self.pass_push_quiz()
        (self.other / "clash").write_text("upstream\n")
        self.git("add", ".", repo=self.other)
        self.git("commit", "-qm", "clash", repo=self.other)
        self.git("push", "-q", "origin", "develop", repo=self.other)
        self.git("fetch", "-q")
        with self.assertRaises(subprocess.CalledProcessError):
            self.git("merge", "-q", "origin/develop")
        (self.repo / "clash").write_text("resolved by hand\n")
        self.git("commit", "-qam", "resolve")
        self.assertIn("+resolved by hand", self.review())

    def test_whitespace_and_binary_changes_are_reviewed(self):
        self.git("checkout", "-q", "feature/foo")
        (self.repo / "code.py").write_text("if x:\n    a()\nb()\n")
        (self.repo / "data.bin").write_bytes(b"\0one")
        self.git("add", ".")
        self.git("commit", "-qm", "code")
        self.pass_push_quiz()
        (self.repo / "code.py").write_text("if x:\n    a()\n    b()\n")
        self.git("commit", "-qam", "indent")
        self.pass_push_quiz()
        (self.repo / "data.bin").write_bytes(b"\0two")
        self.git("commit", "-qam", "binary")
        self.assertEqual(self.hook("git push").returncode, 2)

    # Periodic quizzes

    def test_periodic_counters_restart_after_a_quiz(self):
        for variable in ("PROCTOR_COMMIT_INTERVAL", "PROCTOR_CHANGE_THRESHOLD"):
            with self.subTest(variable):
                self.git("checkout", "-q", "-B", "feature/" + variable, "feature/foo")
                self.env[variable] = "3"
                self.assertAllowed("git commit -m x")
                self.commit("a-" + variable)
                self.commit("b-" + variable)
                result = self.hook("git commit -m x")
                self.assertIn("Context: periodic checkpoint on branch", result.stderr)
                self.run_cmd("bash", "-c", self.line(result.stderr, "On pass"))
                self.assertAllowed("git commit -m x")
                self.commit("c-" + variable)
                self.assertAllowed("git commit -m x")
                self.upstream_change("t1-" + variable)
                self.upstream_change("t2-" + variable)
                self.git("merge", "-q", "--no-edit", "origin/develop")
                self.assertAllowed("git commit -m x")
                self.commit("d-" + variable)
                self.commit("e-" + variable)
                self.assertEqual(self.hook("git commit -m x").returncode, 2)
                del self.env[variable]

    # Running /proctor by hand, and logging

    def context(self):
        return self.run_cmd("bash", str(HOOK), "--context", cwd=self.repo).stdout

    def test_context_for_a_manual_quiz(self):
        self.assertIn("Nothing to review", self.context())
        self.git("checkout", "-q", "feature/foo")
        output = self.context()
        self.assertTrue(output.startswith("Context: push from branch 'feature/foo'."))
        self.run_cmd("bash", "-c", self.line(output, "On pass"))
        self.assertIn("Nothing to review", self.context())
        self.assertAllowed("git push")

    def test_log_fills_in_what_it_can(self):
        self.env["HOME"] = str(self.tmp)
        script = str(ROOT / "bin" / "proctor-log.sh")
        self.run_cmd("bash", script, '{"operation":"push","questions":1,"failed_concepts":["it\'s \\"x\\""]}', str(self.repo))
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_cmd("bash", script, "{oops")
        (line,) = (self.tmp / ".proctor" / "history.jsonl").read_text().splitlines()
        entry = json.loads(line)
        self.assertEqual(entry["repo"], str(self.repo))
        self.assertEqual(entry["branch"], "develop")
        self.assertEqual(entry["commit"], self.git("rev-parse", "HEAD"))
        self.assertRegex(entry["timestamp"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(entry["failed_concepts"], ['it\'s "x"'])

    # Helper script

    def test_merge_marker_requires_incoming_and_target(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_cmd("bash", str(WRITE_MARKER), "merge-feature--foo-into-develop", str(self.repo))

    def test_marker_script_copies_match(self):
        for name in ("proctor-write-marker.sh", "proctor-log.sh"):
            copy = ROOT / ".claude" / "hooks" / name
            self.assertEqual(copy.read_text(), (ROOT / "bin" / name).read_text())


if __name__ == "__main__":
    unittest.main()
