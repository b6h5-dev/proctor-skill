"""Tests for publish.sh and its Slack messages. npm, gh, curl and the Keychain
are replaced with stand-ins, so nothing is published or posted."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBHOOK = "https://hooks.slack.com/services/T000/B000/not-a-real-secret"

STANDINS = {
    "npm": '''
echo "npm $*" >> "$LOG/npm"
case "$1" in
  whoami) exit "${WHOAMI_STATUS:-0}" ;;
  version) printf '{"name":"proctor-skill","version":"%s"}' "$2" > package.json ;;
  publish) exit "${NPM_STATUS:-0}" ;;
esac''',
    "gh": '''
echo "gh $*" >> "$LOG/gh"
case "$1 $2" in
  "release view") [ -f "$LOG/release" ] ;;
  "release create")
    [ "${GH_STATUS:-0}" = 0 ] || exit "$GH_STATUS"
    echo "$*" > "$LOG/release"
    cat > "$LOG/notes" ;;
esac''',
    "security": '[ -n "$WEBHOOK" ] && echo "$WEBHOOK"',
    "sleep": 'echo "$1" >> "$LOG/sleep"',
    "curl": '''
case "$*" in
  *registry.npmjs.org*)
    echo "$*" >> "$LOG/registry"
    [ "$(wc -l < "$LOG/registry")" -gt "${NOT_LIVE_CHECKS:-0}" ] || exit 22 ;;
  *)
    cat > "$LOG/slack-config"
    printf '%s\\n' "$@" > "$LOG/slack-args"
    printf '%s' "${SLACK_CODE:-200}" ;;
esac''',
}


class PublishTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.repo, self.bin, self.log = (os.path.join(self.dir, d) for d in ("repo", "bin", "log"))
        for d in (self.repo, self.bin, self.log):
            os.mkdir(d)
        for name, body in STANDINS.items():
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write("#!/bin/bash\n" + body + "\n")
            os.chmod(path, 0o755)
        for name in ("publish.sh", "notify_slack.sh"):
            shutil.copy(os.path.join(REPO, name), self.repo)
        with open(os.path.join(self.repo, "package.json"), "w") as f:
            json.dump({"name": "proctor-skill", "version": "1.2.3"}, f)
        with open(os.path.join(self.repo, "CHANGELOG.md"), "w") as f:
            f.write("# Changelog\n\n## 1.2.4\n\n- newer\n\n## 1.2.3\n\n- `this` one\n\n## 1.2.2\n\n- older\n")
        remote = os.path.join(self.dir, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", remote], check=True)
        for args in (["init", "-q", "-b", "main"], ["config", "user.name", "t"],
                     ["config", "user.email", "t@example.com"], ["remote", "add", "origin", remote],
                     ["add", "."], ["commit", "-qm", "x"], ["push", "-q", "-u", "origin", "main"]):
            self.git(*args)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    def published(self):
        return "npm publish\n" in self.logged("npm")

    def assertReleased(self, version):
        """main and the tag are on the remote, and the GitHub release exists."""
        head = self.git("rev-parse", "HEAD")
        remote = dict(reversed(x.split("\t")) for x in self.git("ls-remote", "origin").splitlines())
        self.assertEqual(remote["refs/heads/main"], head)
        self.assertEqual(remote[f"refs/tags/{version}"], head)
        self.assertIn(f"release create {version} ", self.logged("release"))

    def assertRefused(self, reason, *args, **env):
        result = self.run_script("publish.sh", *args, **env)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)
        self.assertFalse(self.published())
        self.assertEqual(self.logged("release"), "")
        self.assertIsNone(self.message())

    def run_script(self, *args, **env):
        return subprocess.run(
            ["bash", *args], cwd=self.repo, capture_output=True, text=True,
            env={**os.environ, "PATH": self.bin + ":" + os.environ["PATH"],
                 "LOG": self.log, "WEBHOOK": WEBHOOK, **env})

    def logged(self, name):
        try:
            with open(os.path.join(self.log, name)) as f:
                return f.read()
        except FileNotFoundError:
            return ""

    def message(self):
        for line in self.logged("slack-args").splitlines():
            if line.startswith("{"):
                return json.loads(line)["text"]
        return None

    def test_announces_a_published_version(self):
        result = self.run_script("publish.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(self.published())
        self.assertEqual(
            self.message(),
            "✅ *proctor-skill* · 1.2.3 published to npm · "
            "<https://www.npmjs.com/package/proctor-skill/v/1.2.3|view on npm>")

    def test_bumps_tags_pushes_and_creates_the_release(self):
        result = self.run_script("publish.sh", "1.2.4")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("log", "-1", "--format=%s"), "Bump version to 1.2.4")
        self.assertReleased("1.2.4")
        self.assertEqual(self.logged("notes").strip(), "- newer")

    def test_release_notes_are_only_that_versions_section(self):
        self.run_script("publish.sh")
        self.assertReleased("1.2.3")
        self.assertEqual(self.logged("notes").strip(), "- `this` one")

    def test_failed_publish_leaves_nothing_public_and_can_be_retried(self):
        self.assertEqual(self.run_script("publish.sh", "1.2.4", NPM_STATUS="7").returncode, 7)
        self.assertEqual(self.logged("release"), "")
        self.assertNotIn("1.2.4", self.git("ls-remote", "origin"))
        self.assertNotEqual(self.git("rev-parse", "origin/main"), self.git("rev-parse", "HEAD"))
        self.assertEqual(self.run_script("publish.sh", "1.2.4").returncode, 0)
        self.assertReleased("1.2.4")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "2")

    def test_retry_after_a_github_failure_does_not_publish_again(self):
        result = self.run_script("publish.sh", "1.2.4", GH_STATUS="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("bash publish.sh 1.2.4", result.stderr)
        self.assertIn("1.2.4 published", self.message())
        os.remove(os.path.join(self.log, "npm"))
        self.assertEqual(self.run_script("publish.sh", "1.2.4").returncode, 0)
        self.assertFalse(self.published())
        self.assertReleased("1.2.4")

    def test_retry_after_a_failed_push(self):
        hook = os.path.join(self.dir, "remote.git", "hooks", "pre-receive")
        with open(hook, "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        os.chmod(hook, 0o755)
        self.assertEqual(self.run_script("publish.sh", "1.2.4").returncode, 1)
        self.assertEqual(self.logged("release"), "")
        os.remove(hook)
        self.assertEqual(self.run_script("publish.sh", "1.2.4").returncode, 0)
        self.assertReleased("1.2.4")
        self.assertEqual(self.logged("npm").count("npm publish"), 1)

    def test_refuses_to_start_when_something_is_missing(self):
        self.assertRefused("no notes", "1.2.5")
        self.assertRefused("not a version", "v1.2.4")
        self.assertRefused("npm login", "1.2.4", WHOAMI_STATUS="1")
        self.assertEqual(self.git("rev-list", "--count", "HEAD"), "1")

    def test_refuses_commits_that_were_not_pushed(self):
        """They would reach main without proctor's quiz."""
        self.git("commit", "-q", "--allow-empty", "-m", "unreviewed")
        self.assertRefused("Push main first", "1.2.4")

    def test_refuses_when_not_on_an_up_to_date_main(self):
        self.git("commit", "-q", "--allow-empty", "-m", "theirs")
        self.git("push", "-q", "origin", "main")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.assertRefused("behind", "1.2.4")
        self.git("checkout", "-q", "-b", "feature/foo")
        self.assertRefused("main", "1.2.4")

    def test_refuses_a_version_that_was_already_released(self):
        self.git("tag", "1.2.3")
        self.git("commit", "-q", "--allow-empty", "-m", "later")
        self.git("push", "-q", "origin", "main")
        self.assertRefused("already released")

    def test_waits_until_npm_has_validated_it(self):
        self.run_script("publish.sh", NOT_LIVE_CHECKS="3")
        self.assertEqual(len(self.logged("sleep").splitlines()), 3)
        self.assertIn("1.2.3 published", self.message())

    def test_gives_up_waiting_without_failing_or_announcing(self):
        result = self.run_script("publish.sh", NOT_LIVE_CHECKS="1000")
        self.assertEqual(result.returncode, 0)
        self.assertIsNone(self.message())
        self.assertIn("./notify_slack.sh published 1.2.3", result.stderr)

    def test_announces_a_failure_and_keeps_its_exit_status(self):
        result = self.run_script("publish.sh", NPM_STATUS="7")
        self.assertEqual(result.returncode, 7)
        self.assertIn("❌ *proctor-skill* · publishing 1.2.3", self.message())
        self.assertNotIn("Done!", result.stdout)

    def test_slack_problems_do_not_fail_the_publish(self):
        for env in ({"WEBHOOK": ""}, {"WEBHOOK": "https://example.com/x"}, {"SLACK_CODE": "404"}):
            with self.subTest(env):
                result = self.run_script("publish.sh", **env)
                self.assertEqual(result.returncode, 0)
                self.assertIn("Slack: not sent", result.stderr)

    def test_webhook_url_stays_secret(self):
        result = self.run_script("publish.sh")
        self.assertIn(WEBHOOK, self.logged("slack-config"))
        self.assertNotIn("hooks.slack.com", self.logged("slack-args") + result.stdout + result.stderr)

    def test_test_message(self):
        self.assertEqual(self.run_script("notify_slack.sh", "test").returncode, 0)
        self.assertIn("Test message", self.message())
        self.assertEqual(self.run_script("notify_slack.sh", "test", SLACK_CODE="404").returncode, 1)
        self.assertEqual(self.run_script("notify_slack.sh").returncode, 1)


if __name__ == "__main__":
    unittest.main()
