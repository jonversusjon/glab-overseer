import json
import os
import tempfile
import unittest

import helpers
from overseer import execution as X, profile_review, routes


class ProfileReviewTerminalTests(unittest.TestCase):
    def _make_invocation(self, tmpdir, *, write_checkpoint=True, write_exit=True, rc=0):
        route = routes.resolve("feature")
        inv_path = os.path.join(tmpdir, "001-author")
        os.makedirs(inv_path)
        sid = "sess-1"
        chk = {
            "version": 1,
            "profile": "default",
            "plan_id": "plan-1",
            "unit_id": "unit-1",
            "attempt": 1,
            "kind": "author",
            "role": "feature",
            "harness": route.harness,
            "model": route.model,
            "effort": route.effort,
            "same_route_only": True,
            "fallback_allowed": False,
            "elapsed_seconds": 1.25,
            "time": "2026-01-01T00:00:00Z",
            "state": "completed",
            "retry_same_route": False,
            "category": None,
            "outcome": "success",
            "reason": None,
            "session_id": sid,
        }
        argv = ["agent", "--run"]
        intent = {
            "token": "tok-1",
            "argv": argv,
            "argv_sha256": X.argv_digest(argv),
            "kind": "author",
            "backend": "local",
            "run_sh": os.path.join(inv_path, "run.sh"),
        }
        with open(os.path.join(inv_path, "intent.json"), "w", encoding="utf-8") as fh:
            json.dump(intent, fh)
        if write_checkpoint:
            with open(os.path.join(inv_path, "checkpoint.json"), "w", encoding="utf-8") as fh:
                json.dump(chk, fh)
        if write_exit:
            ex = {
                "token": intent["token"],
                "argv_sha256": intent["argv_sha256"],
                "rc": rc,
                "signal": None,
            }
            with open(os.path.join(inv_path, "exit.json"), "w", encoding="utf-8") as fh:
                json.dump(ex, fh)
        ps = {"ok": True, "category": None, "outcome": "success"}
        ident = {"profile": "default"}
        return (ps, chk, inv_path, "plan-1", "unit-1", 1, "author", ident, "feature", route, True, sid)

    def test_missing_checkpoint_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            args = self._make_invocation(tmpdir, write_checkpoint=False)
            err = profile_review._validate_author_checkpoint(*args)
            self.assertIsNotNone(err)

    def test_missing_exit_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            args = self._make_invocation(tmpdir, write_exit=False)
            err = profile_review._validate_author_checkpoint(*args)
            self.assertIsNotNone(err)

    def test_nonzero_rc_rejected(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            args = self._make_invocation(tmpdir, rc=1)
            err = profile_review._validate_author_checkpoint(*args)
            self.assertIsNotNone(err)

    def test_valid_terminal_evidence_accepted(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            args = self._make_invocation(tmpdir)
            err = profile_review._validate_author_checkpoint(*args)
            self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main()
