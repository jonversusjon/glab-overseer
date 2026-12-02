"""The codex harness for authors and fixers under a named routing profile, and its output parser."""
import json
import os
import re

import test_named_profiles_default as D
import test_slurm_executors as SE
import test_u4 as U4
import test_u5 as U5
import test_u6 as U6
from helpers import fake_codex_calls, install_fake_codex, plan_copy, set_fake_codex_mode

from overseer import adapters, approval, execution as X, workspace as W

HELP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "named_profiles", "codex_exec_help.txt")
SK = "sk-test-not-a-real-key"


def jsonl(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


GOOD = jsonl({"type": "thread.started", "thread_id": "11111111-2222-3333-4444-555555555555"},
             {"type": "turn.started"},
             {"type": "item.completed", "item": {"id": "i0", "type": "reasoning", "text": "thinking"}},
             {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "first"}},
             {"type": "item.completed", "item": {"id": "i2", "type": "agent_message", "text": "final answer"}},
             {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 4}})


class Parse(U5.unittest.TestCase):
    def test_success_is_parsed_into_the_standard_result(self):
        r = adapters.parse_result("openai", 0, GOOD, "", harness="codex")
        self.assertEqual((r["ok"], r["family"], r["text"], r["session_id"]),
                         (True, "openai", "final answer", "11111111-2222-3333-4444-555555555555"))
        self.assertEqual(r["usage"], {"input_tokens": 3, "output_tokens": 4})
        self.assertIsNone(r["classification"])
        self.assertEqual(adapters.parse_codex(0, GOOD, ""), r)

    def failing(self, message, rc=1, kind="turn.failed"):
        err = {"type": "error", "message": message}
        done = {"type": "turn.failed", "error": {"message": message}}
        out = jsonl({"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}, err, done)
        return adapters.parse_codex(rc, out, "")

    def test_quota_and_auth_are_classified(self):
        r = self.failing("You've hit your usage limit. Upgrade or try again later.")
        self.assertEqual((r["ok"], r["classification"], r["signature"]["name"]), (False, "QUOTA", "usage-limit"))
        r = self.failing("unexpected status 401 Unauthorized: missing bearer or basic authentication")
        self.assertEqual((r["ok"], r["classification"]), (False, "AUTH"))
        r = self.failing("You are not logged in. Please run codex login.")
        self.assertEqual(r["classification"], "AUTH")
        r = self.failing("Quota exceeded for this account")
        self.assertEqual(r["classification"], "QUOTA")
        r = self.failing("something odd happened")
        self.assertEqual(r["classification"], "UNKNOWN")
        r = self.failing("stream disconnected: 503 Service Unavailable")
        self.assertEqual(r["classification"], "TRANSIENT")

    def test_stderr_and_exit_code_classify_when_no_event_says_why(self):
        r = adapters.parse_codex(1, "", "Error: 401 Unauthorized")
        self.assertEqual((r["ok"], r["classification"]), (False, "AUTH"))
        r = adapters.parse_codex(127, "", "")
        self.assertEqual((r["ok"], r["classification"]), (False, "CONFIG"))
        r = adapters.parse_codex(None, "", "")
        self.assertEqual((r["ok"], r["classification"], r["signature"]["name"]), (False, "UNKNOWN", "timeout"))

    def test_a_clean_exit_without_a_completed_turn_or_message_is_not_ok(self):
        for out in ("", "not json\n", jsonl({"type": "thread.started", "thread_id": "t"}),
                    jsonl({"type": "thread.started", "thread_id": "t"}, {"type": "turn.completed", "usage": {}})):
            self.assertFalse(adapters.parse_codex(0, out, "")["ok"], out)
        r = adapters.parse_codex(0, GOOD, "")
        self.assertTrue(r["ok"])
        self.assertFalse(adapters.parse_codex(1, GOOD, "")["ok"])  # a nonzero exit is never success

    def test_existing_claude_and_agy_classification_is_unchanged(self):
        self.assertEqual(adapters.classify_failure("claude", 1, "usage limit reached", "")[0], "QUOTA")
        self.assertEqual(adapters.classify_failure("google", 1, "401 Unauthorized", "")[0], "UNKNOWN")
        with self.assertRaises(ValueError):
            adapters.classify_failure("bogus", 1, "", "")
        self.assertEqual(adapters.classify_failure("openai", 1, "401 Unauthorized", "", harness="codex")[0], "AUTH")
        self.assertEqual(adapters.FAMILIES, ("claude", "google"))
        self.assertEqual(adapters.BINARY, {"claude": "claude", "google": "agy"})


class Argv(U5.unittest.TestCase):
    def test_argv_is_exactly_the_documented_one(self):
        self.assertEqual(adapters.build_codex_argv("gpt-6.2-sol", "high", "/w/tree", "/p/.git"), [
            "codex", "-a", "never", "exec", "--json", "--skip-git-repo-check", "--model", "gpt-6.2-sol",
            "-c", 'model_reasoning_effort="high"', "--sandbox", "workspace-write", "--add-dir", "/p/.git",
            "-C", "/w/tree", "-"])

    def test_every_flag_is_in_the_recorded_help_and_the_bypass_flag_is_never_used(self):
        with open(HELP, encoding="utf-8") as f:
            help_text = f.read()
        argv = adapters.build_codex_argv("m", "low", "/w", "/g")
        for flag in [a for a in argv if a.startswith("-") and a != "-"]:
            self.assertRegex(help_text, r"(^|\s)%s[ ,\n]" % re.escape(flag), flag)
        self.assertIn("-a, --ask-for-approval", help_text)
        self.assertIn("workspace-write", help_text)
        self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", argv)
        self.assertNotIn("danger-full-access", argv)
        self.assertNotIn("--json-schema", help_text)  # codex exec has --output-schema only

    def test_bad_arguments_are_refused(self):
        for bad in (("", "high", "/w", "/g"), ("m", "huge", "/w", "/g"), ("m", "high", "", "/g"), ("m", "high", "/w", "")):
            with self.assertRaises(ValueError):
                adapters.build_codex_argv(*bad)

    def test_prepare_writes_the_task_outside_the_worktree_and_pipes_the_pointer(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            wt, td = os.path.join(d, "wt"), os.path.join(d, "inv")
            os.makedirs(wt)
            p = adapters.prepare_codex("author", "gpt-6.2-sol", "high", "do it", wt, "/p/.git", task_dir=td)
            self.assertEqual(p["stdin"], "Read the file %s and follow it exactly." % os.path.join(td, "task.md"))
            self.assertEqual(open(p["prompt_file"]).read(), "do it")
            self.assertEqual((p["transport"], p["cwd"], os.listdir(wt)), ("stdin", wt, []))
            rv = adapters.prepare_codex("reviewer", "gpt-6.2-astra", "high", "judge it", wt, None,
                                        task_dir=os.path.join(d, "r"), schema={"type": "object"})
            self.assertEqual(rv["argv"], ["codex", "-a", "never", "exec", "--json", "--skip-git-repo-check", "--model",
                                          "gpt-6.2-astra", "-c", 'model_reasoning_effort="high"', "--sandbox",
                                          "read-only", "-C", wt, "-"])
            self.assertIn('{"type":"object"}', open(rv["prompt_file"]).read())
            with self.assertRaises(ValueError):
                adapters.prepare_codex("planner", "m", "high", "t", wt, "/g", task_dir=os.path.join(d, "x"))
            with self.assertRaises(ValueError):
                adapters.prepare_codex("author", "m", "high", "t", wt, None, task_dir=os.path.join(d, "y"))
            with self.assertRaises(ValueError):
                adapters.prepare_codex("author", "m", "high", "t", wt, "/g", task_dir=os.path.join(wt, "inside"))


class Case(U6.Case):
    def setUp(self):
        super().setUp()
        self.codex_state = os.path.join(self.tmp, "codex-state")
        install_fake_codex(self.shims, self.codex_state)
        self.author(D.FAKE_AGY % os.path.join(D.FIX, "agy_models_gemini4.txt"), "agy")
        self.codex_home = os.path.join(self.tmp, "codex-home")
        os.environ["CODEX_HOME"] = self.codex_home
        os.environ["OPENAI_API_KEY"] = SK  # present in the supervisor's environment; must never reach a child
        os.environ["SOME_VENDOR_API_KEY"] = SK
        rc, out, err = self.cli("models", "--profile", "astra-sol-neon")
        self.assertEqual(rc, 0, err)

    def dispatch_and_judge(self):
        self.approve()
        rc, out, err = self.cli("dispatch", "--unit", "alpha")
        self.assertEqual(rc, 0, err)
        self.wait_done()
        rc, out, err = self.cli("judge", "alpha")
        return json.loads(out)

    def intent(self, seq="01-author"):
        return X._load(os.path.join(self.attempt_dir(), "inv", seq, "intent.json"))

    def exec_calls(self):
        return [c for c in fake_codex_calls(self.codex_state) if "exec" in c["args"]]

    def expected_argv(self):
        return ["-a", "never", "exec", "--json", "--skip-git-repo-check", "--model", "gpt-6.2-sol",
                "-c", 'model_reasoning_effort="high"', "--sandbox", "workspace-write",
                "--add-dir", os.path.realpath(os.path.join(self.root, ".git")), "-C", self.wt(), "-"]


class Dispatch(Case):
    def test_profiled_dispatch_launches_codex_exec_with_the_exact_argv(self):
        j = self.dispatch_and_judge()
        self.assertEqual(j["status"], "DONE", j["reasons"])
        inv = self.intent()
        self.assertEqual(os.path.basename(inv["argv"][0]), "codex")
        self.assertEqual(inv["argv"][1:], self.expected_argv())
        self.assertEqual(inv["cwd"], self.wt())
        (call,) = self.exec_calls()
        self.assertEqual(call["args"], self.expected_argv())
        self.assertEqual(call["cwd"], self.wt())
        task = os.path.join(self.attempt_dir(), "inv", "01-author", "task.md")
        self.assertEqual(call["stdin"], "Read the file %s and follow it exactly." % task)
        self.assertIn("Write alpha.", open(task).read())
        self.assertEqual(U5.sh(self.wt(), "status", "--porcelain", "--ignored"), "")  # nothing written into the worktree
        self.assertEqual(U5.sh(self.wt(), "log", "-1", "--format=%an"), "w")

    def test_the_attempt_records_codex_model_and_effort_and_status_and_report_show_them(self):
        self.dispatch_and_judge()
        route = self.intent()["route"]
        self.assertEqual(route, {"profile": "astra-sol-neon", "role": "code", "harness": "codex",
                                 "model": "gpt-6.2-sol", "effort": "high", "family": "openai"})
        rc, out, err = self.cli("status")
        self.assertIn("    worker: gpt-6.2-sol high via codex", out.splitlines())
        self.assertEqual(json.loads(self.cli("status", "--json")[1])["plans"]["demo"]["units"]["alpha"]["worker"],
                         "gpt-6.2-sol high via codex")
        rep = os.path.join(self.tmp, "report")
        self.assertEqual(self.cli("report", "--public", "--out", rep)[0], 0)
        md = open(os.path.join(rep, "report.md")).read()
        self.assertIn("workers gpt-6.2-sol high via codex", md)
        att = json.load(open(os.path.join(rep, "report.json")))["plans"][0]["units"][0]["attempts"][0]
        self.assertEqual(att["workers"], [{"family": "openai", "model": "gpt-6.2-sol", "route": "gpt-6.2-sol high via codex"}])

    def test_no_api_key_reaches_the_child_and_the_login_variables_do(self):
        self.dispatch_and_judge()
        (call,) = self.exec_calls()
        bad = [k for k in call["env_names"] if k.endswith("_API_KEY") or k.startswith(("OPENAI_", "ANTHROPIC_"))]
        self.assertEqual(bad, [])
        self.assertEqual(call["codex_home"], self.codex_home)
        self.assertEqual(call["home"], self.tmp)
        self.assertNotIn(SK, json.dumps(self.intent()))
        env_blob = open(os.path.join(self.attempt_dir(), "inv", "01-author", "run.sh")).read()
        self.assertNotIn(SK, env_blob)

    def test_a_fixer_launches_through_codex_with_the_same_argv(self):
        self.assertEqual(self.dispatch_and_judge()["status"], "DONE")
        p = os.path.join(self.tmp, "fix.md")
        open(p, "w").write("Fix the thing the reviewer found.\n")
        rc, out, err = self.cli("fix", "alpha", "--prompt-file", p)
        self.assertEqual((rc, json.loads(out)["invocation"]), (0, "02-fixer"), err)
        self.wait_done()
        inv = self.intent("02-fixer")
        self.assertEqual((inv["kind"], inv["cwd"]), ("fixer", self.wt()))
        self.assertEqual(inv["argv"][1:], self.expected_argv())
        self.assertEqual(inv["route"]["model"], "gpt-6.2-sol")
        calls = self.exec_calls()
        self.assertEqual([c["args"] for c in calls], [self.expected_argv()] * 2)
        self.assertIn("Fix the thing the reviewer found.",
                      open(os.path.join(self.attempt_dir(), "inv", "02-fixer", "task.md")).read())

    def test_quota_and_auth_streams_from_the_child_classify_correctly(self):
        for mode, cls in (("quota", "QUOTA"), ("auth", "AUTH")):
            set_fake_codex_mode(self.codex_state, mode)
            self.approve()
            rc, out, err = self.cli("dispatch", "--unit", "alpha", *(["--after-quota"] if mode == "auth" else []))
            self.assertEqual(rc, 0, err)
            self.wait_done()
            invs = sorted(os.listdir(os.path.join(self.attempt_dir(n=1 if mode == "quota" else 2), "inv")))
            d = os.path.join(self.attempt_dir(n=1 if mode == "quota" else 2), "inv", invs[-1])
            res = adapters.parse_result("openai", X.invocation_status(d, True)["rc"],
                                        open(os.path.join(d, "stdout.log")).read(),
                                        open(os.path.join(d, "stderr.log")).read(), harness="codex")
            self.assertEqual((res["ok"], res["classification"]), (False, cls), mode)

    def test_a_profiled_code_role_on_the_claude_harness_adds_the_effort(self):
        import copy
        sel = json.load(open(os.path.join(self.root, ".overseer", "models.json")))
        sel["routing_profile"]["table"]["roles"]["code"] = {"harness": "claude", "model": "claude-sonnet-5-5",
                                                            "effort": "high", "family": "anthropic"}
        with open(os.path.join(self.root, ".overseer", "models.json"), "w") as f:
            json.dump(sel, f)
        route = W.profile_route(self.root)
        self.assertEqual((route["harness"], route["model"], route["effort"]), ("claude", "claude-sonnet-5-5", "high"))
        argv, stdin = W._route_prepare(route, "t", self.root, os.path.join(self.tmp, "i1"), None)
        self.assertEqual(argv[:9], ["claude", "-p", "--permission-mode", "auto", "--model", "claude-sonnet-5-5",
                                    "--effort", "high", "--output-format"])
        self.assertIsNone(stdin)


class Unprofiled(U6.Case):
    """No profile selected: the author argv is what the base built, for claude and for agy."""

    def test_claude_host_argv_is_unchanged(self):
        self.run_unit('mkdir -p src; echo hi > src/alpha.py; git add src; %s' % U5.COMMIT, expect="DONE")
        inv = X._load(os.path.join(self.attempt_dir(), "inv", "01-author", "intent.json"))
        task = os.path.join(self.attempt_dir(), "inv", "01-author", "task.md")
        self.assertEqual(inv["argv"][1:], ["-p", "--permission-mode", "auto", "--model", "sonnet", "--output-format",
                                           "json", "Read the file %s and follow it exactly." % task])
        self.assertNotIn("route", inv)

    def test_google_host_argv_is_unchanged(self):
        self.write_models("google")
        self.run_unit("mkdir -p src; echo hi > src/alpha.py", name="agy", expect="DONE")
        inv = X._load(os.path.join(self.attempt_dir(), "inv", "01-author", "intent.json"))
        task = os.path.join(self.attempt_dir(), "inv", "01-author", "task.md")
        self.assertEqual(inv["argv"][1:], ["-p", "Read the file %s and follow it exactly." % task, "--model",
                                           "gemini-9-argon-high", "--dangerously-skip-permissions", "--sandbox",
                                           "--output-format", "json"])
        self.assertNotIn("route", inv)
        out = self.cli("status")[1]
        self.assertNotIn("worker:", out)


class SlurmCodex(SE.CodeUnitRetry):
    """A profiled author submitted as a batch job carries the same codex argv, route and login variable."""
    test_preempted_author_is_failed_unreviewed_and_the_retry_has_a_fresh_worktree = None  # not this class's test

    def test_codex_author_is_submitted_through_slurm_with_the_route_recorded(self):
        state = os.path.join(self.tmp, "codex-state")
        install_fake_codex(self.shims, state)
        self.author(D.FAKE_AGY % os.path.join(D.FIX, "agy_models_gemini4.txt"), "agy")
        os.environ["CODEX_HOME"] = os.path.join(self.tmp, "codex-home")
        os.environ["OPENAI_API_KEY"] = SK
        rc, out, err = self.cli("models", "--profile", "astra-sol-neon")
        self.assertEqual(rc, 0, err)
        p = plan_copy()
        p["scope"] = ["src/**", "tests/**"]
        p["slurm"] = dict(U4.SLURM)
        p["caps"] = {"workers": 2, "attempts": 1}
        p["units"] = [dict(self.UNIT)]
        self.assertEqual(approval.approve_plan(self.root, p, "me")["status"], "updated")
        rc, out, err = self.cli("dispatch", "--unit", "alpha")
        self.assertEqual(rc, 0, err)
        inv = X._load(os.path.join(self.attempt_dir("alpha", 1), "inv", "01-author", "intent.json"))
        wt = os.path.join(self.attempt_dir("alpha", 1), "worktree")
        self.assertEqual(inv["backend"], "slurm")
        self.assertEqual(os.path.basename(inv["argv"][0]), "codex")
        self.assertEqual(inv["argv"][1:], ["-a", "never", "exec", "--json", "--skip-git-repo-check", "--model",
                                           "gpt-6.2-sol", "-c", 'model_reasoning_effort="high"', "--sandbox",
                                           "workspace-write", "--add-dir", os.path.realpath(os.path.join(self.root, ".git")),
                                           "-C", wt, "-"])
        self.assertEqual((inv["route"]["harness"], inv["route"]["model"], inv["route"]["effort"]),
                         ("codex", "gpt-6.2-sol", "high"))
        self.assertEqual(inv["env_extras"], {"CODEX_HOME": os.environ["CODEX_HOME"]})
        self.assertIn("slurm", inv)
        self.assertNotIn(SK, json.dumps(inv))
        self.assertEqual(len(self.calls()), 1)  # one sbatch submission
