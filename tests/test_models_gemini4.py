import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import helpers  # noqa: F401  (puts the scripts directory on sys.path)
from overseer import cli, models, store

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
DAY = datetime.date(2026, 11, 28)


def fixture(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return f.read()


G4 = fixture("agy_models_gemini4.txt")
OLD = fixture("agy_models.txt")

# Frozen from base (3ef813e, `models --host claude`); re-frozen for the reviewer id and fixtures only.
BASE_CLAUDE = {
    "agy_models.txt": "529611c39e46138df278f6587565e3c147691a9f6279b227fe2a0481b9ede05e",
    "agy_models_gemini4.txt": "e9b2d9ac70269d39fb1bf4f1fa934a49a20afba78002d4211f25d7a9f277acf5",
}
# Same as base apart from the reviewer id (review = newest hydrogen-high).
BASE_CLAUDE_STDOUT = {name: ("host: claude (resolved DATE)\nclaude: plan=opus, code=sonnet, review=haiku\n"
                             "google: plan=gemini-4-argon-high, code=gemini-4-argon-high, review=%s\n" % rev)
                      for name, rev in (("agy_models.txt", "gemini-3.8-hydrogen-high"),
                                        ("agy_models_gemini4.txt", "gemini-4-hydrogen-high"))}


def listing(*ids):
    return "Fetching available models...\n" + "".join("%s\t%s\n" % (i, i) for i in ids)


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ovr-g4-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "project")
        self.shims = os.path.join(self.tmp, "shims")
        os.makedirs(self.root)
        os.makedirs(self.shims)
        self.log = os.path.join(self.tmp, "calls.log")

    def agy(self, text):
        data = os.path.join(self.tmp, "listing.txt")
        with open(data, "w") as f:
            f.write(text)
        p = os.path.join(self.shims, "agy")
        with open(p, "w") as f:
            f.write("#!/bin/sh\necho \"agy $*\" >> '%s'\ncat '%s'\n" % (self.log, data))
        os.chmod(p, 0o755)

    def calls(self):
        try:
            with open(self.log) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def env(self):
        sysbin = os.path.join(self.tmp, "sysbin")
        if not os.path.isdir(sysbin):
            os.makedirs(sysbin)
            for t in ("sh", "cat", "env", "echo"):
                src = shutil.which(t)
                if src:
                    os.symlink(src, os.path.join(sysbin, t))
        return {"PATH": os.pathsep.join([self.shims, sysbin]), "HOME": self.tmp, "LC_ALL": "C.UTF-8"}

    def cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env(), clear=True), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--root", self.root] + list(args))
        return rc, out.getvalue(), err.getvalue()

    def path(self):
        return os.path.join(self.root, ".overseer", "models.json")

    def state(self):
        with open(self.path()) as f:
            return json.load(f)

    def resolve(self, host, **kw):
        with mock.patch.dict(os.environ, self.env(), clear=True):
            return models.resolve(self.root, host, base=self.env(), today=DAY, **kw)


class ParserTests(unittest.TestCase):
    def test_neon_is_parsed_but_never_chosen_by_default(self):
        self.assertEqual(models.parse_gemini_id("gemini-4-neon-high"), ((4,), "neon", "high"))
        self.assertEqual(models.parse_gemini_id("gemini-4-hydrogen-xhigh"), ((4,), "hydrogen", "xhigh"))
        self.assertIsNone(models.parse_gemini_id("gemini-pro-orchestrator"))
        for code in (None, "hydrogen", "carbon"):
            picked = models.resolve_google(models.parse_listing(listing(
                "gemini-9-neon-high", "gemini-1-hydrogen-high", "gemini-3-argon-high")), code)
            self.assertNotIn("neon", picked["plan"] + picked["code"])

    def test_carbon_and_hydrogen_resolution_on_gemini4_listing(self):
        r = models.resolve_google(models.parse_listing(G4), "hydrogen")
        self.assertEqual(r, {"plan": "gemini-4-carbon-high", "code": "gemini-4-hydrogen-high",
                             "review": "gemini-4-hydrogen-high"})

    def test_newest_carbon_and_hydrogen_win(self):
        ids = ["gemini-1-hydrogen-high", "gemini-4-carbon-high", "gemini-4.1-carbon-high", "gemini-5-argon-high",
               "gemini-4-hydrogen-high", "gemini-4.1-hydrogen-high", "gemini-4.1-hydrogen-low"]
        r = models.resolve_google([(i, "") for i in ids], "hydrogen")
        self.assertEqual((r["plan"], r["code"]), ("gemini-4.1-carbon-high", "gemini-4.1-hydrogen-high"))

    def test_without_carbon_plan_falls_back_to_legacy_ranking(self):
        ids = ["gemini-1-hydrogen-high", "gemini-3.1-pro-high", "gemini-4-argon-high", "gemini-4-hydrogen-high"]
        r = models.resolve_google([(i, "") for i in ids], "hydrogen")
        self.assertEqual((r["plan"], r["code"]), ("gemini-4-argon-high", "gemini-4-hydrogen-high"))

    def test_only_old_hydrogen_high_is_still_the_code_model(self):
        ids = ["gemini-1-hydrogen-high", "gemini-4-carbon-high", "gemini-4-hydrogen-low"]
        r = models.resolve_google([(i, "") for i in ids], "hydrogen")
        self.assertEqual((r["plan"], r["code"]), ("gemini-4-carbon-high", "gemini-1-hydrogen-high"))

    def test_only_high_ids_are_chosen(self):
        ids = ["gemini-1-hydrogen-high", "gemini-4-carbon-xhigh", "gemini-4-carbon-low", "gemini-3.1-pro-high",
               "gemini-4-hydrogen-xhigh"]
        r = models.resolve_google([(i, "") for i in ids], "hydrogen")
        self.assertEqual((r["plan"], r["code"]), ("gemini-3.1-pro-high", "gemini-1-hydrogen-high"))

    def test_orchestrator_and_carbon_modes(self):
        entries = models.parse_listing(G4)
        self.assertEqual(models.resolve_google(entries, "orchestrator")["code"], "gemini-pro-orchestrator")
        self.assertEqual(models.resolve_google(entries, "carbon")["code"], "gemini-4-carbon-high")

    def test_orchestrator_prefers_label_then_id_then_errors(self):
        base = [("gemini-4-carbon-high", ""), ("gemini-1-hydrogen-high", "")]
        by_label = base + [("orch-x", "Orchestrator (Carbon)"), ("gemini-pro-orchestrator", "other")]
        self.assertEqual(models.resolve_google(by_label, "orchestrator")["code"], "orch-x")
        by_id = base + [("gemini-pro-orchestrator", "")]
        self.assertEqual(models.resolve_google(by_id, "orchestrator")["code"], "gemini-pro-orchestrator")
        neon_only = base + [("gemini-pro-orchestrator-neon", "Orchestrator (Neon)")]
        with self.assertRaisesRegex(models.ModelError, "Orchestrator"):
            models.resolve_google(neon_only, "orchestrator")

    def test_claude_via_agy_prefers_newest_opus_then_sonnet(self):
        pick = lambda *ids: models.resolve_claude_via_agy([(i, "") for i in ids])
        self.assertEqual(pick("claude-opus-5-5-high", "claude-opus-5-10-high", "claude-opus-6-low",
                              "claude-sonnet-9-high")["review"], "claude-opus-5-10-high")
        self.assertEqual(pick("claude-sonnet-5-5-high", "claude-sonnet-5-4-high", "claude-opus-6-medium")["review"],
                         "claude-sonnet-5-5-high")
        self.assertIsNone(pick("gemini-4-carbon-high", "claude-opus-5-5-low"))


class CliTests(Case):
    def test_google_host_resolves_gemini4_and_writes_choices(self):
        self.agy(G4)
        rc, out, err = self.cli("models", "--host", "google")
        self.assertEqual(rc, 0, err)
        c = self.state()["choices"]
        self.assertEqual({k: c["google"][k] for k in ("plan", "code", "review", "google_code")},
                         {"plan": "gemini-4-carbon-high", "code": "gemini-4-hydrogen-high",
                          "review": "gemini-4-hydrogen-high", "google_code": "hydrogen"})
        self.assertIn("google: plan=gemini-4-carbon-high, code=gemini-4-hydrogen-high, "
                      "review=gemini-4-hydrogen-high (code: hydrogen)", out)
        self.assertEqual(c["claude"], {"plan": "opus", "code": "sonnet", "review": "claude-opus-5-5-high",
                                       "review_harness": "agy", "review_cli": "haiku"})
        self.assertEqual(err, "")

    def test_google_code_modes_are_stored_printed_and_reresolve_only_on_change(self):
        self.agy(G4)
        rc, out, _ = self.cli("models", "--host", "google", "--google-code", "orchestrator")
        self.assertEqual(rc, 0)
        self.assertEqual(self.state()["choices"]["google"]["code"], "gemini-pro-orchestrator")
        self.assertEqual(self.state()["choices"]["google"]["google_code"], "orchestrator")
        self.assertIn("(code: orchestrator)", out)
        self.cli("models", "--host", "google")                              # no flag: cache
        self.cli("models", "--host", "google", "--google-code", "orchestrator")  # same value: cache
        self.assertEqual(self.calls(), ["agy models"])
        rc, out, _ = self.cli("models", "--host", "google", "--google-code", "carbon")
        self.assertEqual(self.calls(), ["agy models"] * 2)
        self.assertEqual(self.state()["choices"]["google"]["code"], "gemini-4-carbon-high")
        self.assertIn("(code: carbon)", out)

    def test_google_code_with_claude_host_is_an_error(self):
        self.agy(G4)
        rc, _, err = self.cli("models", "--host", "claude", "--google-code", "carbon")
        self.assertEqual(rc, 1)
        self.assertIn("--google-code", err)
        self.assertFalse(os.path.exists(self.path()))
        self.assertEqual(self.calls(), [])

    def test_orchestrator_missing_from_listing_is_an_error(self):
        self.agy(listing("gemini-4-carbon-high", "gemini-1-hydrogen-high"))
        rc, _, err = self.cli("models", "--host", "google", "--google-code", "orchestrator")
        self.assertEqual(rc, 1)
        self.assertIn("Orchestrator", err)

    def test_no_claude_model_listed_keeps_roles_and_warns(self):
        self.agy(listing("gemini-4-carbon-high", "gemini-1-hydrogen-high"))
        rc, _, err = self.cli("models", "--host", "google")
        self.assertEqual(rc, 0)
        self.assertEqual(self.state()["choices"]["claude"], dict(models.CLAUDE_ROLES))
        self.assertIn("warning:", err)
        self.assertIn("claude CLI", err)

    def test_legacy_listing_without_gemini4_still_resolves_on_google(self):
        self.agy(OLD)
        rc, out, _ = self.cli("models", "--host", "google")
        self.assertEqual(rc, 0)
        g = self.state()["choices"]["google"]
        self.assertEqual((g["plan"], g["code"], g["review"]),
                         ("gemini-4-argon-high", "gemini-3.8-hydrogen-high", "gemini-3.8-hydrogen-high"))
        self.assertEqual(self.state()["choices"]["claude"]["review"], "claude-opus-5-5-high")


class CacheTests(Case):
    def legacy_record(self, **claude_extra):
        g = {"available": True, "plan": "gemini-9-argon-high", "code": "gemini-9-argon-high",
             "review": "gemini-9-hydrogen-high"}
        return {"date": DAY.isoformat(), "host": "google", "raw": "x",
                "choices": {"claude": dict(models.CLAUDE_ROLES, **claude_extra), "google": g}}

    def test_base_written_record_validates_and_is_returned_unchanged(self):
        rec = self.legacy_record()
        self.assertTrue(models._valid_cache(rec))
        store.write_json_atomic(self.path(), rec)
        before = open(self.path(), "rb").read()
        self.agy(G4)
        got, warnings = self.resolve("google")
        self.assertEqual((got, warnings), (rec, []))
        self.assertEqual(open(self.path(), "rb").read(), before)
        self.assertEqual(self.calls(), [])
        self.resolve("google", refresh=True)
        self.assertEqual(self.state()["choices"]["google"]["plan"], "gemini-4-carbon-high")

    def test_new_fields_validate_when_well_formed(self):
        rec = self.legacy_record(review_harness="agy", review_cli="haiku")
        rec["choices"]["google"]["google_code"] = "carbon"
        self.assertTrue(models._valid_cache(rec))
        rec["choices"]["claude"]["review_harness"] = "claude"
        self.assertTrue(models._valid_cache(rec))

    def test_malformed_new_fields_invalidate_the_record(self):
        for field, value in (("google_code", "neon"), ("google_code", None), ("google_code", ["hydrogen"])):
            rec = self.legacy_record()
            rec["choices"]["google"][field] = value
            self.assertFalse(models._valid_cache(rec), (field, value))
        for field, value in (("review_harness", "codex"), ("review_harness", None), ("review_cli", ""),
                             ("review_cli", 3), ("review_cli", None)):
            rec = self.legacy_record(**{field: value})
            self.assertFalse(models._valid_cache(rec), (field, value))

    def test_malformed_record_is_ignored_with_warning_and_rewritten(self):
        rec = self.legacy_record(review_harness="bogus")
        store.write_json_atomic(self.path(), rec)
        self.agy(G4)
        got, warnings = self.resolve("google")
        self.assertIn("ignoring malformed models.json", warnings)
        self.assertEqual(got["choices"]["claude"]["review_harness"], "agy")


class ClaudeHostFrozenTests(Case):
    def test_claude_host_bytes_and_stdout_match_base(self):
        for name, digest in BASE_CLAUDE.items():
            with self.subTest(name):
                self.setUp()
                self.agy(fixture(name))
                self.resolve("claude")
                self.assertEqual(hashlib.sha256(open(self.path(), "rb").read()).hexdigest(), digest)
                shutil.rmtree(os.path.join(self.root, ".overseer"))
                rc, out, err = self.cli("models", "--host", "claude")
                day = datetime.datetime.now(datetime.timezone.utc).date().isoformat()
                self.assertEqual((rc, out.replace(day, "DATE"), err), (0, BASE_CLAUDE_STDOUT[name], ""))


if __name__ == "__main__":
    unittest.main()
