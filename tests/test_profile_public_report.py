"""Check the public JSON and Markdown from an ordinary successful profiled unit."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import unittest
from profile_cli_fixture import Fixture, patch


class PublicRouteTests(unittest.TestCase):
    def test_worker_and_reviewer(self):
        with TemporaryDirectory(prefix="public-route-check-") as td:
            d = Path(td)
            f = Fixture(d)
            (f.bin / "answer").write_text(patch("hello.txt", "before", "after"))
            f.cli("dispatch", "--unit", "feature")
            worker = f.wait_exit()
            f.cli("judge", "feature")
            (f.bin / "answer").write_text(
                json.dumps({"verdict": "PASS", "findings": []})
            )
            f.cli("review", "feature")
            path = worker / "profile_state.json"
            rec = json.loads(path.read_text())
            rec["observed"]["unexpected_private_field"] = "private-route-canary"
            rec["private_test_key"] = "private-route-canary"
            path.write_text(json.dumps(rec))
            out = d / "public"
            f.cli("report", "--public", "--out", str(out))
            for name in ("report.md", "report.json"):
                doc = (out / name).read_text()
                for needle in (
                    "private-route-canary",
                    str(d),
                    rec["session_id"],
                    "ANTHROPIC_API_KEY",
                ):
                    assert needle not in doc, (name, "private field leaked")
                for needle in (
                    "gemini-4-neon-high",
                    "claude-sonnet-5-5-high",
                    "agy",
                    "high",
                ):
                    assert needle in doc, (name, "missing", needle)
            rd_path = f.state / "attempts/a1/reviews/r1/round.json"
            rd = json.loads(rd_path.read_text())
            rd["calls"][-1]["observed"] = {"response_model": "private-model-canary"}
            rd["calls"][-1]["selected"] = None
            rd["calls"][-1]["category"] = "model_service_error"
            rd_path.write_text(json.dumps(rd))
            rec["category"] = "private-worker-canary"
            path.write_text(json.dumps(rec))
            f.cli("report", "--public", "--out", str(out))
            public = json.loads((out / "report.json").read_text())
            attempt = public["plans"][0]["units"][0]["attempts"][0]
            reviewer = attempt["reviews"][0]
            self.assertIsNone(reviewer["reviewer_model"])
            self.assertIsNone(reviewer["routing"][0]["observed_response"])
            self.assertEqual(reviewer["routing"][0]["category"], "model_service_error")
            self.assertEqual(attempt["routing"][0]["category"], "other_failure")
            for name in ("report.md", "report.json"):
                self.assertNotIn("private-model-canary", (out / name).read_text())
                self.assertNotIn("private-worker-canary", (out / name).read_text())
