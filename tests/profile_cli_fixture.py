"""Disposable synthetic bare remote, checkout, agy double and real CLI."""

from pathlib import Path
import json
import shutil
import subprocess
import sys
import time

b = Path(__file__).resolve().parent
repo = b.parent
entry = repo / "skills/glab-overseer/scripts/overseer.py"


class Fixture:
    def __init__(
        self, parent, *, scope=None, author_role="feature", review_role="review"
    ):
        scope = list(scope) if scope is not None else ["hello.txt"]
        self.home = parent / "home"
        self.home.mkdir()
        self.bin = parent / "bin"
        self.bin.mkdir()
        self.root = parent / "project"
        self.root.mkdir()
        self.remote = parent / "origin.git"
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.bin),
            "LC_ALL": "C.UTF-8",
            "OVERSEER_DISABLE_SLURM": "1",
            "ANTHROPIC_API_KEY": "synthetic-sentinel",
        }
        for name in ("git", "cat", "sh", "bash"):
            (self.bin / name).symlink_to(shutil.which(name))
        body = (b / "fixtures/profile_fake_agy.py").read_text().split("\n", 1)[1]
        (self.bin / "agy").write_text("#!" + sys.executable + "\n" + body)
        (self.bin / "agy").chmod(0o700)
        for name in ("claude", "codex"):
            f = self.bin / name
            f.write_text(
                "#!/bin/sh\necho "
                + name
                + " >> "
                + str(self.bin / "traps")
                + "\nexit 99\n"
            )
            f.chmod(0o700)
        self.mode("ok")
        self.git("init", "-q", "--bare", str(self.remote))
        self.git("init", "-q", "-b", "main")
        (self.root / "hello.txt").write_text("before\n")
        self.git("add", "hello.txt")
        self.git(
            "-c",
            "user.name=Synthetic",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )
        self.git("remote", "add", "origin", str(self.remote))
        self.git("push", "-q", "origin", "main")
        unit = {
            "id": "feature",
            "kind": "code",
            "title": "Synthetic edit",
            "prompt": "Change hello.txt from before to after. Only edit hello.txt.",
            "claims": ["Synthetic edit passes"],
            "test_command": 'test "$(cat hello.txt)" = after',
            "outputs": ["hello.txt"],
            "scope": scope,
            "needs": [],
            "author_role": author_role,
            "review_role": review_role,
        }
        plan = {
            "repo": "fixture/test",
            "routing_profile": "zf1-annot",
            "plan_id": "synthetic-check",
            "target_branch": "main",
            "scope": scope,
            "slurm": {"partition": "cpu", "time": "00:01:00", "mem": "1G"},
            "units": [unit],
        }
        self.plan = parent / "plan.json"
        self.plan.write_text(json.dumps(plan))
        self.cli("plan", "approve", str(self.plan), "--approver", "synthetic-tester")
        self.state = (
            self.root / ".overseer-zf1-annot/plans/synthetic-check/units/feature"
        )

    def git(self, *args):
        return subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def mode(self, value):
        (self.bin / "mode").write_text(value)

    def cli(self, *args, ok=True):
        p = subprocess.run(
            [
                sys.executable,
                "-B",
                str(entry),
                "--root",
                str(self.root),
                "--routing-profile",
                "zf1-annot",
                *args,
            ],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if ok is not None:
            assert (p.returncode == 0) == ok, (args, p.returncode, p.stdout, p.stderr)
        return p

    def events(self):
        f = self.bin / "calls"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def wait_exit(self, kind="author", attempt=1, seq=None):
        d = self.state / "attempts" / ("a%d" % attempt) / "inv"
        until = time.monotonic() + 30
        while time.monotonic() < until:
            files = list(d.glob((seq if seq else "*-" + kind) + "/exit.json"))
            if files:
                return sorted(files)[-1].parent
            time.sleep(0.2)
        raise AssertionError("missing local worker exit")


def patch(path, before, after):
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -1 +1 @@\n-{before}\n+{after}\n"
    )


def model_calls(f):
    out = []
    for event in f.events():
        argv = event["args"]
        if "--print" in argv and argv[argv.index("--print") + 1] not in (
            "/model",
            "/usage",
        ):
            out.append(event)
    return out
