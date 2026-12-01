"""Claude reviewer through agy, claude CLI retry, same-family fallback; harness recorded and reported."""
import io
import contextlib
import json
import os
import time

import test_u5 as U5
import test_u6 as U6
from test_u5 import jload
from test_u6 import PASS, agy_out, claude_out

from overseer import adapters, models, report, store
import live_agy_review_probe as probe

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
OPUS = "claude-opus-5-5-high"


def listing():
    with open(os.path.join(FIXTURES, "agy_models_gemini4.txt"), encoding="utf-8") as f:
        return f.read()


def models_record(host, harness=True):
    claude = models.resolve_claude_via_agy(models.parse_listing(listing())) if harness else dict(models.CLAUDE_ROLES)
    google = dict(models.resolve_google(models.parse_listing(listing()), "hydrogen"), available=True, google_code="hydrogen")
    return {"date": time.strftime("%Y-%m-%d", time.gmtime()), "host": host, "raw": listing(),
            "choices": {"claude": claude, "google": google}}


class Case(U6.Case):
    def use_models(self, host="google", harness=True):
        store.write_json_atomic(os.path.join(self.root, ".overseer", "models.json"), models_record(host, harness))

    def prepare_review(self, host="google", harness=True):
        self.done(host)
        self.use_models(host, harness)

    def shim(self, name, payload, rc=0, log=None):
        """A fake binary that appends `name|PWD|argv|n` to the review log and prints payload."""
        out = os.path.join(self.tmp, name + "-%d.out" % len(os.listdir(self.tmp)))
        with open(out, "w") as f:
            f.write(json.dumps(payload))
        self.author('echo "%s|$PWD|$*|0" >> %s; cat %s; exit %d' % (name, self.log, out, rc), name)

    def _write(self, name, payload):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            json.dump(payload, f)
        return p

    def round_json(self):
        return jload(os.path.join(self.rdir(), "round.json"))


class Chain(Case):
    def test_primary_through_agy_succeeds(self):
        self.prepare_review()
        self.shim("agy", agy_out(PASS, "rev-conv"))
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"], res["verdict"]), (0, "complete", "PASS"), err)
        self.assertEqual((res["reviewer_family"], res["harness"], res["model"], res["cli_fallback"]),
                         ("claude", "agy", OPUS, False))
        (name, _, argv, _), = self.calls()
        self.assertEqual(name, "agy")
        self.assertIn("-p Read the file ", argv)
        self.assertIn("--model %s --dangerously-skip-permissions --sandbox --output-format json" % OPUS, argv)
        rd = self.round_json()
        self.assertEqual((rd["harness"], rd["model"], rd["cli_fallback"], rd["same_family_fallback"]),
                         ("agy", OPUS, False, False))
        self.assertEqual((rd["calls"][0]["family"], rd["calls"][0]["harness"]), ("claude", "agy"))

    def test_agy_quota_retries_through_claude_cli(self):
        self.prepare_review()
        self.shim("agy", agy_out(PASS, error="usage limit reached"))
        self.shim("claude", claude_out(PASS))
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"], res["verdict"]), (0, "complete", "PASS"), err)
        self.assertEqual((res["reviewer_family"], res["harness"], res["model"], res["cli_fallback"],
                          res["same_family_fallback"]), ("claude", "claude", "haiku", True, False))
        self.assertEqual([c[0] for c in self.calls()], ["agy", "claude"])
        self.assertIn("-p --permission-mode auto --model haiku", self.calls()[1][2])
        rd = self.round_json()
        self.assertEqual([(c["purpose"], c["harness"], c["model"], c["classification"]) for c in rd["calls"]],
                         [("primary", "agy", OPUS, "QUOTA"), ("cli-fallback", "claude", "haiku", "OK")])
        self.assertEqual((rd["harness"], rd["model"], rd["cli_fallback"]), ("claude", "haiku", True))

    def test_agy_auth_then_cli_quota_falls_back_to_google(self):
        self.prepare_review()
        self.shim("agy", agy_out(PASS, error="please log in"))
        self.shim("claude", claude_out(PASS, error="usage limit reached"))
        # the google fallback also runs `agy`: answer by model
        gem = self._write("g.out", agy_out(PASS, "rev-g"))
        auth = self._write("a.out", agy_out(PASS, error="please log in"))
        self.author('echo "agy|$PWD|$*|0" >> %s; case "$*" in *claude-opus*) cat %s;; *) cat %s;; esac'
                    % (self.log, auth, gem), "agy")
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"], res["verdict"]), (0, "complete", "PASS"), err)
        self.assertEqual((res["reviewer_family"], res["harness"], res["model"], res["cli_fallback"],
                          res["same_family_fallback"]), ("google", "agy", "gemini-4-hydrogen-high", True, True))
        self.assertEqual([c[0] for c in self.calls()], ["agy", "claude", "agy"])
        rd = self.round_json()
        self.assertEqual([c["purpose"] for c in rd["calls"]], ["primary", "cli-fallback", "fallback"])
        self.assertEqual([c["classification"] for c in rd["calls"]], ["AUTH", "QUOTA", "OK"])

    def test_other_failure_does_not_retry(self):
        self.prepare_review()
        self.shim("agy", {"status": "SUCCESS", "conversation_id": "s", "response": "not json"})
        self.shim("claude", claude_out(PASS))
        rc, res, err = self.review()
        self.assertEqual(res["state"], "failed")
        self.assertEqual([c[0] for c in self.calls()], ["agy"])
        self.assertEqual((res["cli_fallback"], res["same_family_fallback"], res["harness"]), (False, False, "agy"))

    def test_old_models_json_keeps_claude_haiku(self):
        self.prepare_review(harness=False)
        self.shim("claude", claude_out(PASS))
        rc, res, err = self.review()
        self.assertEqual((rc, res["reviewer_family"], res["model"], res["harness"], res["cli_fallback"]),
                         (0, "claude", "haiku", "claude", False), err)
        (name, _, argv, _), = self.calls()
        self.assertEqual(name, "claude")
        self.assertIn("-p --permission-mode auto --model haiku --output-format json", argv)
        self.assertEqual(self.round_json()["calls"][0]["harness"], "claude")

    def test_old_models_json_quota_goes_straight_to_same_family(self):
        self.prepare_review(harness=False)
        self.shim("claude", claude_out(PASS, error="usage limit reached"))
        self.shim("agy", agy_out(PASS, "rev-g"))
        rc, res, err = self.review()
        self.assertEqual((res["state"], res["same_family_fallback"], res["cli_fallback"], res["harness"]),
                         ("complete", True, False, "agy"), err)
        self.assertEqual([c[0] for c in self.calls()], ["claude", "agy"])

    def test_host_claude_argv_is_base(self):
        self.done("claude")
        self.use_models("claude", harness=False)
        self.shim("agy", agy_out(PASS, "rev-conv"))
        rc, res, err = self.review()
        self.assertEqual((rc, res["reviewer_family"], res["harness"], res["cli_fallback"]), (0, "google", "agy", False), err)
        argv = jload(os.path.join(self.rdir(), "c1", "argv.json"))["argv"]
        self.assertEqual(argv[:2] + argv[3:], ["agy", "-p", "--model", "gemini-4-hydrogen-high",
                                               "--dangerously-skip-permissions", "--sandbox", "--output-format", "json"])


class Adapters(Case):
    SCHEMA = {"type": "object"}

    def test_claude_family_through_agy_builds_the_agy_argv(self):
        a = adapters.build_argv("claude", OPUS, "P", self.SCHEMA, harness="agy")
        self.assertEqual(a, adapters.build_argv("google", OPUS, "P", self.SCHEMA))
        self.assertEqual(a[:5], ["agy", "-p", "P", "--model", OPUS])
        self.assertEqual(adapters.build_argv("claude", "haiku", "P"), adapters.build_argv("claude", "haiku", "P", harness="claude"))

    def test_agy_output_parses_and_classifies_under_claude_family(self):
        ok = adapters.parse_result("claude", 0, json.dumps(agy_out(PASS)), "", harness="agy")
        self.assertEqual((ok["ok"], ok["family"]), (True, "claude"))
        for text, cls in (("usage limit reached", "QUOTA"), ("please log in", "AUTH")):
            r = adapters.parse_result("claude", 0, json.dumps(agy_out(PASS, error=text)), "", harness="agy")
            self.assertEqual((r["ok"], r["classification"]), (False, cls))
        self.assertEqual(adapters.classify_failure("claude", 1, "", "quota exceeded", harness="agy")[0], "QUOTA")
        with self.assertRaises(ValueError):
            adapters.build_argv("claude", "m", "P", harness="nope")


class Report(Case):
    def public_md(self):
        out = os.path.join(self.tmp, "rep")
        rc, _, err = self.cli("report", "--public", "--out", out)
        self.assertEqual(rc, 0, err)
        with open(os.path.join(out, "report.md")) as f:
            return f.read(), jload(os.path.join(out, "report.json"))

    def test_public_report_shows_harness_and_cli_retry(self):
        self.prepare_review()
        self.shim("agy", agy_out(PASS, error="usage limit reached"))
        self.shim("claude", claude_out(PASS))
        self.review()
        md, rep = self.public_md()
        self.assertIn("review r1 by claude via claude CLI haiku: PASS (claude CLI retry)", md)
        self.assertIn("Google code role: hydrogen", md)
        self.assertEqual(rep["google_code"], "hydrogen")

    def test_public_report_shows_agy_harness(self):
        self.prepare_review()
        self.shim("agy", agy_out(PASS, "rev-conv"))
        self.review()
        md, _ = self.public_md()
        self.assertIn("review r1 by claude via agy %s: PASS," % OPUS, md)
        self.assertNotIn("claude CLI retry", md)

    def test_round_recorded_before_harness_renders_as_before(self):
        self.prepare_review(harness=False)
        self.shim("claude", claude_out(PASS))
        self.review()
        p = os.path.join(self.rdir(), "round.json")
        rd = jload(p)
        for k in ("harness", "cli_fallback"):
            rd.pop(k, None)
        for c in rd["calls"]:
            c.pop("harness", None)
        store.write_json_atomic(p, rd)
        md, rep = self.public_md()
        self.assertIn("review r1 by claude haiku: PASS, 0 findings", md)
        self.assertNotIn(" via ", md)
        self.assertEqual(rep["google_code"], "hydrogen")  # recorded alongside the old-shaped round

    def test_model_accepts_resolved_ids_and_drops_tokens(self):
        for ok in (OPUS, "claude-sonnet-5-5-medium", "gemini-4-carbon-high", "gemini-4-hydrogen-xhigh",
                   "gemini-4-neon-low", "gemini-pro-orchestrator", "gemini-pro-orchestrator-neon",
                   "gemini-pro-orchestrator-argon", "haiku"):
            self.assertEqual(report._model(ok), ok)
        for bad in ("sk" + "-ant-" + "api03-abcdefghijklmnop", "claude-opus-5-5-high-AbCd1234Secret", "gh" + "p_0123456789abcdef",
                    "gemini-pro-orchestrator-secretvalue", "claude-opus-abc-high", None):
            self.assertIsNone(report._model(bad))


class Probe(Case):
    def setUp(self):
        super().setUp()
        self.use_models("google")

    def run_probe(self, *argv):
        o = io.StringIO()
        with contextlib.redirect_stdout(o):
            rc = probe.main(["--root", self.root] + list(argv))
        return rc, json.loads(o.getvalue())

    def test_default_uses_recorded_harness_and_exits_zero_on_ok(self):
        native = agy_out(PASS)
        native["structured_output"] = {"answer": "ok"}
        self.shim("agy", native)
        rc, out = self.run_probe()
        self.assertEqual(rc, 0)
        self.assertEqual({k: out[k] for k in ("harness", "family", "model", "rc", "ok", "classification")},
                         {"harness": "agy", "family": "claude", "model": OPUS, "rc": 0, "ok": True, "classification": None})
        self.assertEqual(out["structured"], {"answer": "ok"})
        (name, _, argv, _), = self.calls()
        self.assertEqual(name, "agy")
        self.assertIn("--json-schema", argv)

    def test_nonjson_reply_exits_nonzero_and_cli_harness_uses_cli_model(self):
        self.shim("agy", {"status": "SUCCESS", "conversation_id": "s", "response": "ok"})
        rc, out = self.run_probe()
        self.assertEqual((rc, out["ok"]), (1, False))
        self.shim("claude", claude_out({"answer": "ok"}))
        rc, out = self.run_probe("--harness", "claude")
        self.assertEqual((rc, out["harness"], out["model"], out["ok"]), (0, "claude", "haiku", True))

    def test_quota_is_classified(self):
        self.shim("agy", agy_out(PASS, error="usage limit reached"))
        rc, out = self.run_probe()
        self.assertEqual((rc, out["classification"]), (1, "QUOTA"))

    def test_probe_runs_in_worker_env_without_api_keys(self):
        envlog = os.path.join(self.tmp, "env.log")
        out = self._write("p.out", dict(agy_out(PASS), structured_output={"answer": "ok"}))
        self.author('env > %s; cat %s' % (envlog, out), "agy")
        os.environ["ANTHROPIC_API_KEY"] = "canary-not-a-key"
        self.addCleanup(os.environ.pop, "ANTHROPIC_API_KEY", None)
        rc, res = self.run_probe()
        self.assertEqual((rc, res["harness"]), (0, "agy"))
        with open(envlog) as f:
            self.assertNotIn("canary-not-a-key", f.read())
        with open(probe.__file__, encoding="utf-8") as f:
            self.assertNotIn("API_KEY", f.read())
