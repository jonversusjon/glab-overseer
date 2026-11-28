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
            provider_bins = Path(tmp) / "tools"
            provider_bins.mkdir()
            for name in ("agy", "codex"):
                exe = provider_bins / name
                exe.write_text("#!/bin/sh\nexit 99\n")
                exe.chmod(0o700)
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
                    "--agy-executable",
                    str(provider_bins / "agy"),
                    "--codex-executable",
                    str(provider_bins / "codex"),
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
            source = launcher.read_text()
            launcher.write_text(source.replace(profile.profile_digest(), "0" * 64, 1))
            self.assertIn("routing profile digest changed", invoke("--help").stderr)
            launcher.write_text(source)
            subprocess.run(
                ["git", "-C", root, "switch", "-qc", "fixture-attached"], check=True
            )
            self.assertIn("must be detached", invoke("--help").stderr)
            subprocess.run(
                ["git", "-C", root, "checkout", "-q", "--detach", sha + "^"], check=True
            )
            self.assertIn("commit changed", invoke("--help").stderr)
            subprocess.run(
                ["git", "-C", root, "checkout", "-q", "--detach", sha], check=True
            )
            exe = provider_bins / "agy"
            saved = exe.read_bytes()
            exe.write_bytes(saved + b"\n")
            self.assertIn("pinned harness executable changed", invoke("--help").stderr)
            exe.write_bytes(saved)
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
