#!/usr/bin/env python3
"""Live check of the Slurm executors: N sleeping job units through this checkout's overseer.py.

    python3 tests/live_slurm_executor_check.py --out DIR --partition P --units N --sleep S \\
        --approver NAME [--workers W]

Run it on a Slurm host. It creates DIR/scratch as a git repository, approves a plan of N job units
(each `sleep S; echo ok > "$OVERSEER_OUT/ok.txt"`), submits them through the Slurm backend and
judges them. It writes DIR/transcript.txt (every overseer command and its output) and
DIR/summary.json. Exit status 0 means every unit is DONE, every job ran on the requested
partition and at least min(N, 4) jobs overlapped in time.

Not collected by pytest (the name has no test_ prefix). The overseer.py used is the one next to
this file's checkout, never an installed copy. No GitHub call is made (no issues are filed) and no
LLM API key is read or set: the child environment is an allowlist that excludes secrets.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
OVERSEER = os.path.join(os.path.dirname(HERE), "skills", "glab-overseer", "scripts", "overseer.py")
DEADLINE_SECONDS = 30 * 60
PLAN_ID = "slurm-executor-check"
ENV_KEEP = ("PATH", "HOME", "LANG", "LANGUAGE", "TERM", "TMPDIR", "USER", "LOGNAME", "SHELL")
ENV_PREFIXES = ("LC_", "SLURM_")
SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
FORBIDDEN_DIRS = (".claude", ".gemini")
FORBIDDEN_NAME = "glab-overseer-install"


# ---- pure parts ---------------------------------------------------------------

def overseer_problem(path, home=None):
    """Why `path` may not be used as the overseer under test, else None."""
    real = os.path.realpath(path)
    home = os.path.realpath(home if home is not None else os.path.expanduser("~"))
    for d in FORBIDDEN_DIRS:
        root = os.path.join(home, d)
        if real == root or real.startswith(root + os.sep):
            return "%s is inside ~/%s: run the overseer.py of a checkout, not an installed copy" % (real, d)
    if FORBIDDEN_NAME in real.split(os.sep):
        return "%s is inside a directory named %s: run the overseer.py of a checkout" % (real, FORBIDDEN_NAME)
    return None


def child_env(base):
    """Environment for the overseer commands: an allowlist, Slurm left enabled, no secrets."""
    out = {}
    for k, v in base.items():
        up = k.upper()
        if any(m in up for m in SECRET_MARKERS):
            continue
        if k in ENV_KEEP or k.startswith(ENV_PREFIXES):
            out[k] = v
    out.pop("OVERSEER_DISABLE_SLURM", None)
    return out


def parse_time(text):
    """Epoch seconds of a sacct timestamp (`2026-01-02T03:04:05`), or None when unknown."""
    if not isinstance(text, str) or text in ("", "Unknown", "None", "N/A"):
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S").timestamp()
    except ValueError:
        return None


def max_concurrent(intervals):
    """Largest number of jobs running at once from (start, end) pairs; entries lacking either are skipped."""
    events = []
    for s, e in intervals:
        s, e = parse_time(s) if isinstance(s, str) else s, parse_time(e) if isinstance(e, str) else e
        if s is None or e is None or e < s:
            continue
        events.append((s, 1))
        events.append((e, -1))
    events.sort(key=lambda x: (x[0], x[1]))  # an end at the same instant as a start frees the slot first
    cur = best = 0
    for _, d in events:
        cur += d
        best = max(best, cur)
    return best


def parse_sacct(text):
    """{job_id: {partition, state, elapsed, start, end}} from `sacct -n -P -X -o JobID,Partition,State,Elapsed,Start,End`."""
    out = {}
    for line in text.splitlines():
        p = line.split("|")
        if len(p) != 6 or not p[0].strip().isdigit():
            continue
        out[p[0].strip()] = {"partition": p[1], "state": p[2].split()[0] if p[2].split() else p[2],
                             "elapsed": p[3], "start": p[4], "end": p[5]}
    return out


def build_summary(partition, rows, judgments):
    """The summary.json document from per-unit rows ({unit, job_id, sacct fields}) and judgment statuses."""
    units = []
    for r in rows:
        units.append({"unit": r["unit"], "job_id": r.get("job_id"), "partition": r.get("partition"),
                      "state": r.get("state"), "elapsed": r.get("elapsed"), "start": r.get("start"),
                      "end": r.get("end"), "judgment": judgments.get(r["unit"])})
    return {"partition": partition, "units": units,
            "max_concurrent": max_concurrent([(u["start"], u["end"]) for u in units]),
            "all_done": bool(units) and all(u["judgment"] == "DONE" for u in units)}


def verdict(summary, n_units):
    """(ok, reasons): all units DONE, every job on the partition, and at least min(N, 4) overlapping."""
    why = []
    if len(summary["units"]) != n_units or not summary["all_done"]:
        why.append("not every unit is DONE")
    off = [u["unit"] for u in summary["units"] if u["partition"] != summary["partition"]]
    if off:
        why.append("jobs not on partition %s: %s" % (summary["partition"], ", ".join(off)))
    need = min(n_units, 4)
    if summary["max_concurrent"] < need:
        why.append("max_concurrent %d is below %d" % (summary["max_concurrent"], need))
    return not why, why


def make_plan(n_units, sleep_s, partition, workers):
    return {
        "plan_id": PLAN_ID,
        "repo": "example-owner/example-repo",  # a placeholder: no issues are filed, GitHub is never contacted
        "target_branch": "main",
        "scope": ["docs/**"],
        "caps": {"workers": workers, "attempts": 1},
        "slurm": {"partition": partition, "time": "00:20:00", "cpus": 1, "mem": "1G"},
        "units": [{"id": "job%d" % i, "kind": "job", "title": "sleep job %d" % i,
                   "command": 'sleep %d; echo ok > "$OVERSEER_OUT/ok.txt"' % sleep_s,
                   "outputs": [{"path": "ok.txt", "min_bytes": 2}], "needs": []}
                  for i in range(1, n_units + 1)],
    }


# ---- driver ------------------------------------------------------------------

class Runner:
    def __init__(self, scratch, transcript, env):
        self.scratch, self.transcript, self.env = scratch, transcript, env

    def run(self, argv, cwd=None, timeout=900):
        shown = " ".join(argv)
        self.transcript.write("$ %s\n" % shown)
        try:
            r = subprocess.run(argv, cwd=cwd or self.scratch, env=self.env, capture_output=True, text=True,
                               timeout=timeout)
            rc, out, err = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired:
            rc, out, err = 124, "", "timed out after %ss" % timeout
        self.transcript.write(out + (("--- stderr ---\n" + err) if err else "") + "[rc=%d]\n\n" % rc)
        self.transcript.flush()
        return rc, out, err

    def overseer(self, *args, **kw):
        return self.run([sys.executable, OVERSEER, "--root", self.scratch] + list(args), **kw)


def launched_jobs(scratch):
    """{unit: job_id} of the newest job invocation of each unit, read from launch.json records."""
    base = os.path.join(scratch, ".overseer", "plans", PLAN_ID, "units")
    out = {}
    for uid in sorted(os.listdir(base)) if os.path.isdir(base) else []:
        adir = os.path.join(base, uid, "attempts")
        for a in sorted(os.listdir(adir)) if os.path.isdir(adir) else []:
            invroot = os.path.join(adir, a, "inv")
            for inv in sorted(os.listdir(invroot)) if os.path.isdir(invroot) else []:
                try:
                    with open(os.path.join(invroot, inv, "launch.json")) as f:
                        jid = json.load(f).get("job_id")
                except (OSError, ValueError):
                    continue
                if isinstance(jid, str) and jid.isdigit():
                    out[uid] = jid
    return out


def collect_rows(runner, scratch):
    rows = []
    for uid, jid in sorted(launched_jobs(scratch).items()):
        rc, out, _ = runner.run(["sacct", "-j", jid, "-n", "-P", "-X", "-o", "JobID,Partition,State,Elapsed,Start,End"])
        rows.append(dict({"unit": uid, "job_id": jid}, **parse_sacct(out).get(jid, {})))
    return rows


def judgment_status(out):
    try:
        v = json.loads(out)
    except ValueError:
        return None
    return v.get("status") if isinstance(v, dict) else None


def drive(out_dir, partition, n_units, sleep_s, approver, workers, now=time.time, sleep=time.sleep):
    scratch = os.path.join(out_dir, "scratch")
    os.makedirs(scratch, exist_ok=True)
    env = child_env(os.environ)
    with open(os.path.join(out_dir, "transcript.txt"), "w") as tr:
        runner = Runner(scratch, tr, env)
        git = ["git", "-c", "user.name=overseer-check", "-c", "user.email=check@localhost"]
        runner.run(["git", "init", "-q", "-b", "main"])
        with open(os.path.join(scratch, "README.md"), "w") as f:
            f.write("scratch project for the Slurm executor live check\n")
        runner.run(git + ["add", "-A"])
        runner.run(git + ["commit", "-q", "-m", "init"])
        plan_path = os.path.join(out_dir, "plan.json")
        with open(plan_path, "w") as f:
            json.dump(make_plan(n_units, sleep_s, partition, workers), f, indent=2)
        steps = (("survey",), ("plan", "validate", plan_path), ("plan", "approve", "--approver", approver, plan_path),
                 ("slurm-handshake", "--plan", PLAN_ID))
        for step in steps:
            rc, _, _ = runner.overseer(*step)
            if rc != 0:
                return finish(out_dir, partition, n_units, runner, {}, "step failed: " + " ".join(step[:2]))
        judgments = {}
        deadline = now() + DEADLINE_SECONDS
        note = None
        while True:
            runner.overseer("dispatch", "--plan", PLAN_ID)
            runner.overseer("wait", "--timeout", "120", "--poll", "10", timeout=300)
            for uid in sorted(launched_jobs(scratch)):
                if judgments.get(uid) == "DONE":
                    continue
                rc, out, _ = runner.overseer("judge", "--plan", PLAN_ID, uid)
                status = judgment_status(out)
                if status:
                    judgments[uid] = status
            if len(judgments) == n_units and all(v == "DONE" for v in judgments.values()):
                break
            if any(v in ("FAILED", "UNCERTAIN") for v in judgments.values()):
                note = "a unit was judged %s" % ", ".join(sorted(set(judgments.values()) - {"DONE"}))
                break
            if now() >= deadline:
                note = "deadline of %d minutes passed" % (DEADLINE_SECONDS // 60)
                break
            sleep(5)
        return finish(out_dir, partition, n_units, runner, judgments, note)


def finish(out_dir, partition, n_units, runner, judgments, note):
    summary = build_summary(partition, collect_rows(runner, runner.scratch), judgments)
    if note:
        summary["note"] = note
    with open(os.path.join(out_dir, "summary.json"), "w") as f:
        json.dump(summary, f, indent=2, sort_keys=True)
    ok, why = verdict(summary, n_units)
    print("summary: %s" % os.path.join(out_dir, "summary.json"))
    print("max_concurrent=%d all_done=%s" % (summary["max_concurrent"], summary["all_done"]))
    for w in why + ([note] if note else []):
        print("FAIL: " + w)
    return 0 if ok else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True, metavar="DIR")
    ap.add_argument("--partition", required=True, metavar="P")
    ap.add_argument("--units", required=True, type=int, metavar="N")
    ap.add_argument("--sleep", required=True, type=int, metavar="S")
    ap.add_argument("--approver", required=True, metavar="NAME")
    ap.add_argument("--workers", type=int, default=None, metavar="W")
    a = ap.parse_args(argv)
    if a.units < 1 or a.sleep < 0 or (a.workers is not None and not 1 <= a.workers <= 12):
        ap.error("--units must be >= 1, --sleep >= 0 and --workers between 1 and 12")
    problem = overseer_problem(OVERSEER)
    if problem:
        sys.stderr.write("refusing to run: %s\n" % problem)
        return 2
    os.makedirs(a.out, exist_ok=True)
    return drive(os.path.abspath(a.out), a.partition, a.units, a.sleep, a.approver, a.workers or a.units)


if __name__ == "__main__":
    sys.exit(main())
