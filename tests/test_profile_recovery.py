"""Recovery through fresh CLI processes. Every provider invocation is a local recorder."""

import hashlib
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
        self.assertEqual(self.f.cli("dispatch", "--after-quota").stdout, "")
        refused = self.f.cli("dispatch", "--unit", "feature", ok=False)
        self.assertIn("explicit same-task recovery required", refused.stderr)
        self.assertIn("explicit same-task recovery required", self.fix(ok=False).stderr)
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

    def test_failed_author_retry_hits_cap(self):
        self.f.mode("auth")
        self.author()
        self.f.cli("dispatch", "--unit", "feature", "--after-quota")
        self.f.wait_exit(attempt=2)
        count = len(self.f.events())
        self.assertIn(
            "attempts cap",
            self.f.cli(
                "dispatch", "--unit", "feature", "--after-quota", ok=False
            ).stderr,
        )
        self.assertEqual(len(self.f.events()), count)
        self.assert_routes(2)

    def test_failed_fixer_retry_hits_cap(self):
        self.failed_fixer()
        seq = json.loads(self.fix("--after-quota").stdout)["invocation"]
        self.f.wait_exit("fixer", seq=seq)
        count = len(self.f.events())
        self.assertIn("attempts cap", self.fix("--after-quota", ok=False).stderr)
        self.assertEqual(len(self.f.events()), count)
        self.assert_routes(3)

    def test_author_retry_refuses_different_persisted_task_or_model(self):
        self.f.mode("auth")
        inv = self.author()
        count = len(self.f.events())
        files = [
            inv / n
            for n in ("task.md", "intent.json", "profile_state.json", "checkpoint.json")
        ]
        saved = [f.read_bytes() for f in files]
        for field in ("task", "model"):
            with self.subTest(field=field):
                intent, state, cp = [json.loads(raw) for raw in saved[1:]]
                if field == "task":
                    files[0].write_bytes(b"different author task")
                    intent["task_sha256"] = hashlib.sha256(
                        files[0].read_bytes()
                    ).hexdigest()
                else:
                    intent["model"] = cp["model"] = state["requested"]["model"] = (
                        "gemini-4-carbon-high"
                    )
                    state["checkpoint"] = cp
                for path, obj in zip(files[1:], (intent, state, cp)):
                    path.write_text(json.dumps(obj))
                res = self.f.cli(
                    "dispatch", "--unit", "feature", "--after-quota", ok=False
                )
                self.assertIn("preserve the failed worker", res.stderr)
                for path, raw in zip(files, saved):
                    path.write_bytes(raw)
                self.assertEqual(len(self.f.events()), count)
                self.assertFalse((self.f.state / "attempts/a2").exists())

    def test_damaged_terminal_records_never_resume_or_start_review(self):
        self.f.mode("auth")
        inv = self.author()
        count = len(self.f.events())
        for name, replacement in (
            ("checkpoint.json", None),
            ("profile_state.json", "{"),
            ("exit.json", None),
            ("task.md", "different"),
            ("checkpoint.json", "{}"),
            ("intent.json", None),
        ):
            with self.subTest(record=name, replacement=replacement):
                path = inv / name
                before = path.read_bytes()
                if replacement is None:
                    path.unlink()
                else:
                    path.write_text(replacement)
                try:
                    self.f.cli(
                        "dispatch", "--unit", "feature", "--after-quota", ok=False
                    )
                    self.f.cli("review", "feature", ok=False)
                    self.assertEqual(len(self.f.events()), count)
                finally:
                    path.write_bytes(before)

    def test_nonretryable_worker_calls_for_owner_split(self):
        self.answer.write_text("not a patch")
        self.author()
        detail = json.loads(self.f.cli("next", "--json").stdout)[0]["detail"]
        self.assertIn("owner-directed plan split", detail)
        count = len(self.f.events())
        res = self.f.cli("dispatch", "--unit", "feature", "--after-quota", ok=False)
        self.assertIn("owner-directed plan split", res.stderr)
        self.assertEqual(len(self.f.events()), count)

    def assert_routes(self, count):
        calls = model_calls(self.f)
        self.assertEqual(len(calls), count)
        for event in calls:
            args = event["args"]
            self.assertEqual(args[args.index("--model") + 1], "gemini-4-neon-high")
            self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertFalse((self.f.bin / "traps").exists())
