"""The pure parts of the two live scripts. No model call, no network, no subprocess."""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import live_default_diff as D  # noqa: E402
import live_named_profile_check as L  # noqa: E402

GOOD = {"judgment": "DONE",
        "author": {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        "review": {"harness": "agy", "model": "gemini-4-neon-high", "rounds": 1, "findings": 0},
        "probe_auth": {"lines": ["auth codex gpt-6.2-sol: ok", "auth agy gemini-4-neon-high: ok"]}}


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class OverseerPath(unittest.TestCase):
    def test_refuses_installed_dirs(self):
        for sub in (".claude", ".gemini", ".codex"):
            p = os.path.join("/h", sub, "skills", "glab-overseer", "scripts", "overseer.py")
            self.assertIn("~/" + sub, L.overseer_problem(p, home="/h"))

    def test_refuses_install_directory_name(self):
        self.assertIn("glab-overseer-install", L.overseer_problem("/x/glab-overseer-install/o.py", home="/h"))

    def test_accepts_a_checkout(self):
        self.assertIsNone(L.overseer_problem("/h/code/repo/skills/glab-overseer/scripts/overseer.py", home="/h"))

    def test_this_checkout_is_accepted_or_in_a_checkout(self):
        self.assertIsNone(L.overseer_problem(L.OVERSEER, home="/nonexistent-home"))


class Env(unittest.TestCase):
    def test_allowlist_without_secrets(self):
        base = {"PATH": "/bin", "HOME": "/h", "CODEX_HOME": "/c", "LC_ALL": "C", "SLURM_JOB_ID": "1",
                "OPENAI_API_KEY": "x", "ANTHROPIC_API_KEY": "x", "GEMINI_API_KEY": "x", "GOOGLE_APPLICATION_CREDENTIALS": "x",
                "GITHUB_TOKEN": "x", "MY_SECRET": "x", "RANDOM_VAR": "x", "OPENAI_BASE_URL": "u"}
        env = L.child_env(base)
        self.assertEqual(env["CODEX_HOME"], "/c")
        self.assertEqual(env["HOME"], "/h")
        self.assertEqual(env["OVERSEER_DISABLE_SLURM"], "1")
        for k in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS",
                  "GITHUB_TOKEN", "MY_SECRET", "RANDOM_VAR", "OPENAI_BASE_URL"):
            self.assertNotIn(k, env)

    def test_codex_home_is_kept_even_though_secretish_filters_run(self):
        self.assertIn("CODEX_HOME", L.child_env({"CODEX_HOME": "/c"}))


class Summary(unittest.TestCase):
    def test_good(self):
        ok, why = L.summary_check(GOOD)
        self.assertTrue(ok, why)

    def test_each_predicate_fails_alone(self):
        def mod(**kw):
            d = {k: (dict(v) if isinstance(v, dict) else v) for k, v in GOOD.items()}
            d.update(kw)
            return d
        bad = [mod(judgment="NEEDS_WORK"),
               mod(author={"harness": "agy", "model": "gpt-6.2-sol", "effort": "high"}),
               mod(author={"harness": "codex", "model": "gpt-6.2-sol", "effort": "low"}),
               mod(review={"harness": "claude", "model": "gemini-4-neon-high", "rounds": 1}),
               mod(review={"harness": "agy", "model": "gemini-4-neon-high", "rounds": 0}),
               mod(probe_auth={"lines": ["auth codex gpt-6.2-sol: ok", "auth agy x: auth failed"]}),
               mod(probe_auth={"lines": []}), mod(probe_auth=None), mod(author=None), mod(review=None)]
        for d in bad:
            self.assertFalse(L.summary_check(d)[0], d)

    def test_probe_lines_keeps_only_auth_lines(self):
        self.assertEqual(L.probe_lines("x\nauth a b: ok\norchestrate x recorded, not launched\nauth c d: no\n"),
                         ["auth a b: ok", "auth c d: no"])


class JudgeOutcome(unittest.TestCase):
    def test_done_only_when_rc_zero_and_parsed_done(self):
        self.assertEqual(L.judge_outcome(0, '{"status": "DONE"}'), ("DONE", None))

    def test_nonzero_rc_with_done_json_is_failed(self):
        j, detail = L.judge_outcome(1, '{"status": "DONE"}')
        self.assertEqual(j, "FAILED")
        self.assertIn("rc=1", detail)

    def test_unparseable_output_is_failed_with_excerpt(self):
        j, detail = L.judge_outcome(0, "Traceback: boom")
        self.assertEqual(j, "FAILED")
        self.assertIn("boom", detail)

    def test_other_parsed_status_is_kept_not_done(self):
        self.assertEqual(L.judge_outcome(0, '{"status": "NEEDS_WORK"}')[0], "NEEDS_WORK")

    def test_orchestrator_and_scripted_paths_use_only_the_parsed_judgment(self):
        src = open(L.__file__).read()
        self.assertNotIn("judgment_status(rj[1]) or", src)
        self.assertNotIn('"DONE" if units', src)


class DeadlineLogic(unittest.TestCase):
    def test_budget_is_min_of_cap_and_left(self):
        clk = FakeClock()
        d = L.Deadline(1950, clock=clk)
        self.assertEqual(d.budget("survey"), 120)
        clk.t += 1900
        self.assertEqual(d.budget("survey"), 50)
        self.assertEqual(d.left(), 50)

    def test_step_that_cannot_finish_is_not_started(self):
        clk = FakeClock()
        d = L.Deadline(100, clock=clk)
        self.assertIsNone(d.budget("review"))
        self.assertIsNone(d.budget("orchestrator-check:base"))
        self.assertIsNotNone(d.budget("survey"))

    def test_check_records_incomplete(self):
        clk = FakeClock()
        c = L.Check("o", "a", L.Deadline(100, clock=clk), None)
        self.assertIsNone(c.step("review"))
        self.assertEqual(c.incomplete, ["review"])
        self.assertIsNotNone(c.step("survey"))

    def test_done_records_first_failure_only(self):
        c = L.Check("o", "a", L.Deadline(100), None)
        c.done("survey")
        c.done("select", False, "boom")
        c.done("approve", False, "later")
        self.assertEqual(c.finished, ["survey", "select", "approve"])
        self.assertEqual(c.failed, "select: boom")


class Orchestrator(unittest.TestCase):
    def test_argv_is_workspace_write_never_bypass(self):
        argv = L.orchestrator_argv("/s", "/s/.git", [])
        self.assertIn("workspace-write", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "gpt-6.2-astra")
        self.assertIn('model_reasoning_effort="high"', argv)
        for a in argv:
            self.assertNotIn("danger", a)
            self.assertNotIn("bypass", a)

    def test_forbidden_settings_refused(self):
        with self.assertRaises(ValueError):
            L.orchestrator_argv("/s", "/s/.git", ["--dangerously-bypass-approvals-and-sandbox"])
        with self.assertRaises(ValueError):
            L.orchestrator_argv("/s", "/s/.git", ["--sandbox", "danger-full-access"])

    def test_escalation_is_cumulative_one_setting_at_a_time(self):
        att = L.sandbox_attempts("/c", "/g", "/t")
        self.assertEqual([n for n, _ in att], ["base", "network_access", "codex_home", "gemini_home", "tmp"])
        self.assertEqual(att[0][1], [])
        self.assertEqual(att[1][1], ["-c", "sandbox_workspace_write.network_access=true"])
        for (_, a), (_, b) in zip(att, att[1:]):
            self.assertEqual(b[:len(a)], a)
            self.assertGreater(len(b), len(a))
        for _, args in att:
            L.orchestrator_argv("/s", "/s/.git", args)

    def test_prompt_names_only_overseer_commands(self):
        p = L.orchestrator_prompt("/o/overseer.py", "/s")
        self.assertIn("RESULT: done", p)
        self.assertIn("never use git directly", p)

    def test_jsonl_errors(self):
        text = '{"type":"error","message":"boom"}\nnot json\n{"type":"turn.failed","error":{"message":"bad"}}\n'
        self.assertEqual(L._jsonl_errors(text), "boom | bad")

    def test_dispositions_accept_none(self):
        d = L.dispositions_for({"findings": [{"id": "f1", "severity": "blocking"}, {"id": "f2", "severity": "nit"}]})
        self.assertEqual(d["f1"]["ruling"], "inconclusive")
        self.assertEqual(d["f2"]["ruling"], "dismissed")
        self.assertNotIn("accepted", {v["ruling"] for v in d.values()})


class DefaultDiff(unittest.TestCase):
    BASE_G = "google: plan=p, code=c, review=HISTID (code: hydrogen)\n"
    BRANCH_G = "google: plan=p, code=c, review=gemini-4-hydrogen-high (code: hydrogen)\n"

    def test_normalise_only_path_and_time(self):
        t = D.normalise("at 2026-01-02T03:04:05Z in /tmp/s/x keep 4-5", "/tmp/s")
        self.assertEqual(t, "at <TIME> in <SCRATCH>/x keep 4-5")

    def test_historical_ok_only_for_exact_substitution(self):
        v = D.historical_verdict("a\n" + self.BASE_G, "a\n" + self.BRANCH_G, "HISTID")
        self.assertTrue(v["ok"], v)
        self.assertEqual(v["changed_lines"], 2)

    def test_historical_fails_when_nothing_changed(self):
        v = D.historical_verdict(self.BRANCH_G, self.BRANCH_G, "HISTID")
        self.assertFalse(v["ok"])
        self.assertEqual(v["changed_lines"], 0)

    def test_historical_fails_on_extra_change(self):
        v = D.historical_verdict("x=1\n" + self.BASE_G, "x=2\n" + self.BRANCH_G, "HISTID")
        self.assertFalse(v["ok"])

    def test_historical_fails_without_hydrogen_reviewer(self):
        v = D.historical_verdict(self.BASE_G, "google: review=gemini-4-neon-high\n", "HISTID")
        self.assertFalse(v["ok"])

    def test_live_ok_identical_and_reviewer_only(self):
        self.assertTrue(D.live_verdict(self.BRANCH_G, self.BRANCH_G)["ok"])
        self.assertTrue(D.live_verdict("google: review=gemini-3-hydrogen-high\n", self.BRANCH_G)["ok"])

    def test_live_fails_on_other_line_or_no_hydrogen(self):
        self.assertFalse(D.live_verdict("n=1\n" + self.BRANCH_G, "n=2\n" + self.BRANCH_G)["ok"])
        self.assertFalse(D.live_verdict("", "google: review=gemini-4-neon-high\n")["ok"])

    def test_wrapper_script_quotes_and_execs(self):
        s = D.wrapper_script("/bin/real agy", "I'D")
        self.assertIn("'/bin/real agy'", s)
        self.assertIn("'I'\\''D'", s)
        self.assertIn('exec ', s)

    def test_all_ok_needs_every_host_and_listing(self):
        full = {k: {h: {"ok": True} for h in D.HOSTS} for k in D.LISTINGS}
        self.assertTrue(D.all_ok(full))
        part = {k: dict(v) for k, v in full.items()}
        part["live"]["claude"] = {"ok": False}
        self.assertFalse(D.all_ok(part))
        del part["live"]["claude"]
        self.assertFalse(D.all_ok(part))

    def test_scripts_are_not_collected(self):
        for n in ("live_default_diff.py", "live_named_profile_check.py"):
            self.assertFalse(n.startswith("test_"))


if __name__ == "__main__":
    unittest.main()
