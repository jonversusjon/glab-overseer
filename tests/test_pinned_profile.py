"""Exercise the installed launcher and reject tracked, ignored and profile-input drift."""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import helpers
from overseer import profile


class PinnedProfileTests(unittest.TestCase):
    def test_detached_profile_and_executable_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "release"
            launcher = Path(tmp) / "private" / "overseer"
            subprocess.run(
                ["git", "clone", "--quiet", "--no-checkout", helpers.REPO, str(root)],
                check=True,
            )
            sha = subprocess.check_output(
                ["git", "-C", helpers.REPO, "rev-parse", "HEAD"], text=True
            ).strip()
            subprocess.run(
                ["git", "-C", str(root), "checkout", "--quiet", "--detach", sha],
                check=True,
            )
            scripts = root / "skills/glab-overseer/scripts"
            subprocess.run(
                [
                    sys.executable,
                    "-ISB",
                    str(scripts / "pinned_profile.py"),
                    "--checkout",
                    str(root),
                    "--commit",
                    sha,
                    "--profile-digest",
                    profile.profile_digest(),
                    "--output",
                    str(launcher),
                ],
                check=True,
            )

            def invoke(*args):
                return subprocess.run(
                    [str(launcher), *args], cwd=tmp, capture_output=True, text=True
                )

            self.assertEqual(invoke("--help").returncode, 0)
            for flag in ("--routing-profile=zf1-annot", "--routing=zf1-annot"):
                self.assertIn("fixes the routing profile", invoke(flag, "next").stderr)
            tracked = scripts / "overseer/routes.py"
            original = tracked.read_bytes()
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(root),
                    "update-index",
                    "--assume-unchanged",
                    str(tracked.relative_to(root)),
                ],
                check=True,
            )
            tracked.write_bytes(original + b"\n")
            self.assertIn("contents changed", invoke("--help").stderr)
            tracked.write_bytes(original)
            cache = scripts / "__pycache__"
            cache.mkdir()
            (cache / "fake.pyc").write_bytes(b"unused")
            self.assertIn("unexpected file", invoke("--help").stderr)
