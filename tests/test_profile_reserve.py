import datetime
import json
import time
import uuid
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import helpers
from overseer import reserve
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
        self.assertEqual(
            json.loads(Path(result["advice_file"]).read_text())["advice"],
            "Synthetic advice.",
        )
        self.assertTrue(Path(result["checkpoint_file"]).is_file())
        out = self.f.root.parent / "public"
        self.f.cli("report", "--public", "--out", str(out))
        report = (out / "report.md").read_text()
        self.assertIn("gpt-6.2-sol", report)
        self.assertNotIn("Synthetic advice.", report)
        self.assertNotIn("adjudications/", report)
        self.assertEqual(self.f.cli("next", "--json").stdout, before)
        self.assertEqual(len(self.calls.read_text().splitlines()), 4)
        self.assertEqual(self.f.events(), [])

    def test_public_report_preserves_each_known_reserve_failure(self):
        self.f.mode("two_messages")
        res = json.loads(self.f.cli(*self.args, ok=False).stdout)
        self.assertEqual(res["category"], "missing_advice")
        original = Path(res["checkpoint_file"])
        checkpoint = json.loads(original.read_text())
        for index, category in enumerate(sorted(reserve.RESERVE_FAILURES), start=1):
            other = original.parent.parent / ("%032x" % index)
            other.mkdir()
            (other / "checkpoint.json").write_text(
                json.dumps(dict(checkpoint, category=category))
            )
        out = self.f.root.parent / "public-failures"
        self.f.cli("report", "--public", "--out", str(out))
        report = json.loads((out / "report.json").read_text())
        rows = report["plans"][0]["units"][0]["advisories"]
        self.assertEqual({r["category"] for r in rows}, set(reserve.RESERVE_FAILURES))
        for r in rows:
            self.assertIsNone(r["observed_planner"])
        for category in reserve.RESERVE_FAILURES:
            self.assertIn("category " + category, (out / "report.md").read_text())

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

    def test_stale_malformed_and_secondary_allowance_block_generation(self):
        raw = self.allowance.read_text()
        now = datetime.datetime.now(datetime.timezone.utc)
        for case in ("old", "future", "expired", "secondary", "depleted", "bad_row"):
            with self.subTest(case=case):
                rec = json.loads(raw)
                limits = rec["payload"]["rate_limits"]
                if case in ("old", "future"):
                    offset = -600 if case == "old" else 600
                    rec["timestamp"] = (
                        now + datetime.timedelta(seconds=offset)
                    ).isoformat()
                elif case == "expired":
                    limits["primary"]["resets_at"] = int(time.time()) - 1
                elif case in ("depleted", "secondary"):
                    limits["secondary"] = dict(
                        limits["primary"],
                        used_percent=100 if case == "depleted" else None,
                    )
                else:
                    rec = []
                self.allowance.write_text(json.dumps(rec))
                self.calls.write_text("")
                resp = json.loads(self.f.cli(*self.args, ok=False).stdout)
                self.assertEqual(
                    resp["category"],
                    "quota_exhausted" if case == "depleted" else "allowance_unknown",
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
            ("bad_catalog", 3, "route_unavailable"),
            ("two_messages", 4, "missing_advice"),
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
