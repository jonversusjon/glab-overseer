import hashlib
import os
import unittest

import helpers  # noqa: F401  (puts the scripts directory on sys.path)
from overseer import profile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "skills", "glab-overseer", "scripts")
BASE_DIGEST = "65478fcfef501980cb3d6ca7e68a4a11a3106f6a49a15a026a17c1341b441bab"


class CompatTests(unittest.TestCase):
    def test_zf1_annot_profile_digest_matches_base(self):
        self.assertEqual(profile.profile_digest("zf1-annot"), BASE_DIGEST)

    def test_agy_model_work_leaves_routing_and_profile_modules_unchanged(self):
        import subprocess
        names = ["routes.py", "pinned_profile.py"]
        listed = subprocess.run(["git", "-C", ROOT, "ls-files", "skills/glab-overseer/scripts"],
                                capture_output=True, text=True, check=True).stdout.split()
        names = [n for n in listed if os.path.basename(n) in names or os.path.basename(n).startswith("profile")]
        self.assertTrue(names)
        base = subprocess.run(["git", "-C", ROOT, "cat-file", "-t", "3ef813e"], capture_output=True, text=True)
        if base.returncode != 0:
            self.skipTest("base commit not available in this checkout")
        diff = subprocess.run(["git", "-C", ROOT, "diff", "--name-only", "3ef813e", "--"] + names,
                              capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(diff, [])


if __name__ == "__main__":
    unittest.main()
