"""Tests for publish.sh and its Slack messages. npm, curl and the Keychain are
replaced with stand-ins, so nothing is published or posted."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEBHOOK = "https://hooks.slack.com/services/T000/B000/not-a-real-secret"

STANDINS = {
    "npm": 'echo "npm $*" >> "$LOG/npm"; exit "${NPM_STATUS:-0}"',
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
        for args in (["init", "-q"], ["add", "."],
                     ["-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "x"]):
            subprocess.run(["git", *args], cwd=self.repo, check=True)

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
        self.assertEqual(self.logged("npm"), "npm publish\n")
        self.assertEqual(
            self.message(),
            "✅ *proctor-skill* · 1.2.3 published to npm · "
            "<https://www.npmjs.com/package/proctor-skill/v/1.2.3|view on npm>")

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
