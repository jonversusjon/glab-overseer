"""Slurm executors: workers cap 12, --no-requeue, the cpu 2-job check, preemption recorded and retried.

The fake sbatch/squeue/sacct/scancel/scontrol and the handshake record come from test_u4; the git
project and the claude shim come from test_u5. Nothing here talks to a real scheduler.
"""
import contextlib
import io
import json
import os
import shutil
import unittest
from unittest import mock

from helpers import plan_copy

import live_slurm_executor_check as L
import test_u4 as U4
import test_u5 as U5
from test_u3 import make_plan

from overseer import approval, cli, execution as X, judge as J, paths, plan as P, slurm as S, store, workspace as W

SLURM = dict(U4.SLURM, partition="batch-cpu")

# squeue shim: the cpu check asks for `-t RUNNING -o %T|%P`; everything else keeps U4's behaviour
CPU_SQUEUE = '''case "$*" in *"%T|%P"*)
  echo "$*" >> "$F/squeue.cpu.args"
  [ -f "$F/squeue.cpu.hang" ] && sleep 30
  cat "$F/squeue.cpu" 2>/dev/null
  exit $(cat "$F/squeue.cpu.rc" 2>/dev/null || echo 0);;
esac
'''


# sacct that answers for the sbatch call whose job id is asked about (jobs get 4242, 4243, ...)
SACCT = '''[ -f "$F/sacct.sleep" ] && sleep $(cat "$F/sacct.sleep")
prev=; for a; do [ "$prev" = -j ] && id=$a; prev=$a; done
line=$(sed -n "$((id - 4241))p" "$F/sbatch.calls")
name=; prev=; for w in $line; do [ "$prev" = --job-name ] && name=$w; prev=$w; done
if [ -f "$F/sacct.state" ]; then
  read st ec < "$F/sacct.state"
  echo "$id|$st|$ec|$name"; echo "$id.batch|$st|$ec|batch"; exit 0
fi
echo "sacct: error: Problem talking to the database: Connection timed out" >&2; exit 1'''
SBATCH = U4.SHIMS["sbatch"].replace("echo 4242", "echo $((4241 + $(sed -n '$=' \"$F/sbatch.calls\")))")


def cli_run(root, *args):
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        rc = cli.main(["--root", root] + list(args))
    return rc, o.getvalue(), e.getvalue()


class Caps(unittest.TestCase):
    def errs(self, workers):
        p = plan_copy()
        p["caps"] = {"workers": workers}
        return P.validate_plan(p)[0]

    def test_workers_12_validates_and_13_is_refused(self):
        self.assertEqual(self.errs(12), [])
        self.assertIn("caps.workers 13 exceeds the maximum 12", self.errs(13))

    def test_attempts_and_review_rounds_limits_unchanged(self):
        self.assertEqual((P.CAP_MAX["attempts"], P.CAP_MAX["review_rounds"], P.CAP_MAX["workers"]), (2, 3, 12))
        for k, v in (("attempts", 3), ("review_rounds", 4)):
            p = plan_copy()
            p["caps"] = {k: v}
            self.assertTrue(any("caps.%s %d exceeds the maximum" % (k, v) in e for e in P.validate_plan(p)[0]))

    def test_omitted_workers_still_default_to_3(self):
        self.assertEqual(P.CAP_DEFAULT, {"workers": 3, "attempts": 2, "review_rounds": 3})
        p = plan_copy()
        p.pop("caps", None)
        self.assertEqual(P.normalize_plan(p)["caps"], {"workers": 3, "attempts": 2, "review_rounds": 3})
        self.assertEqual(W.caps_of({})["workers"], 3)
        self.assertEqual(W.caps_of({"caps": {"attempts": 1}}), {"workers": 3, "attempts": 1, "review_rounds": 3})
        self.assertEqual(W.caps_of({"caps": {"workers": 12}})["workers"], 12)

    def test_project_slots_is_12(self):
        self.assertEqual(X.PROJECT_SLOTS, 12)


class Fakes(U4.SlurmCase):
    """U4's fake scheduler plus a cpu-aware squeue and helpers for a plan on a chosen partition."""

    def setUp(self):
        super().setUp()
        self.shim("squeue", "F=%s\n%s%s" % (self.F, CPU_SQUEUE, U4.SHIMS["squeue"]))
        self.shim("sacct", "F=%s\n%s" % (self.F, SACCT))
        self.shim("sbatch", "F=%s\n%s" % (self.F, SBATCH))
        self.cli = lambda *a: cli_run(self.root, *a)

    def plan_on(self, pid, partition, unit_slurm=None, plan_slurm=True):
        p = make_plan(pid, 1)
        p["slurm"] = dict(SLURM, partition=partition) if plan_slurm else {k: v for k, v in SLURM.items() if k != "partition"}
        if unit_slurm:
            p["units"][0]["slurm"] = unit_slurm
        approval.approve_plan(self.root, p, "me")
        return p

    def attempts(self, plan="sl", uid="j1"):
        return approval.load_unit_state(self.root, plan, uid)["counters"]["attempts"]

    def argv(self):
        return self.calls()[-1].split()

    def judge(self, uid="j1", plan="sl"):
        return J.judge_unit(self.root, plan, self.unit(plan, uid))

    def classification(self, n, uid="j1", plan="sl"):
        return X._load(os.path.join(paths.attempt_dir(self.root, plan, uid, n), "classification.json"))

    def preempt_sacct(self):
        self.fake("sacct.state", "PREEMPTED 0:15")

    def next_lines(self):
        rc, out, err = self.cli("next", "--plan", "sl")
        self.assertEqual(rc, 0, err)
        return [l for l in out.splitlines() if l.strip() and " j1" in l]


class Submission(Fakes):
    def test_sbatch_carries_plan_partition_and_no_requeue(self):
        self.dispatch()
        a = self.argv()
        self.assertIn("--no-requeue", a)
        self.assertEqual(a[a.index("--partition") + 1], "batch-cpu")

    def test_unit_partition_overrides_the_plan_partition(self):
        self.plan_on("up", "batch-cpu", unit_slurm={"partition": "special"})
        self.dispatch("j1", "up")
        a = self.argv()
        self.assertEqual(a[a.index("--partition") + 1], "special")
        self.assertIn("--no-requeue", a)

    def test_missing_partition_is_refused_then_a_unit_partition_is_honoured(self):
        self.plan_on("np", None, plan_slurm=False)
        with self.assertRaisesRegex(S.SlurmError, "missing: partition"):
            self.dispatch("j1", "np")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.attempts("np"), 0)
        self.plan_on("np2", None, unit_slurm={"partition": "chosen"}, plan_slurm=False)
        self.dispatch("j1", "np2")
        a = self.argv()
        self.assertEqual((a[a.index("--partition") + 1], "--no-requeue" in a), ("chosen", True))


class CpuCheck(Fakes):
    def cpu_plan(self, partition="cpu"):
        self.plan_on("cp", partition)
        return "cp"

    def test_refused_at_two_running_cpu_jobs_before_an_attempt(self):
        self.fake("squeue.cpu", "RUNNING|cpu\nRUNNING|cpu\nPENDING|cpu\n")
        with self.assertRaises(S.SlurmError) as cm:
            self.dispatch("j1", self.cpu_plan())
        msg = str(cm.exception)
        for needle in ("cpu partition allows 2 running jobs per user", "cpu_preemptible", "cpu_batch"):
            self.assertIn(needle, msg)
        self.assertEqual(self.attempts("cp"), 0)
        self.assertEqual(self.calls(), [])

    def test_allowed_at_one_running_cpu_job(self):
        self.fake("squeue.cpu", "RUNNING|cpu\nRUNNING|cpu_batch\nPENDING|cpu\n")
        rec = self.dispatch("j1", self.cpu_plan())
        self.assertEqual(rec["launch"]["job_id"], "4242")
        self.assertIn("-t", open(os.path.join(self.F, "squeue.cpu.args")).read())

    def test_other_partitions_are_not_checked(self):
        self.fake("squeue.cpu", "RUNNING|cpu\nRUNNING|cpu\n")
        self.dispatch("j1", "sl")
        self.dispatch("j1", self.cpu_plan("cpu_batch"))
        self.assertIn("--no-requeue", self.argv())
        self.assertFalse(os.path.exists(os.path.join(self.F, "squeue.cpu.args")))

    def test_partition_list_containing_cpu_is_checked_exactly(self):
        self.fake("squeue.cpu", "RUNNING|cpu\nRUNNING|cpu\n")
        with self.assertRaisesRegex(S.SlurmError, "2 running jobs"):
            self.dispatch("j1", self.cpu_plan("cpu_batch,cpu"))
        self.assertEqual(self.dispatch("j1", self.cpu_plan("cpu_batch,cpu_preemptible"))["launch"]["job_id"], "4242")

    def test_failed_or_timed_out_squeue_refuses(self):
        self.fake("squeue.cpu", "")
        self.fake("squeue.cpu.rc", "1")
        with self.assertRaisesRegex(S.SlurmError, "cannot tell"):
            self.dispatch("j1", self.cpu_plan())
        self.unfake("squeue.cpu.rc")
        self.fake("squeue.cpu.hang")
        with mock.patch.object(S, "QUERY_TIMEOUT", 1), self.assertRaisesRegex(S.SlurmError, "timed out"):
            self.dispatch("j1", self.cpu_plan())
        self.assertEqual((self.attempts("cp"), self.calls()), (0, []))


class Preemption(Fakes):
    def dispatch_and_preempt(self):
        rec = self.dispatch()
        self.preempt_sacct()
        return rec

    def test_preempted_in_sacct_is_failed_and_recorded_not_done(self):
        rec = self.dispatch_and_preempt()
        out = os.path.join(paths.attempt_dir(self.root, "sl", "j1", 1), "outputs")
        with open(os.path.join(out, "r.txt"), "w") as f:  # even a complete-looking output and a clean wrapper exit
            f.write("fine\n")
        self.exit_rec(rec, 0)
        st = self.status(rec)
        self.assertEqual((st["state"], st["verdict"], st.get("preempted")), ("EXITED", "FAILED", True))
        ev = self.evidence(rec)
        self.assertEqual((ev["verdict"], ev["preempted"], ev["classification"]), ("FAILED", True, "PREEMPTED"))
        j = self.judge()
        self.assertEqual((j["status"], j["preempted"], j["classification"]), ("FAILED", True, "PREEMPTED"))
        c = self.classification(1)
        self.assertEqual((c["class"], c["preempted"]), ("PREEMPTED", True))
        self.assertEqual(X.preempted_count(self.root, "sl", "j1"), 1)

    def test_preemption_log_line_marks_the_attempt_preempted(self):
        rec = self.dispatch()
        adir = paths.attempt_dir(self.root, "sl", "j1", 1)
        self.fake("sacct.state", "CANCELLED 0:15")
        with open(os.path.join(adir, "slurm-4242.err"), "w") as f:
            f.write("slurmstepd: error: *** JOB 4242 CANCELLED AT 2026-01-01T00:00:00 DUE TO PREEMPTION ***\n")
        self.assertTrue(self.status(rec)["preempted"])
        self.assertEqual(self.judge()["classification"], "PREEMPTED")

    def test_a_plain_cancellation_is_not_preemption(self):
        rec = self.dispatch()
        self.fake("sacct.state", "CANCELLED 0:15")
        self.assertNotIn("preempted", self.status(rec))
        self.assertEqual(self.judge()["status"], "FAILED")
        self.assertIsNone(self.classification(1))
        self.assertEqual(X.preempted_count(self.root, "sl", "j1"), 0)
        self.assertIn("attempt a1 FAILED", self.next_lines()[0])

    def test_next_offers_retry_without_consuming_an_attempt_and_the_retry_is_new(self):
        rec1 = self.dispatch_and_preempt()
        self.judge()
        self.assertEqual(self.next_lines(), ["retry j1 (preempted; does not consume an attempt) a1 preemption 1 of 3"])
        rec2 = self.dispatch()  # attempts cap is 2: a2 is allowed and so would a3 be
        self.assertEqual((rec2["attempt"], self.attempts()), (2, 2))
        self.assertNotEqual(rec1["token"], rec2["token"])
        self.assertTrue(os.path.isdir(os.path.join(paths.attempt_dir(self.root, "sl", "j1", 2), "outputs")))
        self.judge()
        self.assertEqual(self.next_lines(), ["retry j1 (preempted; does not consume an attempt) a2 preemption 2 of 3"])
        self.assertEqual(self.dispatch()["attempt"], 3)  # a third attempt although caps.attempts is 2
        status = self.cli("status", "--json")[1]
        self.assertEqual(json.loads(status)["plans"]["sl"]["units"]["j1"]["preempted"], 2)

    def test_fourth_preemption_stops_and_survives_a_restart(self):
        for n in (1, 2, 3):
            self.dispatch_and_preempt()
            self.judge()
            self.assertTrue(self.next_lines()[0].startswith("retry j1 (preempted"), n)
        self.assertEqual(self.dispatch()["attempt"], 4)
        self.judge()
        lines = self.next_lines()
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("stop j1"), lines)
        self.assertIn("preempted", lines[0])
        with self.assertRaisesRegex(X.ExecutionError, "preempted 4 times"):
            self.dispatch()
        self.assertEqual(X.preempted_count(self.root, "sl", "j1"), 4)  # counted from records, nothing in memory
        self.assertIn("preempted=4", self.cli("status")[1])

    def test_a_non_preempted_failure_still_consumes_the_attempts_cap(self):
        self.dispatch_and_preempt()
        self.judge()
        self.dispatch()
        self.fake("sacct.state", "FAILED 1:0")
        self.judge()
        self.assertEqual(self.next_lines()[0].split(":")[0], "retry j1")
        self.dispatch()
        self.judge()
        self.assertTrue(self.next_lines()[0].startswith("stop j1"))  # a1 preempted, a2 and a3 failed: 2 consumed

    def test_requeued_job_is_cancelled_and_recorded_as_preempted(self):
        rec = self.dispatch()
        self.fake("squeue.state", "REQUEUED")
        with mock.patch.object(S, "REQUEUE_CANCEL_WAIT", 0.2):
            st = self.status(rec)
        self.assertEqual(self.calls("scancel"), ["4242"])  # through the owned-job abort path
        self.assertNotEqual(st["state"], "QUEUED")
        pre = self.rec(rec["dir"], "preempted.json")
        self.assertTrue(pre["preempted"] and pre["requeued"])
        self.unfake("squeue.state")  # the cancel took effect
        self.fake("sacct.state", "CANCELLED 0:15")
        self.assertEqual(self.status(rec)["state"], "CANCELLED")
        j = self.judge()
        self.assertEqual((j["status"], j["classification"]), ("FAILED", "PREEMPTED"))
        self.assertEqual(self.classification(1)["class"], "PREEMPTED")
        self.assertEqual(self.calls("scancel"), ["4242"])  # never cancelled twice

    def test_requeued_job_with_foreign_comment_is_not_cancelled(self):
        rec = self.dispatch()
        self.shim("squeue", "echo '4242|someone|other-token|REQUEUED|None'")
        with mock.patch.object(S, "REQUEUE_CANCEL_WAIT", 0.2):
            self.status(rec)
        self.assertEqual(self.calls("scancel"), [])
        self.assertFalse(X.invocation_preempted(rec["dir"]))

    def test_local_backend_is_unchanged(self):
        with mock.patch.dict(os.environ, {"OVERSEER_DISABLE_SLURM": "1"}):
            rec = self.dispatch()
        self.assertEqual(rec["backend"], "local")
        self.wait_for(rec["dir"])
        j = self.judge()  # `true` wrote no r.txt: an ordinary failure
        self.assertEqual(j["status"], "FAILED")
        self.assertNotIn("preempted", j)
        self.assertEqual((X.preempted_count(self.root, "sl", "j1"), self.classification(1)), (0, None))
        self.assertIn("retry j1: attempt a1 FAILED", self.next_lines()[0])
        for n in ("sbatch", "squeue", "scontrol", "sacct", "scancel"):
            self.assertEqual(self.calls(n), [])


class CodeUnitRetry(U5.Case):
    """A preempted code attempt is never reviewed or merged; the retry is a new attempt on a fresh worktree."""
    handshake_record = U4.SlurmCase.handshake_record
    survey = U4.SlurmCase.survey
    fake = U4.SlurmCase.fake
    calls = U4.SlurmCase.calls

    def setUp(self):
        super().setUp()
        self.F = os.path.join(self.tmp, "fake")
        os.makedirs(self.F)
        fakebin = os.path.join(self.tmp, "fakebin")
        os.makedirs(fakebin)
        with open(os.path.join(self.F, "common.sh"), "w") as f:
            f.write("F=%s\n%s" % (self.F, U4.COMMON))
        for name, body in U4.SHIMS.items():
            p = os.path.join(fakebin, name)
            with open(p, "w") as f:
                f.write("#!/bin/sh\nF=%s\n%s\n" % (self.F, body))
            os.chmod(p, 0o755)
        sysbin = os.path.join(self.tmp, "sysbin")
        for t in ("tail", "uname", "hostname", "sed", "date"):
            src = shutil.which(t, path="/usr/bin:/bin:/usr/local/bin")
            if src and not os.path.exists(os.path.join(sysbin, t)):
                os.symlink(src, os.path.join(sysbin, t))
        os.environ.pop("SLURM_JOB_ID", None)
        os.environ["PATH"] = os.pathsep.join([fakebin, self.shims, sysbin])
        for name, val in (("TMP_ROOTS", ()), ("SBATCH_TIMEOUT", 3), ("SACCT_TIMEOUT", 1), ("QUERY_TIMEOUT", 5)):
            p = mock.patch.object(S, name, val)
            p.start()
            self.addCleanup(p.stop)
        p = plan_copy()
        p["scope"] = ["src/**", "tests/**"]
        p["slurm"] = dict(SLURM)
        p["caps"] = {"workers": 2, "attempts": 1}
        p["units"] = [dict(self.UNIT)]
        approval.approve_plan(self.root, p, "me")
        self.survey(True)
        self.handshake_record()

    def test_preempted_author_is_failed_unreviewed_and_the_retry_has_a_fresh_worktree(self):
        rc, out, err = self.cli("dispatch", "--unit", "alpha")
        self.assertEqual(rc, 0, err)
        a = self.calls()[-1].split()
        self.assertIn("--no-requeue", a)
        wt1 = os.path.join(self.attempt_dir("alpha", 1), "worktree")
        # the preempted author had already committed what would pass the unit's test
        self.put("src/alpha.py", "partial\n", base=wt1)
        U5.sh(wt1, "add", "-A")
        U5.sh(wt1, "-c", "user.name=w", "-c", "user.email=w@localhost", "commit", "-q", "-m", "partial")
        self.fake("sacct.state", "PREEMPTED 0:15")
        rc, out, err = self.cli("judge", "alpha")
        j = json.loads(out)
        self.assertEqual((rc, j["status"], j["classification"]), (1, "FAILED", "PREEMPTED"))
        self.assertIsNone(j["candidate"])  # the worktree was never examined as a candidate
        self.assertEqual(X._load(os.path.join(self.attempt_dir("alpha", 1), "classification.json"))["class"], "PREEMPTED")
        unit = X._unit_of(approval.effective_plan(self.root, "demo"), "alpha")
        self.assertFalse(os.path.exists(os.path.join(paths.unit_dir(self.root, "demo", "alpha"), "pr.json")))
        self.assertNotEqual(approval.load_unit_state(self.root, "demo", "alpha")["closure"].get("state"), "merged")
        rc, out, _ = self.cli("next", "--plan", "demo")
        self.assertIn("retry alpha (preempted; does not consume an attempt)", out)  # attempts cap 1 yet a retry is offered
        self.assertNotIn("review", out)
        # the target moves on; the retry starts from it, not from the preempted worktree
        self.put("src/other.py", "later\n")
        U5.sh(self.root, "add", "-A")
        U5.sh(self.root, "-c", "user.name=t", "-c", "user.email=t@localhost", "commit", "-q", "-m", "later")
        U5.sh(self.root, "push", "-q", "origin", "main")
        rc, out, err = self.cli("dispatch", "--unit", "alpha")
        self.assertEqual(rc, 0, err)
        wt2 = os.path.join(self.attempt_dir("alpha", 2), "worktree")
        self.assertNotEqual(wt1, wt2)
        self.assertEqual(U5.sh(wt2, "rev-parse", "HEAD"), U5.sh(self.origin, "rev-parse", "refs/heads/main"))
        self.assertEqual(U5.sh(wt2, "symbolic-ref", "HEAD"), "refs/heads/overseer/demo/alpha/a2")
        self.assertFalse(os.path.exists(os.path.join(wt2, "src", "alpha.py")))
        self.assertTrue(os.path.exists(os.path.join(wt2, "src", "other.py")))
        self.assertEqual(U5.sh(wt1, "log", "-1", "--format=%s"), "partial")  # the preempted worktree is untouched
        self.assertIsNone(J.valid_judgment(self.root, "demo", unit))  # and attempt 2 has no judgment yet


class LiveCheckParts(unittest.TestCase):
    def test_max_concurrent_from_start_end_overlap(self):
        t = "2026-01-01T00:00:%02d"
        self.assertEqual(L.max_concurrent([(t % 0, t % 10), (t % 5, t % 15), (t % 8, t % 9)]), 3)
        self.assertEqual(L.max_concurrent([(t % 0, t % 5), (t % 5, t % 10)]), 1)  # back to back is not overlap
        self.assertEqual(L.max_concurrent([(t % 0, t % 10), ("Unknown", "Unknown"), (t % 2, None)]), 1)
        self.assertEqual(L.max_concurrent([]), 0)

    def test_sacct_rows_parse_and_skip_steps(self):
        text = "77|cpu_batch|COMPLETED|00:00:31|2026-01-01T00:00:01|2026-01-01T00:00:32\n77.batch|x|y|z|a|b\n"
        self.assertEqual(L.parse_sacct(text), {"77": {"partition": "cpu_batch", "state": "COMPLETED", "elapsed": "00:00:31",
                                                      "start": "2026-01-01T00:00:01", "end": "2026-01-01T00:00:32"}})

    def rows(self, n, partition="p", state="COMPLETED"):
        return [{"unit": "job%d" % i, "job_id": str(i), "partition": partition, "state": state, "elapsed": "00:00:30",
                 "start": "2026-01-01T00:00:%02d" % i, "end": "2026-01-01T00:01:00"} for i in range(1, n + 1)]

    def test_summary_and_verdict(self):
        done = dict((r["unit"], "DONE") for r in self.rows(5))
        s = L.build_summary("p", self.rows(5), done)
        self.assertEqual((s["max_concurrent"], s["all_done"], s["partition"]), (5, True, "p"))
        self.assertEqual(set(s["units"][0]), {"unit", "job_id", "partition", "state", "elapsed", "start", "end", "judgment"})
        self.assertEqual(L.verdict(s, 5), (True, []))
        s2 = L.build_summary("p", self.rows(2), dict(done, job2="FAILED"))
        self.assertFalse(L.verdict(s2, 2)[0])
        s3 = L.build_summary("p", self.rows(3, partition="other"), done)
        self.assertIn("not on partition p", " ".join(L.verdict(s3, 3)[1]))
        serial = [dict(r, start="2026-01-01T00:0%d:00" % i, end="2026-01-01T00:0%d:30" % i) for i, r in enumerate(self.rows(4))]
        s4 = L.build_summary("p", serial, done)
        self.assertIn("max_concurrent 1 is below 4", " ".join(L.verdict(s4, 4)[1]))
        one = L.build_summary("p", self.rows(1), {"job1": "DONE"})
        self.assertTrue(L.verdict(one, 1)[0])  # min(N, 4) with a single unit

    def test_installed_copies_are_refused(self):
        home = "/fake-home"
        for bad in (home + "/.claude/skills/x/overseer.py", home + "/.gemini/a/overseer.py", "/opt/glab-overseer-install/overseer.py"):
            self.assertIsNotNone(L.overseer_problem(bad, home), bad)
        self.assertIsNone(L.overseer_problem(home + "/code/glab-overseer/skills/overseer.py", home))
        self.assertIsNone(L.overseer_problem(L.OVERSEER, "/nonexistent-home"))

    def test_child_env_drops_secrets_and_the_slurm_disable_flag(self):
        env = L.child_env({"PATH": "/bin", "HOME": "/h", "SLURM_CONF": "/c", "OVERSEER_DISABLE_SLURM": "1",
                           "ANTHROPIC_API_KEY": "k", "GEMINI_API_KEY": "k", "GH_TOKEN": "t", "EDITOR": "vi"})
        self.assertEqual(sorted(env), ["HOME", "PATH", "SLURM_CONF"])

    def test_generated_plan_is_valid_and_shaped_as_specified(self):
        p = L.make_plan(3, 7, "cpu_batch", 3)
        self.assertEqual(P.validate_plan(p)[0], [])
        self.assertEqual(p["slurm"], {"partition": "cpu_batch", "time": "00:20:00", "cpus": 1, "mem": "1G"})
        self.assertEqual(len(p["units"]), 3)
        self.assertEqual(p["units"][0]["command"], 'sleep 7; echo ok > "$OVERSEER_OUT/ok.txt"')
        self.assertEqual(p["units"][0]["outputs"], [{"path": "ok.txt", "min_bytes": 2}])

    def test_script_is_not_collected_by_pytest(self):
        self.assertFalse(os.path.basename(L.__file__).startswith("test_"))


if __name__ == "__main__":
    unittest.main()
