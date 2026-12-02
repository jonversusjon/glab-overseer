#!/usr/bin/env python3
"""Live diff of the default (no profile) behaviour: a base commit against this checkout.

    python3 tests/live_default_diff.py --base SHA --out DIR --historical-review-id ID

Adds a detached worktree of SHA under DIR, then for each host (google, claude) and each agy listing
(live: the real `agy models`; historical: the real listing plus one line `ID<TAB>Historical (High)`) runs the
base and this checkout's overseer.py in fresh scratch git projects with OVERSEER_DISABLE_SLURM=1:
`models --host H`, `survey`, `status`. Only the scratch path and timestamps are normalised.

Writes DIR/diff_<listing>_<host>.txt and DIR/verdict.json
{"historical": {host: {ok, changed_lines}}, "live": {host: {ok, changed_lines}}}. The worktree is removed at
the end. Exit 0 only when every verdict is ok.

  historical ok: changed_lines > 0, every changed line names a review model, and replacing ID by this
                 checkout's hydrogen-high reviewer id in the base output gives the branch output exactly.
  live ok:       this checkout resolves a hydrogen-high reviewer and every differing line is a reviewer line.

Not collected by pytest (the name has no test_ prefix). No GitHub call, no model call and no API key: the
child environment is an allowlist without secrets, and the ID value only ever lives in the command line and DIR.
"""
import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
from live_named_profile_check import child_env, overseer_problem  # noqa: E402

HOSTS = ("google", "claude")
LISTINGS = ("live", "historical")
COMMANDS = (("models", "--host", "{host}"), ("survey",), ("status",))
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
REVIEW_TOKEN = re.compile(r"review=([^\s,)]+)")
HYDROGEN = re.compile(r"gemini-\d+(?:\.\d+)*-hydrogen-high")
REVIEW_LINE = re.compile(r"review", re.I)


# ---- pure parts ---------------------------------------------------------------

def normalise(text, scratch):
    """Replace the scratch path and every timestamp; nothing else is touched."""
    out = text.replace(scratch, "<SCRATCH>").replace(os.path.realpath(scratch), "<SCRATCH>")
    return STAMP.sub("<TIME>", out)


def changed(base, branch):
    """The lines that differ, as ('-', line) / ('+', line), in diff order."""
    out = []
    for l in difflib.unified_diff(base.splitlines(), branch.splitlines(), lineterm="", n=0):
        if l.startswith(("---", "+++", "@@")):
            continue
        out.append((l[0], l[1:]))
    return out


def reviewer_ids(text):
    return [m.group(1) for m in REVIEW_TOKEN.finditer(text)]


def google_reviewer(text):
    """The reviewer id on the `google:` line of `models` output, else None."""
    for l in text.splitlines():
        if l.startswith("google:"):
            m = REVIEW_TOKEN.search(l)
            return m.group(1) if m else None
    return None


def historical_verdict(base, branch, hist_id):
    """{ok, changed_lines, why}: see the module docstring."""
    ch = changed(base, branch)
    why = []
    if not ch:
        why.append("no line differs: the historical entry did not change the base resolution")
    for _, l in ch:
        if not REVIEW_LINE.search(l):
            why.append("a changed line does not name a review model: %s" % l.strip()[:120])
    rid = google_reviewer(branch)
    if not rid or not HYDROGEN.fullmatch(rid):
        why.append("the branch did not resolve a hydrogen-high reviewer (%r)" % (rid,))
    elif base.replace(hist_id, rid) != branch:
        why.append("replacing the historical id by %s in the base output does not give the branch output" % rid)
    return {"ok": not why, "changed_lines": len(ch), "why": why}


def live_verdict(base, branch):
    ch = changed(base, branch)
    why = []
    rid = google_reviewer(branch)
    if not rid or not HYDROGEN.fullmatch(rid):
        why.append("the branch did not resolve a hydrogen-high reviewer (%r)" % (rid,))
    for _, l in ch:
        if not REVIEW_LINE.search(l):
            why.append("a differing line is not a reviewer line: %s" % l.strip()[:120])
    return {"ok": not why, "changed_lines": len(ch), "why": why}


def wrapper_script(real_agy, hist_id):
    """A shell wrapper that appends the historical listing line to `agy models` and execs real agy otherwise."""
    q = lambda s: "'" + s.replace("'", "'\\''") + "'"  # noqa: E731
    return ("#!/bin/sh\n"
            'if [ "$1" = "models" ]; then\n'
            '  %s "$@" || exit $?\n'
            "  printf '%%s\\t%%s\\n' %s %s\n"
            "  exit 0\n"
            "fi\n"
            'exec %s "$@"\n') % (q(real_agy), q(hist_id), q("Historical (High)"), q(real_agy))


def diff_text(base, branch, label):
    return "".join(l + "\n" for l in difflib.unified_diff(
        base.splitlines(), branch.splitlines(), "base " + label, "branch " + label, lineterm=""))


def all_ok(verdict):
    return all(v.get("ok") for k in LISTINGS for v in (verdict.get(k) or {}).values()) and \
        all(len(verdict.get(k) or {}) == len(HOSTS) for k in LISTINGS)


# ---- driver ------------------------------------------------------------------

def run(argv, cwd, env, timeout=300):
    r = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def fresh_project(path, env):
    os.makedirs(path)
    git = ["git", "-c", "user.name=overseer-check", "-c", "user.email=check@localhost"]
    run(["git", "init", "-q", "-b", "main"], path, env)
    with open(os.path.join(path, "README.md"), "w") as f:
        f.write("scratch\n")
    run(git + ["add", "-A"], path, env)
    run(git + ["commit", "-q", "-m", "init"], path, env)
    return path


def capture(overseer, scratch, env, host):
    out = []
    for cmd in COMMANDS:
        args = [a.format(host=host) for a in cmd]
        rc, o, e = run([sys.executable, overseer, "--root", scratch] + args, scratch, env)
        out.append("$ overseer %s\n%s%s[rc=%d]\n" % (" ".join(args), o, ("--- stderr ---\n" + e) if e else "", rc))
    return normalise("".join(out), scratch)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--base", required=True, metavar="SHA")
    ap.add_argument("--out", required=True, metavar="DIR")
    ap.add_argument("--historical-review-id", required=True, metavar="ID")
    a = ap.parse_args(argv)
    branch_overseer = os.path.join(REPO, "skills", "glab-overseer", "scripts", "overseer.py")
    problem = overseer_problem(branch_overseer)
    if problem:
        sys.stderr.write("refusing to run: %s\n" % problem)
        return 2
    out = os.path.abspath(a.out)
    os.makedirs(out, exist_ok=True)
    base_env = child_env(os.environ)
    real_agy = shutil.which("agy", path=base_env.get("PATH"))
    if not real_agy:
        sys.stderr.write("agy is not on PATH: the live listing cannot be read\n")
        return 2
    wt = os.path.join(out, "base_worktree")
    rc, _, e = run(["git", "worktree", "add", "--detach", wt, a.base], REPO, base_env)
    if rc:
        sys.stderr.write("could not add the base worktree: %s\n" % e.strip())
        return 2
    verdict = {"historical": {}, "live": {}}
    try:
        base_overseer = os.path.join(wt, "skills", "glab-overseer", "scripts", "overseer.py")
        hist_bin = os.path.join(out, "histbin")
        os.makedirs(hist_bin, exist_ok=True)
        wrapper = os.path.join(hist_bin, "agy")
        with open(wrapper, "w") as f:
            f.write(wrapper_script(real_agy, a.historical_review_id))
        os.chmod(wrapper, 0o755)
        for listing in LISTINGS:
            env = dict(base_env)
            if listing == "historical":
                env["PATH"] = hist_bin + os.pathsep + env.get("PATH", "")
            for host in HOSTS:
                texts = {}
                for side, path in (("base", base_overseer), ("branch", branch_overseer)):
                    scratch = fresh_project(os.path.join(out, "scratch_%s_%s_%s" % (listing, host, side)), env)
                    texts[side] = capture(path, scratch, env, host)
                label = "%s %s" % (listing, host)
                with open(os.path.join(out, "diff_%s_%s.txt" % (listing, host)), "w") as f:
                    f.write(diff_text(texts["base"], texts["branch"], label))
                v = historical_verdict(texts["base"], texts["branch"], a.historical_review_id) \
                    if listing == "historical" else live_verdict(texts["base"], texts["branch"])
                verdict[listing][host] = v
    finally:
        run(["git", "worktree", "remove", "--force", wt], REPO, base_env)
    with open(os.path.join(out, "verdict.json"), "w") as f:
        json.dump({k: {h: {"ok": v["ok"], "changed_lines": v["changed_lines"]} for h, v in verdict[k].items()}
                   for k in LISTINGS}, f, indent=2, sort_keys=True)
    for k in LISTINGS:
        for h, v in verdict[k].items():
            print("%s %s: %s (changed lines: %d)%s" % (k, h, "ok" if v["ok"] else "FAIL", v["changed_lines"],
                                                       "" if v["ok"] else " " + "; ".join(v["why"])))
    return 0 if all_ok(verdict) else 1


if __name__ == "__main__":
    sys.exit(main())
