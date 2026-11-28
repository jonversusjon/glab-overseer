"""Recovery through fresh CLI processes. Every provider invocation is a local recorder."""

import json
import tempfile
import unittest
from pathlib import Path

from profile_cli_fixture import Fixture, model_calls, patch


class WorkerRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(Path(tmp.name))
        self.answer = self.f.bin / "answer"
        self.answer.write_text(patch("hello.txt", "before", "after"))
        self.prompt = Path(tmp.name) / "fix.txt"
        self.prompt.write_text("Add a blank line after the word after.")

    def stopped(self):
        actions = json.loads(self.f.cli("next", "--json").stdout)
        self.assertIn(("feature", "stop"), [(a["unit"], a["action"]) for a in actions])

    def fix(self, *options, ok=True):
        return self.f.cli(
            "fix", "feature", "--prompt-file", str(self.prompt), *options, ok=ok
        )

    def author(self):
        self.f.cli("dispatch", "--unit", "feature")
        return self.f.wait_exit()

    def failed_fixer(self):
        self.author()
        self.f.cli("judge", "feature")
        self.f.mode("auth")
        self.fix()
        first = self.f.wait_exit("fixer")
        self.assertNotEqual(json.loads((first / "exit.json").read_text())["rc"], 0)
        return first

    def test_author_auth_preserves_task_and_route_across_restart(self):
        self.f.mode("auth")
        first = self.author()
        self.stopped()
        before = len(self.f.events())
        self.f.cli("dispatch", "--after-quota", ok=None)
        self.f.cli("dispatch", "--unit", "feature", ok=False)
        self.fix(ok=False)
        self.assertEqual(len(self.f.events()), before)
        self.f.mode("ok")
        self.f.cli("dispatch", "--unit", "feature", "--after-quota")
        retry = self.f.wait_exit(attempt=2)
        self.assertEqual(
            (first / "task.md").read_bytes(), (retry / "task.md").read_bytes()
        )
        self.f.cli("judge", "feature")
        self.assert_routes(2)

    def test_fixer_auth_refuses_ordinary_dispatch_and_changed_task(self):
        first = self.failed_fixer()
        self.stopped()
        before = len(self.f.events())
        self.f.cli("dispatch", "--unit", "feature", "--after-quota", ok=False)
        self.fix(ok=False)
        self.prompt.write_text("A different task.")
        self.fix("--after-quota", ok=False)
        self.assertEqual(len(self.f.events()), before)
        self.assertFalse((self.f.state / "attempts/a2").exists())
        self.assertEqual((first / "checkpoint.json").is_file(), True)

    def test_explicit_fixer_retry_is_judged_and_independently_reviewed(self):
        first = self.failed_fixer()
        self.f.mode("ok")
        self.answer.write_text(
            "diff --git a/hello.txt b/hello.txt\n--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1,2 @@\n after\n+\n"
        )
        launch = json.loads(self.fix("--after-quota").stdout)
        retry = self.f.wait_exit("fixer", seq=launch["invocation"])
        self.assertEqual(
            (first / "task.md").read_bytes(), (retry / "task.md").read_bytes()
        )
        result = json.loads(self.f.cli("judge", "feature").stdout)
        self.assertEqual(result["execution"]["invocation"], retry.name)
        self.assertEqual(result["status"], "DONE")
        self.assert_routes(3)
        self.answer.write_text(json.dumps({"verdict": "PASS", "findings": []}))
        self.f.cli("review", "feature")
        self.f.cli("dispositions", "feature", "--state")
        calls = len(self.f.events())
        intent_file = retry / "intent.json"
        intent = json.loads(intent_file.read_text())
        del intent["retry_of"]
        intent_file.write_text(json.dumps(intent))
        self.f.cli("dispositions", "feature", "--state", ok=False)
        self.f.cli("review", "feature", ok=False)
        self.assertEqual(len(self.f.events()), calls)

    def assert_routes(self, count):
        calls = model_calls(self.f)
        self.assertEqual(len(calls), count)
        for event in calls:
            args = event["args"]
            self.assertEqual(args[args.index("--model") + 1], "gemini-4-neon-high")
            self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertFalse((self.f.bin / "traps").exists())
