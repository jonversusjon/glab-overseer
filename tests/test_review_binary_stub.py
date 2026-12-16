"""review_diff: text files reach the reviewer in full, binary files only as a stub line (no bytes)."""
import hashlib
import os
import subprocess
import unittest

import helpers  # noqa: F401  (puts the scripts directory on sys.path)
from overseer import review


def _git(cwd, *args):
    return subprocess.run(["git", "-C", cwd] + list(args), check=True, capture_output=True, text=True).stdout.strip()


class ReviewDiffBinaryStub(helpers.TmpCase):
    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "figs"))
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.email", "t@example.invalid")
        _git(self.repo, "config", "user.name", "t")
        self.png_old = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 40
        self.write("figs/keep.png", self.png_old)
        self.gone = b"\x00\x01binary\x00" * 50
        self.write("figs/gone.png", self.gone)
        self.write("src/a.py", b"x = 1\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.png_new = b"\x89PNG\r\n\x1a\n" + bytes(reversed(range(256))) * 60
        self.png_add = b"\x89PNG\r\n\x1a\n\x00\xff" * 300
        self.write("figs/keep.png", self.png_new)
        self.write("figs/new plot.png", self.png_add)
        os.remove(os.path.join(self.repo, "figs/gone.png"))
        self.write("src/a.py", b"x = 2\n")
        self.write("src/b.md", b"# notes\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "cand")
        self.cand = _git(self.repo, "rev-parse", "HEAD")

    def write(self, rel, data):
        p = os.path.join(self.repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)

    def test_text_diff_kept_and_binaries_stubbed(self):
        d = review.review_diff(self.repo, self.base, self.cand)
        self.assertIn("-x = 1", d)
        self.assertIn("+x = 2", d)
        self.assertIn("+# notes", d)
        self.assertNotIn("PNG\r\n", d)
        self.assertNotIn("\x00", d)
        self.assertNotIn("GIT binary patch", d)
        self.assertIn("Binary file figs/keep.png: modified; bytes at base %d, at candidate %d; sha256 at candidate %s"
                      % (len(self.png_old), len(self.png_new), hashlib.sha256(self.png_new).hexdigest()), d)
        self.assertIn("Binary file figs/new plot.png: added; bytes at base absent, at candidate %d; sha256 at candidate %s"
                      % (len(self.png_add), hashlib.sha256(self.png_add).hexdigest()), d)
        self.assertIn("Binary file figs/gone.png: deleted; bytes at base %d, at candidate absent; sha256 at candidate absent" % len(self.gone), d)

    def test_input_size_no_longer_scales_with_binary_bytes(self):
        self.write("figs/huge.png", b"\x89PNG\r\n\x1a\n" + os.urandom(400000))
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "huge")
        head = _git(self.repo, "rev-parse", "HEAD")
        self.assertLess(len(review.review_diff(self.repo, self.base, head)), 5000)

    def test_text_only_change_matches_plain_text_diff(self):
        self.write("src/a.py", b"x = 3\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "text only")
        head = _git(self.repo, "rev-parse", "HEAD")
        plain = subprocess.run(["git", "-C", self.repo, "diff", "--text", "--no-ext-diff", "--no-textconv", "--no-color",
                                self.cand, head], check=True, capture_output=True, text=True).stdout
        self.assertEqual(review.review_diff(self.repo, self.cand, head), plain)

    def test_diff_attribute_cannot_hide_a_text_change(self):
        info = os.path.join(self.repo, _git(self.repo, "rev-parse", "--git-path", "info/attributes"))
        os.makedirs(os.path.dirname(info), exist_ok=True)
        with open(info, "w") as f:
            f.write("src/a.py -diff\nsrc/b.md binary\n")
        d = review.review_diff(self.repo, self.base, self.cand)
        self.assertIn("+x = 2", d)
        self.assertIn("+# notes", d)
        self.assertNotIn("Binary file src/", d)
        self.assertNotIn("Binary files a/", d)

    def test_default_review_uses_review_diff(self):
        with open(os.path.join(helpers.SCRIPTS, "overseer", "review.py"), encoding="utf-8") as f:
            src = f.read()
        self.assertIn("diff = review_diff(wt, _diff_base(adir, j), cand)", src)
        self.assertNotIn('"--no-color", _diff_base(adir, j), cand)', src)

if __name__ == "__main__":
    unittest.main()
