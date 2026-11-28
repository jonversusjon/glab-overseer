import datetime
import json
import time
import uuid
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

from profile_cli_fixture import Fixture


class ReserveTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.f = Fixture(Path(tmp.name))
        cli = self.f.bin / "codex"
        body = (
            (Path(__file__).parent / "fixtures/profile_fake_codex.py")
            .read_text()
            .split("\n", 1)[1]
        )
        cli.write_text("#!" + sys.executable + "\n" + body)
        self.args = (
            "adjudicate",
            "feature",
            "--dispute",
            "synthetic disagreement",
            "--evidence",
            "synthetic public observation",
        )
        sid = str(uuid.uuid4())
        self.f.env["CODEX_THREAD_ID"] = sid
        now = datetime.datetime.now(datetime.timezone.utc)
        directory = self.f.home / ".codex/sessions" / now.strftime("%Y/%m/%d")
        directory.mkdir(parents=True)
        self.allowance = directory / ("rollout-test-" + sid + ".jsonl")
        self.allowance.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "timestamp": now.isoformat(),
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {
                                "used_percent": 40,
                                "window_minutes": 10080,
                                "resets_at": int(time.time()) + 86400,
                            },
                            "secondary": None,
                        },
                    },
                }
            )
            + "\n"
        )
        self.calls = self.f.bin / "codex-calls"

    def test_ordinary_actions_and_invalid_reserve_request_make_no_calls(self):
        self.f.cli("next")
        self.f.cli("status")
        self.f.cli("adjudicate", "feature", "--dispute", "question", ok=False)
        self.f.cli(
            "adjudicate",
            "missing",
            "--dispute",
            "question",
            "--evidence",
            "excerpt",
            ok=False,
        )
        self.assertFalse(self.calls.exists())

    def test_bound_reserve_is_advisory(self):
        before = self.f.cli("next", "--json").stdout
        result = json.loads(self.f.cli(*self.args).stdout)
        self.assertEqual(
            result["observed"],
            {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        )
        self.assertEqual(self.f.cli("next", "--json").stdout, before)
        self.assertEqual(len(self.calls.read_text().splitlines()), 4)
        self.assertEqual(self.f.events(), [])

    def test_missing_or_empty_allowance_prevents_generation(self):
        rec = json.loads(self.allowance.read_text())
        for empty in (False, True):
            if empty:
                rec["payload"]["rate_limits"]["primary"]["used_percent"] = 100
                self.allowance.write_text(json.dumps(rec))
            else:
                self.allowance.unlink()
            self.calls.write_text("")
            resp = json.loads(self.f.cli(*self.args, ok=False).stdout)
            self.assertEqual(
                resp["category"], "quota_exhausted" if empty else "allowance_unknown"
            )
            self.assertEqual(len(self.calls.read_text().splitlines()), 3)
            self.assertEqual(self.f.events(), [])

    def test_failed_preflight_and_generation_checkpoint_without_substitution(self):
        for mode, count, category in (
            ("auth", 2, "account_auth_unverified"),
            ("quota", 4, "cli_error"),
            ("drift", 4, "unverified_route"),
            ("missing", 4, "unverified_session"),
            ("tool", 4, "unexpected_tools"),
        ):
            with self.subTest(mode=mode):
                self.f.mode(mode)
                self.calls.write_text("")
                result = json.loads(self.f.cli(*self.args, ok=False).stdout)
                self.assertEqual(result["category"], category)
                self.assertEqual(result["state"], "failed")
                self.assertNotIn("observed", result)
                self.assertEqual(len(self.calls.read_text().splitlines()), count)
                self.assertEqual(self.f.events(), [])
                self.assertFalse((self.f.bin / "traps").exists())
