#!/usr/bin/env python3
"""Live check of the astra-sol-neon routing profile through this checkout's overseer.py.

    python3 tests/live_named_profile_check.py --out DIR --approver TEXT [--orchestrator-check] \\
        [--deadline-seconds N]

Run it where `codex`, `agy` and `claude` are installed and logged in with their subscriptions. It creates
DIR/origin.git (bare) and DIR/scratch (a git repository with one Python file that has no docstring and a
test), pushes main to the local origin, then runs overseer.py with OVERSEER_DISABLE_SLURM=1: survey,
`models --profile astra-sol-neon`, `survey --probe-auth` (stdout in DIR/probe_auth.txt), approval of a
one-unit code plan (add a docstring), dispatch, wait, judge and review. When the reviewer returns findings it
records dispositions that accept none. It writes DIR/summary.json, DIR/orchestrator_summary.json and
DIR/transcript.txt.

Exit status: 0 everything passed (judgment DONE, the author ran codex gpt-6.2-sol at high, the review round ran
agy gemini-4-neon-high, every auth probe line ends `: ok`); 1 a finished step failed its check; 3 the
orchestrator check was blocked after every allowed sandbox setting; 4 the deadline was reached (the output files
are still written, listing the finished and incomplete steps).

With --orchestrator-check a second scratch project is driven by a `codex exec` session (gpt-6.2-astra, effort
high, workspace-write sandbox, never danger-full-access or the bypass flag) that is told to run the same
one-unit plan with overseer.py commands only. If the sandbox stops its codex and agy children, the check retries
with one more allowed setting at a time and records every attempt.

Not collected by pytest (the name has no test_ prefix). The overseer.py used is the one next to this file's
checkout, never an installed copy. No GitHub call is made and no LLM API key is read or set: the child
environment is an allowlist that excludes secrets. The subscriptions' own logins are found through HOME and
CODEX_HOME.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "skills", "glab-overseer", "scripts")
OVERSEER = os.path.join(SCRIPTS, "overseer.py")
PROFILE = "astra-sol-neon"
PLAN_ID = "named-profile-check"
UNIT = "alpha"
ENV_KEEP = ("PATH", "HOME", "CODEX_HOME", "LANG", "LANGUAGE", "TERM", "TMPDIR", "USER", "LOGNAME", "SHELL")
ENV_PREFIXES = ("LC_", "SLURM_")
SECRET_MARKERS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
DENY_PREFIXES = ("OPENAI_", "ANTHROPIC_", "GEMINI_", "GOOGLE_", "CLAUDE_")
FORBIDDEN_DIRS = (".claude", ".gemini", ".codex")
FORBIDDEN_NAME = "glab-overseer-install"
FORBIDDEN_CODEX = ("--dangerously-bypass-approvals-and-sandbox", "danger-full-access")
EXPECTED_AUTHOR = {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high"}
EXPECTED_REVIEW = {"harness": "agy", "model": "gemini-4-neon-high"}
ORCH = {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"}
DEFAULT_DEADLINE = 3300
# step name -> (seconds the step needs at least to be started, seconds it may take at most)
STEPS = {"survey": (30, 120), "select": (60, 180), "probe-auth": (240, 900), "approve": (60, 180),
         "dispatch": (60, 300), "wait": (120, 1500), "judge": (60, 300), "review": (240, 1200),
         "dispositions": (30, 120), "orchestrator-check": (600, 1500)}
ORCH_ERROR = re.compile(r"operation not permitted|permission denied|read-only file system|sandbox|"
                        r"network|could not resolve|connection (refused|reset)|landlock", re.I)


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
    """Environment for every command: an allowlist with no secrets and Slurm disabled for the supervisor."""
    out = {}
    for k, v in base.items():
        up = k.upper()
        if any(m in up for m in SECRET_MARKERS) or up.startswith(DENY_PREFIXES):
            continue
        if k in ENV_KEEP or k.startswith(ENV_PREFIXES):
            out[k] = v
    out["OVERSEER_DISABLE_SLURM"] = "1"
    return out


def probe_lines(text):
    """The `auth ...` lines of `survey --probe-auth` output (the orchestrate line is not a probe)."""
    return [l for l in (text or "").splitlines() if l.startswith("auth ")]


def summary_check(summary):
    """(ok, reasons) for a summary.json document."""
    why = []
    if summary.get("judgment") != "DONE":
        why.append("judgment is %r, not DONE" % (summary.get("judgment"),))
    a = summary.get("author") or {}
    if {k: a.get(k) for k in EXPECTED_AUTHOR} != EXPECTED_AUTHOR:
        why.append("author is %r, not codex/gpt-6.2-sol/high" % (a,))
    r = summary.get("review") or {}
    if {k: r.get(k) for k in EXPECTED_REVIEW} != EXPECTED_REVIEW or not r.get("rounds"):
        why.append("no review round ran agy/gemini-4-neon-high (%r)" % (r,))
    lines = (summary.get("probe_auth") or {}).get("lines") or []
    bad = [l for l in lines if not l.endswith(": ok")]
    if not lines or bad:
        why.append("auth probes: %s" % ("none ran" if not lines else "; ".join(bad)))
    return not why, why


class Deadline:
    """Seconds left against a monotonic clock; `budget` is how long a step may run, never beyond the deadline."""

    def __init__(self, seconds, clock=time.monotonic):
        self.clock, self.end = clock, clock() + seconds

    def left(self):
        return self.end - self.clock()

    def budget(self, step):
        """Seconds the step may use, or None when it cannot be started and finished before the deadline."""
        need, cap = STEPS[step.split(":")[0]]
        left = self.left()
        return None if left < need else min(cap, left)


def orchestrator_argv(scratch, git_dir, settings):
    """`codex exec` for the orchestrator session; refuses any bypass or full-access setting."""
    argv = ["codex", "-a", "never", "exec", "--json", "--skip-git-repo-check", "--model", ORCH["model"],
            "-c", 'model_reasoning_effort="%s"' % ORCH["effort"], "--sandbox", "workspace-write",
            "--add-dir", git_dir] + list(settings) + ["-C", scratch, "-"]
    bad = [a for a in argv if any(f in a for f in FORBIDDEN_CODEX)]
    if bad:
        raise ValueError("forbidden codex setting: %s" % bad[0])
    return argv


def sandbox_attempts(codex_home, gemini_dir, tmp_dir):
    """[(name, cumulative extra args)] escalating one allowed setting at a time."""
    steps = [("base", []),
             ("network_access", ["-c", "sandbox_workspace_write.network_access=true"]),
             ("codex_home", ["--add-dir", codex_home]),
             ("gemini_home", ["--add-dir", gemini_dir]),
             ("tmp", ["--add-dir", tmp_dir])]
    out, acc = [], []
    for name, args in steps:
        acc = acc + args
        out.append((name, list(acc)))
    return out


def orchestrator_prompt(overseer, scratch):
    cmd = "python3 %s --root %s" % (overseer, scratch)
    return "\n".join([
        "You are the orchestrator of a tiny glab-overseer project. The plan %s (one code unit, `%s`) is already "
        "approved and the routing profile %s is selected." % (PLAN_ID, UNIT, PROFILE),
        "Drive it to the end using ONLY these commands, run from the shell (nothing else may touch the project):",
        "  %s next" % cmd,
        "  %s dispatch --unit %s" % (cmd, UNIT),
        "  %s wait --timeout 120 --poll 10   (repeat until nothing is running)" % cmd,
        "  %s judge %s" % (cmd, UNIT),
        "  %s review %s" % (cmd, UNIT),
        "Follow what `next` says. Stop once the unit is judged DONE and one review round has completed. Never edit "
        "files, never use git directly, never set or print any credential. If a command fails, copy its error text "
        "into your final message and stop. End with one line: RESULT: done or RESULT: blocked."])


# ---- driver ------------------------------------------------------------------

class Runner:
    def __init__(self, transcript, env):
        self.transcript, self.env = transcript, env

    def run(self, argv, cwd, timeout, stdin=None):
        self.transcript.write("$ %s\n" % " ".join(argv))
        try:
            r = subprocess.run(argv, cwd=cwd, env=self.env, capture_output=True, text=True, timeout=max(1.0, timeout),
                               input=stdin)
            rc, out, err = r.returncode, r.stdout, r.stderr
        except subprocess.TimeoutExpired as e:
            rc, out, err = 124, (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or ""), \
                "timed out after %ss" % int(timeout)
        shown = out if len(out) < 20000 else out[:20000] + "\n[output truncated in the transcript]\n"
        self.transcript.write(shown + (("--- stderr ---\n" + err) if err else "") + "[rc=%d]\n\n" % rc)
        self.transcript.flush()
        return rc, out, err


def git_project(runner, base):
    """DIR/origin.git (bare) and DIR/scratch (one undocumented Python file and a test), main pushed."""
    origin, scratch = os.path.join(base, "origin.git"), os.path.join(base, "scratch")
    os.makedirs(scratch, exist_ok=True)
    git = ["git", "-c", "user.name=overseer-check", "-c", "user.email=check@localhost"]
    runner.run(["git", "init", "-q", "--bare", "-b", "main", origin], base, 60)
    runner.run(["git", "init", "-q", "-b", "main"], scratch, 60)
    os.makedirs(os.path.join(scratch, "tests"), exist_ok=True)
    with open(os.path.join(scratch, "hello.py"), "w") as f:
        f.write("def greet(name):\n    return 'hello ' + name\n")
    with open(os.path.join(scratch, "tests", "test_ok.py"), "w") as f:
        f.write("import sys\nimport os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))\n"
                "import hello\n\n\ndef test_greet():\n    assert hello.greet('x') == 'hello x'\n")
    runner.run(git + ["add", "-A"], scratch, 60)
    runner.run(git + ["commit", "-q", "-m", "init"], scratch, 60)
    runner.run(["git", "remote", "add", "origin", origin], scratch, 60)
    runner.run(["git", "push", "-q", "origin", "main"], scratch, 120)
    return scratch


def make_plan():
    return {
        "plan_id": PLAN_ID, "repo": "example-owner/example-repo",  # a placeholder: GitHub is never contacted
        "target_branch": "main", "scope": ["hello.py", "tests/**"], "caps": {"workers": 1, "attempts": 1},
        "units": [{"id": UNIT, "kind": "code", "title": "Add a docstring to hello.py",
                   "prompt": "Add a one-line module docstring at the top of hello.py. Change nothing else.",
                   "claims": ["hello.py starts with a module docstring", "greet still returns 'hello ' + name"],
                   "test_command": "python3 -m pytest -q", "outputs": ["hello.py"], "scope": ["hello.py"],
                   "needs": []}]}


def _json(path):
    try:
        with open(path) as f:
            v = json.load(f)
        return v if isinstance(v, dict) else None
    except (OSError, ValueError):
        return None


def unit_records(scratch):
    """{author, review} read from the unit's records: the newest author intent and the newest review round."""
    adir = os.path.join(scratch, ".overseer", "plans", PLAN_ID, "units", UNIT, "attempts")
    author, review = None, None
    for a in sorted(os.listdir(adir)) if os.path.isdir(adir) else []:
        inv = os.path.join(adir, a, "inv")
        for name in sorted(os.listdir(inv)) if os.path.isdir(inv) else []:
            if name.endswith(("-author", "-fixer")):
                route = (_json(os.path.join(inv, name, "intent.json")) or {}).get("route")
                if isinstance(route, dict):
                    author = {k: route.get(k) for k in ("harness", "model", "effort")}
        rdir = os.path.join(adir, a, "reviews")
        rounds = sorted((n for n in os.listdir(rdir) if re.fullmatch(r"r[0-9]+", n)), key=lambda s: int(s[1:])) \
            if os.path.isdir(rdir) else []
        for n in rounds:
            rd = _json(os.path.join(rdir, n, "round.json")) or {}
            rv = _json(os.path.join(rdir, n, "review.json")) or {}
            review = {"harness": rd.get("harness"), "model": rd.get("model"), "rounds": len(rounds),
                      "state": rd.get("state"), "verdict": rd.get("verdict"), "label": rd.get("profile_label"),
                      "findings": len(rv["findings"]) if isinstance(rv.get("findings"), list) else None}
    return author, review


def judge_outcome(rc, out):
    """(judgment, detail): DONE only when `judge` exited 0 and printed JSON whose status is DONE."""
    status = judgment_status(out)
    if rc == 0 and status:
        return status, None
    return "FAILED", "judge rc=%s, parsed status %r, output: %s" % (rc, status, (out or "").strip()[-300:])


def judgment_status(out):
    v = None
    try:
        v = json.loads(out)
    except ValueError:
        pass
    return v.get("status") if isinstance(v, dict) else None


def dispositions_for(review_json):
    """Rulings that accept none of the findings: dismissed (nonblocking) or inconclusive (blocking)."""
    out = {}
    for f in review_json.get("findings") or []:
        if f.get("severity") == "blocking":
            out[f["id"]] = {"ruling": "inconclusive", "note": "live check: recorded, not acted on"}
        else:
            out[f["id"]] = {"ruling": "dismissed", "note": "live check: not acted on"}
    return out


class Check:
    """One run of the profile: state shared by the steps, so a deadline can stop it anywhere."""

    def __init__(self, out, approver, deadline, runner, scratch=None, tag=""):
        self.out, self.approver, self.deadline, self.runner = out, approver, deadline, runner
        self.scratch, self.tag = scratch, tag
        self.finished, self.incomplete, self.failed = [], [], None
        self.summary = {"judgment": None, "author": None, "review": None, "probe_auth": None,
                        "models_table": None, "zf1_annot_digest": None}

    def step(self, name):
        """Budget in seconds for step `name`, or None (recorded incomplete) when the deadline forbids it."""
        b = self.deadline.budget(name)
        if b is None:
            self.incomplete.append(name)
        return b

    def overseer(self, budget, *args):
        return self.runner.run([sys.executable, OVERSEER, "--root", self.scratch] + list(args), self.scratch,
                               min(budget, self.deadline.left()))

    def done(self, name, ok=True, why=None):
        self.finished.append(name)
        if not ok and self.failed is None:
            self.failed = "%s: %s" % (name, why)
        return ok


def run_flow(c, probe_path, with_probe=True):
    """survey, select, probe-auth, approve, dispatch, wait, judge, review (+ dispositions). Stops at a failure."""
    plan_path = os.path.join(os.path.dirname(c.scratch), "plan.json")
    with open(plan_path, "w") as f:
        json.dump(make_plan(), f, indent=2)
    seq = [("survey", ("survey",))]
    b = c.step("survey")
    if b is None:
        return
    rc, out, err = c.overseer(b, "survey")
    if not c.done("survey", rc == 0, "survey exited %d" % rc):
        return
    b = c.step("select")
    if b is None:
        return
    rc, out, err = c.overseer(b, "models", "--profile", PROFILE)
    c.summary["models_table"] = [l for l in out.splitlines()]
    if not c.done("select", rc == 0, "models --profile exited %d: %s" % (rc, err.strip()[:300])):
        return
    if with_probe:
        b = c.step("probe-auth")
        if b is None:
            return
        rc, out, err = c.overseer(b, "survey", "--probe-auth")
        with open(probe_path, "w") as f:
            f.write(out)
        c.summary["probe_auth"] = {"lines": probe_lines(out)}
        if not c.done("probe-auth", rc == 0, "survey --probe-auth exited %d" % rc):
            return
    b = c.step("approve")
    if b is None:
        return
    rc, out, err = c.overseer(b, "plan", "approve", "--approver", c.approver, plan_path)
    if not c.done("approve", rc == 0, "plan approve exited %d: %s" % (rc, err.strip()[:300])):
        return
    if c.tag == "orchestrator":
        return  # the orchestrator session drives the rest
    drive_unit(c)


def drive_unit(c):
    b = c.step("dispatch")
    if b is None:
        return
    rc, out, err = c.overseer(b, "dispatch", "--unit", UNIT)
    if not c.done("dispatch", rc == 0, "dispatch exited %d: %s" % (rc, err.strip()[:300])):
        return
    b = c.step("wait")
    if b is None:
        return
    end = time.monotonic() + b
    while True:
        left = end - time.monotonic()
        rc, out, err = c.overseer(max(10.0, min(150.0, left)), "wait", "--timeout", str(int(max(5, min(120, left - 10)))),
                                  "--poll", "10")
        if rc != 3 or end - time.monotonic() < 15:
            break
    if not c.done("wait", rc == 0, "the author did not finish (wait exited %d)" % rc):
        return
    b = c.step("judge")
    if b is None:
        return
    rc, out, err = c.overseer(b, "judge", UNIT)
    c.summary["judgment"], _detail = judge_outcome(rc, out)
    if not c.done("judge", c.summary["judgment"] == "DONE", "judgment is %s" % c.summary["judgment"]):
        return
    b = c.step("review")
    if b is None:
        return
    rc, out, err = c.overseer(b, "review", UNIT)
    c.summary["author"], c.summary["review"] = unit_records(c.scratch)
    if not c.done("review", rc == 0, "review exited %d: %s" % (rc, err.strip()[:300])):
        return
    try:
        res = json.loads(out)
    except ValueError:
        res = {}
    if res.get("findings"):
        b = c.step("dispositions")
        if b is None:
            return
        rdir = os.path.join(c.scratch, ".overseer", "plans", PLAN_ID, "units", UNIT)
        rv = None
        for a in sorted(os.listdir(os.path.join(rdir, "attempts"))):
            rv = _json(os.path.join(rdir, "attempts", a, "reviews", "r%s" % res.get("round"), "review.json")) or rv
        path = os.path.join(os.path.dirname(c.scratch), "dispositions.json")
        with open(path, "w") as f:
            json.dump(dispositions_for(rv or {}), f, indent=2)
        rc, out, err = c.overseer(b, "dispositions", UNIT, path)
        c.done("dispositions", rc == 0, "dispositions exited %d: %s" % (rc, err.strip()[:300]))
    c.summary["author"], c.summary["review"] = unit_records(c.scratch)


def zf1_digest():
    sys.path.insert(0, SCRIPTS)
    from overseer import profile
    return profile.profile_digest("zf1-annot")


def write_json(path, obj):
    with open(path, "w") as f:
        json.dump(obj, f, indent=2, sort_keys=True)


def orchestrator_check(c, out):
    """The second project, driven by a codex session; returns the orchestrator_summary document and its exit hint."""
    codex_home = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    attempts = sandbox_attempts(codex_home, os.path.join(os.path.expanduser("~"), ".gemini"),
                                os.environ.get("TMPDIR") or "/tmp")
    doc = {"judgment": None, "author": None, "review": None, "orchestrator": dict(ORCH), "attempts": [],
           "sandbox_settings": None, "finished": [], "incomplete": []}
    for n, (name, args) in enumerate(attempts, 1):
        step = "orchestrator-check:%s" % name
        b = c.deadline.budget("orchestrator-check")
        if b is None:
            doc["incomplete"] += [s for s, _ in attempts[n - 1:]]
            return doc, "deadline"
        base = os.path.join(out, "orchestrator", "attempt-%d" % n)
        os.makedirs(base, exist_ok=True)
        with open(os.path.join(base, "transcript.txt"), "w") as tr:
            runner = Runner(tr, c.runner.env)
            scratch = git_project(runner, base)
            sub = Check(out, c.approver, c.deadline, runner, scratch, tag="orchestrator")
            run_flow(sub, os.path.join(base, "probe_auth.txt"), with_probe=False)
            if sub.failed or sub.incomplete:
                doc["attempts"].append({"settings": [name], "args": args, "outcome": "setup failed",
                                        "error": sub.failed or "deadline"})
                if sub.incomplete:
                    doc["incomplete"] += [s for s, _ in attempts[n - 1:]]
                    return doc, "deadline"
                continue
            git_dir = os.path.join(scratch, ".git")
            b = c.deadline.budget("orchestrator-check")
            if b is None:
                doc["incomplete"] += [s for s, _ in attempts[n - 1:]]
                return doc, "deadline"
            argv = orchestrator_argv(scratch, git_dir, args)
            rc, o, e = runner.run(argv, scratch, b, stdin=orchestrator_prompt(OVERSEER, scratch))
            with open(os.path.join(base, "orchestrator.jsonl"), "w") as f:
                f.write(o)
            rc2, jo, _ = runner.run([sys.executable, OVERSEER, "--root", scratch, "status", "--json"], scratch, 60)
            author, review = unit_records(scratch)
            rj = runner.run([sys.executable, OVERSEER, "--root", scratch, "judge", UNIT], scratch, 120)
            judgment, judge_detail = judge_outcome(rj[0], rj[1])
            ok = (judgment == "DONE" and author == EXPECTED_AUTHOR | {} and review and review.get("rounds")
                  and review.get("harness") == "agy" and review.get("model") == "gemini-4-neon-high"
                  and review.get("state") == "complete") if author else False
            err = " ".join(x for x in (e.strip()[-300:], _jsonl_errors(o)) if x)
            doc["attempts"].append({"settings": [s for s, _ in attempts[:n]], "args": args,
                                    "outcome": "worked" if ok else "blocked", "rc": rc, "judgment": judgment,
                                    "error": None if ok else (err or judge_detail or "no completed review"),
                                    "sandbox_error_seen": bool(ORCH_ERROR.search(err + o))})
            if ok:
                doc.update(judgment=judgment, author=author, review=review, sandbox_settings=[s for s, _ in attempts[:n]])
                doc["finished"].append(step)
                return doc, "ok"
            doc["finished"].append(step)
    return doc, "blocked"


def _jsonl_errors(text):
    msgs = []
    for line in (text or "").splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and e.get("type") in ("error", "turn.failed"):
            m = e.get("message") or (e.get("error") or {}).get("message")
            if isinstance(m, str):
                msgs.append(m[:200])
    return " | ".join(msgs[-3:])


def drive(out, approver, orchestrator, deadline_seconds):
    deadline = Deadline(deadline_seconds)
    os.makedirs(out, exist_ok=True)
    probe_path = os.path.join(out, "probe_auth.txt")
    open(probe_path, "w").close()
    osum = {"requested": bool(orchestrator), "finished": [], "incomplete": []}
    with open(os.path.join(out, "transcript.txt"), "w") as tr:
        runner = Runner(tr, child_env(os.environ))
        scratch = git_project(runner, out)
        c = Check(out, approver, deadline, runner, scratch)
        run_flow(c, probe_path)
        orch_state = None
        if orchestrator and not c.failed and not c.incomplete:
            orch_state_doc, orch_state = orchestrator_check(c, out)
            osum = dict(orch_state_doc, requested=True)
        elif orchestrator:
            osum = {"requested": True, "finished": [], "incomplete": ["orchestrator-check"], "judgment": None,
                    "author": None, "review": None, "orchestrator": dict(ORCH), "attempts": [], "sandbox_settings": None}
    c.summary["zf1_annot_digest"] = zf1_digest()
    if c.incomplete:
        c.incomplete += [s for s in STEPS if s not in c.finished and s not in c.incomplete and s != "dispositions"
                         and s != "orchestrator-check"]
    elif not c.failed:
        expected = ["survey", "select", "probe-auth", "approve", "dispatch", "wait", "judge", "review"]
        c.incomplete += [s for s in expected if s not in c.finished]
    summary = dict(c.summary, finished=c.finished, incomplete=c.incomplete)
    if c.failed:
        summary["failure"] = c.failed
    write_json(os.path.join(out, "summary.json"), summary)
    write_json(os.path.join(out, "orchestrator_summary.json"), osum)
    ok, why = summary_check(summary)
    print("summary: %s" % os.path.join(out, "summary.json"))
    if c.failed:
        print("FAIL: %s" % c.failed)
        return 1
    if c.incomplete or orch_state == "deadline":
        print("deadline reached; unfinished: %s" % ", ".join(c.incomplete + osum.get("incomplete", [])))
        return 4
    for w in why:
        print("FAIL: " + w)
    if not ok:
        return 1
    if orchestrator and orch_state != "ok":
        print("FAIL: the orchestrator was blocked after every allowed sandbox setting")
        return 3
    print("OK: DONE, author codex/gpt-6.2-sol/high, review agy/gemini-4-neon-high, all auth probes ok")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--out", required=True, metavar="DIR")
    ap.add_argument("--approver", required=True, metavar="TEXT")
    ap.add_argument("--orchestrator-check", action="store_true")
    ap.add_argument("--deadline-seconds", type=int, default=DEFAULT_DEADLINE, metavar="N")
    a = ap.parse_args(argv)
    if a.deadline_seconds < 1 or not a.approver.strip():
        ap.error("--deadline-seconds must be positive and --approver must not be blank")
    problem = overseer_problem(OVERSEER)
    if problem:
        sys.stderr.write("refusing to run: %s\n" % problem)
        return 2
    return drive(os.path.abspath(a.out), a.approver, a.orchestrator_check, a.deadline_seconds)


if __name__ == "__main__":
    sys.exit(main())
