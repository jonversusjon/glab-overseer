import unittest

import helpers  # noqa: F401  (puts the scripts directory on sys.path)
from overseer import models


def entries(*ids):
    return models.parse_listing("Fetching available models...\n" + "".join("%s\t%s\n" % (i, i) for i in ids))


MANY = ("gemini-4-argon-high", "gemini-3.8-hydrogen-high", "gemini-4-hydrogen-high",
        "gemini-4.1-hydrogen-high", "gemini-4.2-hydrogen-low", "gemini-4.2-hydrogen-medium",
        "claude-opus-5-5-high")


class ReviewIsNewestHydrogenHigh(unittest.TestCase):
    def test_default_review_is_newest_hydrogen_high(self):
        self.assertEqual(models.resolve_google(entries(*MANY))["review"], "gemini-4.1-hydrogen-high")

    def test_every_google_code_mode_reviews_with_hydrogen(self):
        for code in ("hydrogen", "carbon", "orchestrator"):
            ids = MANY + ("gemini-4-carbon-high", "gemini-pro-orchestrator")
            self.assertEqual(models.resolve_google(entries(*ids), code)["review"], "gemini-4.1-hydrogen-high", code)

    def test_claude_host_record_names_hydrogen_reviewer(self):
        # Claude Code host: models._resolve_google feeds the cross-family reviewer.
        roles = dict(models.resolve_google(entries(*MANY)), available=True)
        self.assertEqual(roles["review"], "gemini-4.1-hydrogen-high")

    def test_google_host_same_family_fallback_model_is_hydrogen(self):
        roles = models.resolve_google(entries(*MANY), "hydrogen")
        self.assertEqual(roles["review"], "gemini-4.1-hydrogen-high")

    def test_no_hydrogen_high_raises_updated_error(self):
        ids = ("gemini-4-argon-high", "gemini-4-hydrogen-low", "gemini-4-hydrogen-xhigh")
        with self.assertRaises(models.ModelError) as cm:
            models.resolve_google(entries(*ids))
        self.assertIn("gemini-<v>-hydrogen-high", str(cm.exception))
