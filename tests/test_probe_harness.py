"""Auth and transport probes launch each Claude model through the harness models.json records."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import helpers as H
import test_review_agy_claude as RC
from test_u6 import PASS, agy_out, claude_out

from overseer import adapters, models, store
import live_agy_review_probe as live

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
FROZEN = os.path.join(FIXTURES, "probe_harness", "base_3ef813e.json")
OPUS = "claude-opus-5-5-high"
STATES = ("no-models", "pre-wo001-google", "pre-wo001-claude", "host-claude")


def _read(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


def models_record(state):
    """The models.json for a scenario state; dates are fixed so output is stable."""
    google = {"available": True, "plan": "gemini-9-argon-high", "code": "gemini-9-argon-high",
              "review": "gemini-9-hydrogen-high"}
    claude = dict(models.CLAUDE_ROLES)
    host = "claude"
    if state == "google-agy":
        host, claude = "google", dict(claude, review=OPUS, review_harness="agy", review_cli="haiku")
    elif state == "pre-wo001-google":
        host = "google"
    elif state not in ("pre-wo001-claude", "host-claude"):
        return None
    return {"date": "2026-11-20", "host": host, "raw": "", "choices": {"claude": claude, "google": google}}


class Harness:
    """Fake claude/agy shims in a temp project; runs the supervisor as a subprocess."""

    def __init__(self, tmp):
        self.tmp = tmp
        self.root = os.path.join(tmp, "project")
        self.shims = os.path.join(tmp, "shims")
        self.sysbin = os.path.join(tmp, "sysbin")
        for d in (self.root, self.shims, self.sysbin):
            os.makedirs(d)
        for t in ("sh", "cat", "env", "sleep", "git", "echo"):
            src = shutil.which(t)
            if src:
                os.symlink(src, os.path.join(self.sysbin, t))
        self.log = os.path.join(tmp, "calls.log")
        self.claude_log = os.path.join(tmp, "claude-calls.log")
        self.payloads = 0

    def payload(self, text):
        self.payloads += 1
        p = os.path.join(self.tmp, "payload-%d.json" % self.payloads)
        with open(p, "w", encoding="utf-8") as f:
            f.write(text)
        return p

    def install(self, claude_payload=None, claude_rc=0, agy_payload=None, agy_rc=0):
        pairs = (("claude", H.fake_claude_script(self.log, self.payload(claude_payload or _read("claude_events.json")),
                                                  claude_rc)),
                 ("agy", H.fake_agy_script(self.log, self.payload(agy_payload or _read("agy_result.json")), agy_rc)))
        for name, text in pairs:
            p = os.path.join(self.shims, name)
            with open(p, "w") as f:
                f.write(text)
            os.chmod(p, 0o755)

    def write_models(self, state):
        rec = models_record(state)
        if rec is not None:
            store.write_json_atomic(os.path.join(self.root, ".overseer", "models.json"), rec)

    def run(self, *args, entry=H.ENTRY):
        env = {"PATH": os.pathsep.join([self.shims, self.sysbin]), "HOME": self.tmp, "LC_ALL": "C.UTF-8"}
        r = subprocess.run([sys.executable, entry, "--root", self.root] + list(args), env=env,
                           capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout.replace(self.root, "<ROOT>"), r.stderr

    def survey_json(self):
        with open(os.path.join(self.root, ".overseer", "survey.json"), encoding="utf-8") as f:
            return json.load(f)

    def calls(self):
        try:
            with open(self.log, encoding="utf-8") as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []

    def model_of(self, line):
        parts = line.split()
        return parts[parts.index("--model") + 1] if "--model" in parts else None


def scenario(entry, state):
    """What `survey --probe-auth` (and `models` on a claude host) print and record for one state."""
    tmp = os.path.realpath(tempfile.mkdtemp(prefix="ovr-probe-harness-"))
    try:
        h = Harness(tmp)
        h.install()
        h.write_models(state)
        rc, out, _ = h.run("survey", "--probe-auth", entry=entry)
        res = {"rc": rc, "stdout": out, "auth_probe": h.survey_json()["auth_probe"]}
        if state == "host-claude":
            mrc, mout, _ = h.run("models", "--host", "claude", entry=entry)
            res["models"] = {"rc": mrc, "stdout": mout}
        return res
    finally:
        shutil.rmtree(tmp, True)


def assert_google_agy_split(test):
    """The new behaviour, run end to end: two claude checks, each through its own harness."""
    res = scenario(H.ENTRY, "google-agy")
    ap = res["auth_probe"]
    test.assertEqual((ap["claude_via_agy"]["status"], ap["claude"]["status"]), ("ok", "ok"))
    test.assertEqual((ap["claude_via_agy"]["model"], ap["claude"]["model"]), (OPUS, "haiku"))
    test.assertIn("auth claude via claude CLI (haiku): ok", res["stdout"])


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="ovr-probe-harness-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.h = Harness(self.tmp)

    def auth_calls(self):
        return [c for c in self.h.calls() if "--version" not in c]


class AuthProbeGoogleHost(Case):
    def probe(self, **install):
        self.h.install(**install)
        self.h.write_models("google-agy")
        rc, out, err = self.h.run("survey", "--probe-auth")
        self.assertEqual(rc, 0, err)
        return out, self.h.survey_json()["auth_probe"]

    def test_both_claude_checks_run_with_the_right_binary_and_model(self):
        out, ap = self.probe()
        calls = self.auth_calls()
        agy_claude = [c for c in calls if c.startswith("agy ") and OPUS in c]
        claude_cli = [c for c in calls if c.startswith("claude ")]
        self.assertEqual(len(agy_claude), 1, calls)
        self.assertEqual([self.h.model_of(c) for c in claude_cli], ["haiku"])
        self.assertEqual([self.h.model_of(c) for c in calls if c.startswith("agy ") and OPUS not in c],
                         ["gemini-9-hydrogen-high"])
        self.assertEqual(ap["claude_via_agy"], {"status": "ok", "classification": None, "harness": "agy", "model": OPUS})
        self.assertEqual(ap["claude"], {"status": "ok", "classification": None, "api_key_source": "none",
                                        "harness": "claude", "model": "haiku"})
        self.assertEqual((ap["google"]["status"], ap["google"]["harness"], ap["google"]["model"]),
                         ("ok", "agy", "gemini-9-hydrogen-high"))
        lines = out.splitlines()
        self.assertEqual(lines[-3:], ["auth claude via agy (%s): ok" % OPUS,
                                      "auth claude via claude CLI (haiku): ok",
                                      "auth google via agy (gemini-9-hydrogen-high): ok"])
        self.assertTrue(lines[-4].startswith("wrote "))

    def test_agy_claude_auth_failure_is_failed_and_does_not_mask_the_cli(self):
        out, ap = self.probe(agy_payload=json.dumps({"status": "ERROR", "response": "Please log in"}), agy_rc=1)
        self.assertEqual((ap["claude_via_agy"]["status"], ap["claude_via_agy"]["classification"]), ("failed", "AUTH"))
        self.assertEqual(ap["claude"]["status"], "ok")
        self.assertIn("auth claude via agy (%s): failed (AUTH)" % OPUS, out)
        self.assertIn("auth claude via claude CLI (haiku): ok", out)

    def test_claude_cli_failure_is_reported_failed(self):
        failed = json.dumps([{"type": "result", "subtype": "error", "is_error": True, "result": "please login"}])
        out, ap = self.probe(claude_payload=failed, claude_rc=1)
        self.assertEqual(ap["claude"]["status"], "failed")
        self.assertEqual(ap["claude_via_agy"]["status"], "ok")
        self.assertIn("auth claude via claude CLI (haiku): failed (", out)
        self.assertIn("auth claude via agy (%s): ok" % OPUS, out)

    def test_missing_agy_skips_the_agy_checks(self):
        self.h.install()
        os.unlink(os.path.join(self.h.shims, "agy"))
        self.h.write_models("google-agy")
        rc, out, _ = self.h.run("survey", "--probe-auth")
        ap = self.h.survey_json()["auth_probe"]
        self.assertEqual(ap["claude_via_agy"]["status"], "skipped")
        self.assertEqual(ap["claude"]["status"], "ok")
        self.assertIn("auth claude via agy (none): skipped (agy not found)", out)

    def test_old_claude_check_does_not_get_an_agy_only_id(self):
        # At a2f0857 the claude binary got claude-opus-5-5-high and failed; here it must pass.
        _, ap = self.probe()
        self.assertEqual(ap["claude"]["status"], "ok")
        for c in self.h.calls():
            if c.startswith("claude "):
                self.assertNotRegex(self.h.model_of(c) or "", H.AGY_ONLY_ID)


class AuthProbeMatchesBase(Case):
    def frozen(self):
        with open(FROZEN, encoding="utf-8") as f:
            return json.load(f)

    def test_states_equal_the_base_output(self):
        frozen = self.frozen()
        self.assertEqual(sorted(frozen), sorted(STATES))
        for state in STATES:
            with self.subTest(state=state):
                self.assertEqual(scenario(H.ENTRY, state), frozen[state])
        assert_google_agy_split(self)

    def test_frozen_base_has_no_auth_lines(self):
        for state, res in self.frozen().items():
            self.assertNotIn("auth ", res["stdout"], state)
            self.assertNotIn("claude_via_agy", res["auth_probe"], state)
        assert_google_agy_split(self)

    def test_probe_transport_on_google_host_passes_review_cli_to_claude(self):
        self.h.install()
        self.h.write_models("google-agy")
        rc, out, err = self.h.run("probe-transport")
        self.assertEqual(rc, 0, err)
        calls = self.auth_calls()
        claude_models = {self.h.model_of(c) for c in calls if c.startswith("claude ")}
        self.assertEqual(claude_models, {"haiku"})
        self.assertEqual({self.h.model_of(c) for c in calls if c.startswith("agy ")}, {"gemini-9-hydrogen-high"})
        self.assertIn("claude: stdin=", out)

    def test_probe_transport_old_states_keep_the_base_argv(self):
        for state in ("pre-wo001-google", "host-claude"):
            with self.subTest(state=state):
                h = Harness(tempfile.mkdtemp(prefix="ovr-probe-harness-", dir=self.tmp))
                h.install()
                h.write_models(state)
                self.assertEqual(h.run("probe-transport")[0], 0)
                self.assertEqual({h.model_of(c) for c in h.calls() if c.startswith("claude ") and "--version" not in c},
                                 {"haiku"})
        assert_google_agy_split(self)


class SurveyAndTransportAudit(Case):
    def test_no_agy_only_id_reaches_claude_through_survey_or_probe_transport(self):
        self.h.install()
        self.h.write_models("google-agy")
        for args in (("survey", "--probe-auth"), ("probe-transport")):
            self.assertEqual(self.h.run(*([args] if isinstance(args, str) else args))[0], 0)
        seen = [self.h.model_of(c) for c in self.h.calls() if c.startswith("claude ") and "--version" not in c]
        self.assertTrue(seen)
        for m in seen:
            self.assertNotRegex(m, H.AGY_ONLY_ID)
        self.assertEqual(set(seen), {"haiku"})


class FakeClaudeRejectsUnknownModels(Case):
    def test_fake_claude_matches_the_real_cli_message(self):
        self.h.install()
        claude = os.path.join(self.h.shims, "claude")
        for model, ok in (("opus", True), ("sonnet", True), ("haiku", True), ("claude-opus-5-5", True),
                          (OPUS, False), ("claude-sonnet-5-5-high", False), ("gpt-9", False)):
            r = subprocess.run([claude, "-p", "--model", model, "x"], capture_output=True, text=True)
            self.assertEqual(r.returncode == 0, ok, model)
            if not ok:
                self.assertEqual(r.stderr.strip(), H.CLAUDE_UNKNOWN_MODEL % model)
        assert_google_agy_split(self)


class NoAgyOnlyIdReachesClaude(RC.Case):
    """Audit of every claude-family launch site on a google-host models.json."""

    def strict_claude(self):
        self.claude_log = os.path.join(self.tmp, "claude-strict.log")
        payload = os.path.join(self.tmp, "claude-pass.json")
        with open(payload, "w") as f:
            json.dump(claude_out(PASS), f)
        self.author(H.fake_claude_script(self.claude_log, payload), "claude")

    def claude_models(self):
        try:
            with open(self.claude_log) as f:
                lines = [l for l in f.read().splitlines() if "--version" not in l]
        except FileNotFoundError:
            return []
        return [l.split()[l.split().index("--model") + 1] for l in lines if "--model" in l]

    def test_review_cli_fallback_passes_only_a_claude_cli_model(self):
        self.prepare_review()  # google host; the unit was authored through agy
        self.strict_claude()
        self.shim("agy", agy_out(PASS, error="usage limit reached"))  # primary fails: cli-fallback runs
        rc, res, err = self.review()
        self.assertEqual((rc, res["verdict"], res["cli_fallback"]), (0, "PASS", True), err)
        seen = self.claude_models()
        self.assertEqual(seen, ["haiku"])
        self.assertNotRegex(seen[0], H.AGY_ONLY_ID)
        assert_google_agy_split(self)

    def test_live_probe_defaults_never_pick_an_agy_only_id_for_the_claude_binary(self):
        cache = RC.models_record("google")
        self.assertEqual(live.choose(cache, "claude", None, None), ("agy", OPUS))
        self.assertEqual(live.choose(cache, "claude", "claude", None), ("claude", "haiku"))
        assert_google_agy_split(self)

    def test_workspace_author_and_fixer_use_the_host_binary_and_code_role(self):
        self.use_models("google")
        cache = models.load_valid(self.root)
        self.assertEqual(cache["host"], "google")
        self.assertEqual(adapters.BINARY[cache["host"]], "agy")  # authors and fixers launch agy, not claude
        self.assertNotRegex(models.roles_for(cache, "claude")["code"], H.AGY_ONLY_ID)
        self.assertNotRegex(models.claude_cli_model(models.roles_for(cache, "claude")), H.AGY_ONLY_ID)


class ModelsHelper(unittest.TestCase):
    def test_claude_cli_model(self):
        self.assertEqual(models.claude_cli_model({"review": OPUS, "review_harness": "agy", "review_cli": "sonnet"}),
                         "sonnet")
        self.assertEqual(models.claude_cli_model({"review": OPUS, "review_harness": "agy"}), "haiku")
        self.assertEqual(models.claude_cli_model({"review": "haiku"}), "haiku")


if __name__ == "__main__":
    unittest.main()
