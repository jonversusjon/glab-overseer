"""With no routing profile selected, every command's output is byte-identical to the base.

The fixtures under tests/fixtures/named_profiles/base/ were captured from the target branch before any
named-profile integration code existed (set NAMED_PROFILES_CAPTURE=1 to rewrite them from the current code).
Only timestamps, dates and the temp-dir path are normalised, because those differ on every run.
"""
import hashlib
import json
import os
import re
import sys

import test_u5 as U5
import test_u6 as U6
from helpers import plan_copy

from overseer import approval, plan as P, profile

BASE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "named_profiles", "base")
FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
ZF1_DIGEST = "65478fcfef501980cb3d6ca7e68a4a11a3106f6a49a15a026a17c1341b441bab"
CAPTURE = os.environ.get("NAMED_PROFILES_CAPTURE") == "1"

FAKE_AGY = """#!/bin/sh
case "$1" in
  --version) echo "agy 0.0"; exit 0;;
  models) cat '%s'; exit 0;;
esac
echo '{"status":"SUCCESS","conversation_id":"c1","response":"ok","structured_output":{"answer":"ok"}}'
"""
FAKE_CLAUDE = """#!/bin/sh
case "$1" in --version) echo "claude 0.0"; exit 0;; esac
echo '[{"type":"system","subtype":"init","apiKeySource":"none","session_id":"s1"},{"type":"result","subtype":"success","is_error":false,"session_id":"s1","result":"PROBE-OK","structured_output":{"answer":"ok"}}]'
"""
_STAMP = re.compile(r"\d{4}-\d\d-\d\d(?:T[0-9:.]+Z?)?")


def norm(text, tmp):
    return _STAMP.sub("<TIME>", text.replace(tmp, "<TMP>"))


def sha(data):
    return hashlib.sha256(data).hexdigest()


class DefaultCase(U6.Case):
    """A scratch project with fake agy and claude on PATH and one approved default plan."""

    def setUp(self):
        super().setUp()
        self.author(FAKE_AGY % os.path.join(FIX, "agy_models_gemini4.txt"), "agy")
        self.author(FAKE_CLAUDE, "claude")

    def tearDown(self):
        if os.path.exists(self.marker):  # survey runs `--version` on the stub slurm and gh tools on purpose
            os.unlink(self.marker)
        super().tearDown()

    def plan_file(self):
        p = plan_copy()
        p["plan_id"] = "demo"
        p["scope"] = ["src/**", "tests/**"]
        p["units"] = [dict(U5.Case.UNIT)]
        return self.write_plan(p)

    def normalised(self, *args):
        rc, out, err = self.cli(*args)
        return {"rc": rc, "stdout": norm(out, self.tmp), "stderr": norm(err, self.tmp)}

    def state_bytes(self, rel):
        with open(os.path.join(self.root, ".overseer", rel), "rb") as f:
            return f.read()

    def scenario(self):
        """Run every default command; return {name: text}."""
        got = {}

        def run(name, *args):
            r = self.normalised(*args)
            got[name] = json.dumps(r, indent=2, sort_keys=True) + "\n"

        run("models_claude", "models", "--host", "claude")
        run("models_google", "models", "--host", "google")
        got["models_json"] = norm(self.state_bytes("models.json").decode(), self.tmp)
        run("survey", "survey")
        run("survey_probe_auth", "survey", "--probe-auth")
        run("probe_transport", "probe-transport")
        run("plan_approve", "plan", "approve", self.plan_file(), "--approver", "me")
        run("plan_show", "plan", "show", "demo")
        run("status", "status")
        run("status_json", "status", "--json")
        run("next", "next")
        out = os.path.join(self.tmp, "report-public")
        run("report_public", "report", "--public", "--out", out)
        for name in ("report.md", "report.json"):
            with open(os.path.join(out, name), encoding="utf-8") as f:
                got["public_" + name.replace(".", "_")] = norm(f.read(), self.tmp)
        got["approval_json"] = norm(self.state_bytes("plans/demo/approval.json").decode(), self.tmp)
        return got


class Default(DefaultCase):
    def test_default_commands_replay_the_base_fixtures(self):
        got = self.scenario()
        if CAPTURE:
            os.makedirs(BASE, exist_ok=True)
            for name, text in got.items():
                with open(os.path.join(BASE, name + ".txt"), "w", encoding="utf-8") as f:
                    f.write(text)
            self.skipTest("captured %d fixtures" % len(got))
        have = sorted(f[:-4] for f in os.listdir(BASE) if f.endswith(".txt"))
        self.assertEqual(have, sorted(got), "fixture set differs from the scenario")
        for name, text in got.items():
            with open(os.path.join(BASE, name + ".txt"), encoding="utf-8") as f:
                self.assertEqual(text, f.read(), name)

    def test_models_json_has_no_routing_profile_and_stays_byte_stable(self):
        self.normalised("models", "--host", "google")
        first = self.state_bytes("models.json")
        self.assertNotIn(b"routing_profile", first)
        self.normalised("models", "--host", "google")  # cached: untouched
        self.assertEqual(first, self.state_bytes("models.json"))

    def test_approval_has_no_routing_block_and_digest_is_the_plain_digest(self):
        self.normalised("models", "--host", "google")
        self.normalised("plan", "approve", self.plan_file(), "--approver", "me")
        appr = json.loads(self.state_bytes("plans/demo/approval.json"))
        self.assertNotIn("routing", appr)
        plan = approval.effective_plan(self.root, "demo")
        drafts = json.loads(self.state_bytes("plans/demo/issues.json"))["drafts"]
        self.assertEqual(appr["digest"], P.approval_digest(plan, drafts))
        self.assertEqual(appr["digest"], P.approval_digest(plan, drafts, routing=None))
        body = {"plan": plan, "drafts": drafts, "boundary": P.boundary(plan)}
        self.assertEqual(appr["digest"], sha(P.canonical_json(body).encode()))
        self.assertEqual(approval.require_approval(self.root, "demo")["digest"], appr["digest"])

    def test_zf1_annot_digest_unchanged(self):
        self.assertEqual(profile.profile_digest("zf1-annot"), ZF1_DIGEST)
