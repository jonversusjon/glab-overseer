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
