"""Compatibility with a legacy plan and an ordinary profiled batch dispatch."""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
from unittest import mock

from test_u4 import SlurmCase, SLURM, make_plan
from overseer import approval, cli, paths, profile


class ProfileSchedulerTests(SlurmCase):
    def test_legacy_resume_and_profiled_job_submission(self):
        root = Path(self.root)
        def command(*args):
            console = io.StringIO()
            with contextlib.redirect_stdout(console):
                self.assertEqual(cli.main(["--root", self.root, *args]), 0)
            return console.getvalue()

        command("status")
        command("next", "--json")
        command("report", "--public", "--out", str(root / "legacy-report"))
        original = (root / ".overseer/plans/sl/approval.json").read_bytes()
        plan = make_plan("profile-job", 1)
        plan.update(routing_profile="zf1-annot", slurm=dict(SLURM))
        with profile.use_profile("zf1-annot"):
            approval.approve_plan(self.root, plan, "synthetic-tester")
            state = Path(paths.state_dir(self.root))
            for name in ("survey.json", "handshake.json"):
                shutil.copyfile(root / ".overseer" / name, state / name)
            shutil.copytree(root / ".overseer/handshake", state / "handshake")
        with mock.patch.dict(os.environ, {"OVERSEER_DISABLE_SLURM": "0"}):
            result = json.loads(
                command("--routing-profile", "zf1-annot", "dispatch", "--unit", "j1")
            )
        self.assertEqual(result["unit"], "j1")
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("--partition batch-cpu", self.calls()[0])
        self.assertEqual(
            original, (root / ".overseer/plans/sl/approval.json").read_bytes()
        )
        command("next", "--json")
