"""Profiled reviewer route, review_fallback chain, public report rows and `survey --probe-auth` per profile harness."""
import json
import os

import test_named_profiles_default as D
import test_u5 as U5
import test_u6 as U6
from helpers import fake_codex_calls, install_fake_codex, set_fake_codex_mode
from test_u6 import PASS, agy_out, claude_out

from overseer import approval, execution as X, review as R

LISTING = os.path.join(D.FIX, "agy_models_gemini4.txt")
NEON, SONNET_AGY, SONNET_CLI = "gemini-4-neon-high", "claude-sonnet-5-5-high", "claude-sonnet-5-5"
AGY_SHIM = """#!/bin/sh
S='%(state)s'
case "$1" in --version) echo "agy 0.0"; exit 0;; models) cat '%(listing)s'; exit 0;; esac
model=; prev=
for a in "$@"; do [ "$prev" = "--model" ] && model=$a; prev=$a; done
echo "agy|$PWD|$*|" >> '%(log)s'
[ -f "$S/agy-$model.sleep" ] && sleep $(cat "$S/agy-$model.sleep")
if [ -f "$S/agy-$model.out" ]; then cat "$S/agy-$model.out"; exit $(cat "$S/agy-$model.rc" 2>/dev/null || echo 0); fi
echo "no payload for $model" >&2; exit 5
"""
CLAUDE_SHIM = """#!/bin/sh
S='%(state)s'
case "$1" in --version) echo "claude 0.0"; exit 0;; esac
model=; prev=
for a in "$@"; do [ "$prev" = "--model" ] && model=$a; prev=$a; done
echo "claude|$PWD|$*|" >> '%(log)s'
if [ -f "$S/claude-$model.out" ]; then cat "$S/claude-$model.out"; exit $(cat "$S/claude-$model.rc" 2>/dev/null || echo 0); fi
echo "no payload for $model" >&2; exit 5
"""
QUOTA_TEXT, MISSING_TEXT = "usage limit reached", "model claude-sonnet-5-5-high is not available to this account"


class Case(U6.Case):
    def setUp(self):
        super().setUp()
        self.state = os.path.join(self.tmp, "fake-state")
        os.makedirs(self.state)
        self.codex_state = os.path.join(self.tmp, "codex-state")
        install_fake_codex(self.shims, self.codex_state)
        self.author(AGY_SHIM % {"state": self.state, "listing": LISTING, "log": self.log}, "agy")
        self.author(CLAUDE_SHIM % {"state": self.state, "log": self.log}, "claude")
        os.environ["CODEX_HOME"] = os.path.join(self.tmp, "codex-home")
        rc, out, err = self.cli("models", "--profile", "astra-sol-neon")
        self.assertEqual(rc, 0, err)

    def payload(self, harness, model, body, rc=0, sleep=None):
        with open(os.path.join(self.state, "%s-%s.out" % (harness, model)), "w") as f:
            f.write(body if isinstance(body, str) else json.dumps(body))
        with open(os.path.join(self.state, "%s-%s.rc" % (harness, model)), "w") as f:
            f.write(str(rc))
        if sleep is not None:
            with open(os.path.join(self.state, "%s-%s.sleep" % (harness, model)), "w") as f:
                f.write(str(sleep))

    def judged(self):
        self.approve()
        rc, out, err = self.cli("dispatch", "--unit", "alpha")
        self.assertEqual(rc, 0, err)
        self.wait_done()
        j = json.loads(self.cli("judge", "alpha")[1])
        self.assertEqual(j["status"], "DONE", j["reasons"])
        self.unit = X._unit_of(approval.effective_plan(self.root, "demo"), "alpha")

    def round_json(self, r=1):
        return U5.jload(os.path.join(self.rdir(r), "round.json"))

    def review_calls(self):
        return [c for c in self.calls() if c[0] in ("agy", "claude")]

    @staticmethod
    def brief(rd):
        return [(c["chain_index"], c["family"], c["harness"], c["model"], c["effort"], c["classification"])
                for c in rd["calls"]]


class Route(Case):
    def test_review_runs_the_profile_role_through_agy_and_records_the_route(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, "rev-neon"))
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"], res["verdict"]), (0, "complete", "PASS"), err)
        self.assertEqual((res["reviewer_family"], res["harness"], res["model"], res["chain_index"], res["profile_label"]),
                         ("google", "agy", NEON, 0, "profile_primary"))
        (name, cwd, argv, _), = self.review_calls()
        self.assertEqual(name, "agy")
        self.assertFalse(cwd.startswith(self.wt()))
        self.assertIn("--model %s --dangerously-skip-permissions --sandbox --output-format json" % NEON, argv)
        self.assertTrue(argv.startswith("-p Read the file "))
        rd = self.round_json()
        self.assertEqual((rd["routing_profile"], rd["profile_label"], rd["same_family_fallback"], rd["cli_fallback"]),
                         ("astra-sol-neon", "profile_primary", False, False))
        self.assertEqual(self.brief(rd), [(0, "google", "agy", NEON, None, "OK")])
        self.assertEqual(rd["calls"][0]["routing_profile"], "astra-sol-neon")
        self.assertEqual(self.state_ok(), "ELIGIBLE")

    def state_ok(self):
        return self.state_of()["state"]

    def state_of(self):
        return R.review_state(self.root, "demo", self.unit)

    def test_reviewer_session_must_differ_from_the_codex_author_session(self):
        self.judged()
        # the codex author's thread id is a session the reviewer must never reuse
        sessions = R.author_sessions(self.root, "demo", "alpha", 1, None)
        self.assertEqual(len(sessions), 1)
        (sid,) = sessions
        self.payload("agy", NEON, agy_out(PASS, sid))
        rc, res, err = self.review()
        self.assertEqual(res["state"], "failed")
        self.assertEqual(self.round_json()["calls"][0]["classification"], "SESSION_REUSE")

    def test_quota_on_neon_advances_to_claude_through_agy(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("agy", SONNET_AGY, agy_out(PASS, "rev-sonnet"))
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"], res["verdict"]), (0, "complete", "PASS"), err)
        self.assertEqual((res["reviewer_family"], res["harness"], res["model"], res["chain_index"], res["profile_label"]),
                         ("claude", "agy", SONNET_AGY, 1, "profile_fallback_1"))
        self.assertEqual([c[0] for c in self.review_calls()], ["agy", "agy"])
        self.assertIn("--model %s " % SONNET_AGY, self.review_calls()[1][2])
        rd = self.round_json()
        self.assertEqual(self.brief(rd), [(0, "google", "agy", NEON, None, "QUOTA"), (1, "claude", "agy", SONNET_AGY, None, "OK")])
        self.assertEqual([c["purpose"] for c in rd["calls"]], ["primary", "profile_fallback_1"])
        self.assertEqual(rd["calls"][0]["session_id"] != rd["calls"][1]["session_id"], True)
        self.assertEqual((rd["state"], rd["profile_label"], rd["same_family_fallback"], rd["cli_fallback"]),
                         ("complete", "profile_fallback_1", False, False))

    def test_auth_failure_advances_too(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, error="please log in"))
        self.payload("agy", SONNET_AGY, agy_out(PASS, "rev-sonnet"))
        rc, res, err = self.review()
        self.assertEqual((res["state"], res["chain_index"]), ("complete", 1))
        self.assertEqual(self.round_json()["calls"][0]["classification"], "AUTH")

    def test_unavailable_model_advances_to_the_claude_cli_with_effort_high(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("agy", SONNET_AGY, MISSING_TEXT, rc=1)
        self.payload("claude", SONNET_CLI, claude_out(PASS, "rev-cli"))
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"], res["verdict"]), (0, "complete", "PASS"), err)
        self.assertEqual((res["reviewer_family"], res["harness"], res["model"], res["effort"], res["chain_index"],
                          res["profile_label"]), ("claude", "claude", SONNET_CLI, "high", 2, "profile_fallback_2"))
        self.assertEqual([c[0] for c in self.review_calls()], ["agy", "agy", "claude"])
        name, cwd, argv, _ = self.review_calls()[2]
        self.assertTrue(argv.startswith("-p --permission-mode auto --model %s --effort high --output-format json" % SONNET_CLI), argv)
        rd = self.round_json()
        self.assertEqual(self.brief(rd), [(0, "google", "agy", NEON, None, "QUOTA"),
                                          (1, "claude", "agy", SONNET_AGY, None, "MODEL_UNAVAILABLE"),
                                          (2, "claude", "claude", SONNET_CLI, "high", "OK")])
        self.assertEqual(rd["profile_label"], "profile_fallback_2")
        self.assertEqual(self.state_ok(), "ELIGIBLE")

    def test_a_timeout_does_not_advance_and_retry_resumes_at_the_same_entry(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, "rev-neon"), sleep=5)
        self.payload("agy", SONNET_AGY, agy_out(PASS, "rev-sonnet"))
        rc, res, err = self.review("--timeout", "1")
        self.assertEqual(res["state"], "failed")
        self.assertEqual([c[0] for c in self.review_calls()], ["agy"])
        rd = self.round_json()
        self.assertEqual((rd["profile_label"], rd["chain_index"], len(rd["calls"])), ("profile_primary", 0, 1))
        self.assertNotEqual(rd["calls"][0]["classification"], "QUOTA")
        os.unlink(os.path.join(self.state, "agy-%s.sleep" % NEON))
        rc, res, err = self.review("--retry")
        self.assertEqual((rc, res["state"], res["chain_index"], res["profile_label"]), (0, "complete", 0, "profile_primary"), err)
        self.assertEqual([c["purpose"] for c in self.round_json()["calls"]], ["primary", "retry"])

    def test_an_exhausted_chain_fails_the_round_with_its_label(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("agy", SONNET_AGY, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("claude", SONNET_CLI, claude_out(PASS, error=QUOTA_TEXT))
        rc, res, err = self.review()
        self.assertEqual((res["state"], res["profile_label"], res["chain_index"]), ("failed", "profile_fallback_exhausted", 2))
        rd = self.round_json()
        self.assertEqual([c["classification"] for c in rd["calls"]], ["QUOTA", "QUOTA", "QUOTA"])
        self.assertEqual((rd["state"], rd["profile_label"]), ("failed", "profile_fallback_exhausted"))
        self.assertEqual(len(self.review_calls()), 3)
        rc, out, err = self.cli("next")
        self.assertIn("review alpha: --retry", out.splitlines())  # no owner stop: the orchestrator retries when quota returns

    def test_host_family_fallbacks_never_run_under_a_profile(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("agy", SONNET_AGY, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("claude", SONNET_CLI, claude_out(PASS, error=QUOTA_TEXT))
        self.review()
        models_used = sorted(set(c[2].split("--model ")[1].split()[0] for c in self.review_calls()))
        self.assertEqual(models_used, sorted([NEON, SONNET_AGY, SONNET_CLI]))  # never haiku, never a host model

    def test_a_codex_review_role_runs_read_only_and_parses_its_json(self):
        sel = json.load(open(os.path.join(self.root, ".overseer", "models.json")))
        t = sel["routing_profile"]["table"]
        t["roles"]["review"] = {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high", "family": "openai"}
        t["roles"]["code"] = {"harness": "claude", "model": SONNET_CLI, "effort": "high", "family": "anthropic"}
        t["review_fallback"] = []
        with open(os.path.join(self.root, ".overseer", "models.json"), "w") as f:
            json.dump(sel, f)
        set_fake_codex_mode(self.codex_state, "review_pass")
        # the claude author shim is the unit's code role now
        self.author('mkdir -p src; echo hi > src/alpha.py; git add src; %s; echo \'[{"type":"result","subtype":"success",'
                    '"is_error":false,"result":"d","session_id":"author-s"}]\'' % U5.COMMIT, "claude")
        from overseer import approval as A
        self.approve()
        self.assertEqual(self.cli("dispatch", "--unit", "alpha")[0], 0)
        self.wait_done()
        self.assertEqual(json.loads(self.cli("judge", "alpha")[1])["status"], "DONE")
        self.unit = X._unit_of(A.effective_plan(self.root, "demo"), "alpha")
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"], res["verdict"], res["harness"], res["reviewer_family"]),
                         (0, "complete", "PASS", "codex", "openai"), err)
        call = [c for c in fake_codex_calls(self.codex_state) if "exec" in c["args"]][-1]
        self.assertIn("read-only", call["args"])
        self.assertNotIn("--add-dir", call["args"])
        self.assertEqual(call["args"][call["args"].index("--model") + 1], "gpt-6.2-astra")
        self.assertNotIn(self.wt(), call["cwd"])
        # F1: the login's CODEX_HOME reaches the reviewer child; no API key variable does
        self.assertEqual(call["codex_home"], os.environ["CODEX_HOME"])
        self.assertFalse([n for n in call["env_names"] if n.endswith("_API_KEY") or n.startswith("OPENAI_")])


class Report(Case):
    def test_public_report_shows_family_harness_model_and_label_per_round(self):
        self.judged()
        self.payload("agy", NEON, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("agy", SONNET_AGY, agy_out(PASS, "rev-sonnet"))
        self.assertEqual(self.review()[1]["state"], "complete")
        rep = os.path.join(self.tmp, "rep")
        self.assertEqual(self.cli("report", "--public", "--out", rep)[0], 0)
        md = open(os.path.join(rep, "report.md")).read()
        self.assertIn("review r1 by claude via agy claude-sonnet-5-5-high: PASS", md)
        self.assertIn("[profile astra-sol-neon: profile_fallback_1]", md)
        self.assertIn("attempt 0: google via agy gemini-4-neon-high: QUOTA", md)
        self.assertIn("attempt 1: claude via agy claude-sonnet-5-5-high: OK", md)
        self.assertIn("workers gpt-6.2-sol high via codex", md)
        r = json.load(open(os.path.join(rep, "report.json")))["plans"][0]["units"][0]["attempts"][0]["reviews"][0]
        self.assertEqual((r["reviewer_family"], r["reviewer_harness"], r["reviewer_model"]), ("claude", "agy", SONNET_AGY))
        self.assertEqual(r["profile_route"]["label"], "profile_fallback_1")
        self.assertEqual([(a["chain_index"], a["classification"]) for a in r["profile_route"]["attempts"]],
                         [(0, "QUOTA"), (1, "OK")])

    def test_report_of_a_failed_chain_names_the_exhausted_label(self):
        self.judged()
        for h, m in (("agy", NEON), ("agy", SONNET_AGY)):
            self.payload(h, m, agy_out(PASS, error=QUOTA_TEXT))
        self.payload("claude", SONNET_CLI, claude_out(PASS, error=QUOTA_TEXT))
        self.review()
        rep = os.path.join(self.tmp, "rep")
        self.cli("report", "--public", "--out", rep)
        self.assertIn("[profile astra-sol-neon: profile_fallback_exhausted]", open(os.path.join(rep, "report.md")).read())


class Probes(Case):
    def tearDown(self):
        if os.path.exists(self.marker):  # survey runs `--version` on the stub slurm and gh tools on purpose
            os.unlink(self.marker)
        super().tearDown()

    def probe_auth(self):
        rc, out, err = self.cli("survey", "--probe-auth")
        self.assertEqual(rc, 0, err)
        return out.splitlines()

    def test_probe_auth_probes_every_role_and_records_orchestrate_as_not_launched(self):
        self.payload("agy", NEON, agy_out({"x": 1}, "p1"))  # any parseable SUCCESS reply counts as ok
        self.payload("agy", SONNET_AGY, agy_out({"x": 1}, "p2"))
        self.payload("claude", SONNET_CLI, claude_out({"x": 1}, "p3"))
        set_fake_codex_mode(self.codex_state, "review_pass")
        lines = self.probe_auth()
        self.assertEqual(lines[-5:], [
            "orchestrate gpt-6.2-astra via codex: recorded, not launched",
            "auth code via codex (gpt-6.2-sol): ok",
            "auth review via agy (gemini-4-neon-high): ok",
            "auth review-fallback-1 via agy (claude-sonnet-5-5-high): ok",
            "auth review-fallback-2 via claude (claude-sonnet-5-5): ok"])
        self.assertIn("tools found: claude, agy, gh, git, sbatch, squeue, scontrol, sacct, sinfo, codex", lines)
        probe = json.load(open(os.path.join(self.root, ".overseer", "survey.json")))["auth_probe"]["profile"]
        self.assertEqual(sorted(probe), ["code", "review", "review-fallback-1", "review-fallback-2"])
        self.assertEqual(probe["code"], {"harness": "codex", "model": "gpt-6.2-sol", "status": "ok", "class": None})
        self.assertNotIn("orchestrate", probe)
        calls = fake_codex_calls(self.codex_state)
        self.assertIn(["--no-daemon", "login", "status"], [["--no-daemon"] + c["args"] if c["args"][:1] == ["login"] else c["args"] for c in calls])
        probe_call = [c for c in calls if "exec" in c["args"]][0]["args"]
        self.assertEqual(probe_call[probe_call.index("--model") + 1], "gpt-6.2-sol")
        self.assertIn("read-only", probe_call)

    def test_logged_out_codex_fails_auth_without_a_model_call(self):
        self.payload("agy", NEON, agy_out({"x": 1}))
        self.payload("agy", SONNET_AGY, agy_out({"x": 1}))
        self.payload("claude", SONNET_CLI, claude_out({"x": 1}))
        set_fake_codex_mode(self.codex_state, "loggedout")
        lines = self.probe_auth()
        self.assertIn("auth code via codex (gpt-6.2-sol): failed (AUTH)", lines)
        self.assertIn("auth review via agy (gemini-4-neon-high): ok", lines)
        self.assertEqual([c for c in fake_codex_calls(self.codex_state) if "exec" in c["args"]], [])
        probe = json.load(open(os.path.join(self.root, ".overseer", "survey.json")))["auth_probe"]["profile"]
        self.assertEqual((probe["code"]["status"], probe["code"]["class"]), ("failed", "AUTH"))

    def test_a_failed_review_probe_names_its_class(self):
        self.payload("agy", NEON, agy_out({"x": 1}, error=QUOTA_TEXT))
        self.payload("agy", SONNET_AGY, agy_out({"x": 1}))
        self.payload("claude", SONNET_CLI, claude_out({"x": 1}))
        self.assertIn("auth review via agy (gemini-4-neon-high): failed (QUOTA)", self.probe_auth())

    def test_distinct_pairs_are_probed_once(self):
        import overseer.survey as S
        sel = json.load(open(os.path.join(self.root, ".overseer", "models.json")))["routing_profile"]
        sel["table"]["roles"]["code"] = dict(sel["table"]["roles"]["review"])
        lines = S.profile_auth_lines(sel, {"code": {"status": "ok", "class": None}, "review": {"status": "ok", "class": None},
                                           "review-fallback-1": {"status": "ok", "class": None},
                                           "review-fallback-2": {"status": "ok", "class": None}})
        self.assertEqual(len([l for l in lines if l.startswith("auth ")]), 3)

    def test_probe_transport_reports_codex_without_a_model_call(self):
        self.payload("agy", NEON, agy_out({"answer": "ok"}, "t1"))
        self.payload("agy", SONNET_AGY, agy_out({"answer": "ok"}, "t2"))
        self.payload("claude", SONNET_CLI, claude_out({"answer": "ok"}, "t3"))
        rc, out, err = self.cli("probe-transport")
        self.assertEqual(rc, 0, err)
        lines = out.splitlines()
        self.assertEqual(lines[0], "codex: stdin=True schema=False")
        self.assertEqual([l.split(":")[0] for l in lines], ["codex", "google", "claude"])
        self.assertEqual([c["args"] for c in fake_codex_calls(self.codex_state) if "exec" in c["args"]], [["exec", "--help"]])
        tr = json.load(open(os.path.join(self.root, ".overseer", "survey.json")))["transport"]
        self.assertEqual((tr["codex"]["stdin"], tr["codex"]["schema"]), (True, False))


class Unprofiled(U6.Case):
    """No profile: review fallback records carry no profile keys, as at the base."""
    CALL_KEYS = {"seq", "purpose", "family", "harness", "model", "dir", "state", "classification", "session_id",
                 "reason", "argv", "rc", "timed_out", "schema_flag"}

    def test_google_host_quota_fallback_records_are_unchanged(self):
        self.done("google")
        self.reviewer("claude", claude_out(PASS, error=QUOTA_TEXT))
        self.reviewer("agy", agy_out(PASS, "rev-g"))
        rc, res, err = self.review()
        self.assertEqual(res["state"], "complete", err)
        rd = U5.jload(os.path.join(self.rdir(), "round.json"))
        self.assertEqual([c["purpose"] for c in rd["calls"]], ["primary", "fallback"])
        for c in rd["calls"]:
            self.assertEqual(set(c), self.CALL_KEYS)
        for k in ("routing_profile", "profile_label", "chain_index"):
            self.assertNotIn(k, rd)
        self.assertTrue(rd["same_family_fallback"])
        rep = os.path.join(self.tmp, "rep")
        self.cli("report", "--public", "--out", rep)
        self.assertNotIn("profile", open(os.path.join(rep, "report.md")).read())
        self.assertNotIn("Routing", open(os.path.join(rep, "report.md")).read())

    def test_claude_host_review_round_is_unchanged(self):
        self.done("claude")
        self.reviewer("agy", agy_out(PASS, "rev-conv"))
        rc, res, err = self.review()
        self.assertEqual((res["reviewer_family"], res["model"]), ("google", "gemini-9-hydrogen-high"), err)
        rd = U5.jload(os.path.join(self.rdir(), "round.json"))
        self.assertEqual(set(rd["calls"][0]), self.CALL_KEYS)
        self.assertNotIn("routing_profile", rd)
        self.assertEqual(set(res), {"round", "state", "verdict", "candidate", "reviewer_family", "model", "harness",
                                    "session_id", "same_family_fallback", "cli_fallback", "findings", "reason"})
