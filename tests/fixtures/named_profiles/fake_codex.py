"""A synthetic `codex` for the named-profile tests. No provider connection, no model call.

State lives in the directory named by FAKE_CODEX_STATE (baked into the wrapper script that tests/helpers.py
writes, because worker environments are allowlisted):
  mode        ok | quota | auth | noop | review_pass | review_fail | loggedout (default ok)
  calls.jsonl one JSON line per invocation: args, stdin, cwd, env names, HOME and CODEX_HOME
  catalog.json  the bundled-model catalog `debug models --bundled` prints
  help.txt      what `exec --help` prints
"""
import json
import os
import subprocess
import sys
import uuid

state = os.environ["FAKE_CODEX_STATE"]


def read(name, default=""):
    try:
        with open(os.path.join(state, name), encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return default


args = sys.argv[1:]
if args[:1] == ["--no-daemon"]:
    args = args[1:]
mode = read("mode", "ok")
stdin = sys.stdin.read() if args[-1:] == ["-"] else ""
with open(os.path.join(state, "calls.jsonl"), "a", encoding="utf-8") as f:
    f.write(json.dumps({"args": args, "stdin": stdin, "cwd": os.getcwd(), "env_names": sorted(os.environ),
                        "home": os.environ.get("HOME"), "codex_home": os.environ.get("CODEX_HOME")}) + "\n")


def emit(obj):
    print(json.dumps(obj))


if args == ["--version"]:
    print("codex-cli 0.172.0")
    sys.exit(0)
if args == ["login", "status"]:
    if mode == "loggedout":
        print("Not logged in")
        sys.exit(1)
    print("Logged in using ChatGPT")
    sys.exit(0)
if args == ["debug", "models", "--bundled"]:
    with open(os.path.join(state, "catalog.json"), encoding="utf-8") as f:
        sys.stdout.write(f.read())
    sys.exit(0)
if args[:2] == ["exec", "--help"]:
    with open(os.path.join(state, "help.txt"), encoding="utf-8") as f:
        sys.stdout.write(f.read())
    sys.exit(0)
if "exec" not in args:
    print("unexpected codex invocation: %s" % args, file=sys.stderr)
    sys.exit(64)

cwd = args[args.index("-C") + 1] if "-C" in args else os.getcwd()
sid = str(uuid.uuid4())
emit({"type": "thread.started", "thread_id": sid})
emit({"type": "turn.started"})
if mode in ("quota", "auth"):
    msg = ("You've hit your usage limit. Upgrade or try again later." if mode == "quota"
           else "unexpected status 401 Unauthorized: not logged in; please log in")
    emit({"type": "error", "message": msg})
    emit({"type": "turn.failed", "error": {"message": msg}})
    sys.exit(1)
if mode in ("review_pass", "review_fail"):
    review = ({"verdict": "PASS", "findings": []} if mode == "review_pass" else
              {"verdict": "FAIL", "findings": [{"id": "f1", "severity": "blocking", "claim": "c", "file": "src/alpha.py",
                                                "line": 1, "description": "d", "reproduction": ""}]})
    emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": json.dumps(review)}})
    emit({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
    sys.exit(0)
if mode != "noop":
    os.makedirs(os.path.join(cwd, "src"), exist_ok=True)
    with open(os.path.join(cwd, "src", "alpha.py"), "w", encoding="utf-8") as f:
        f.write("hi\n")
    git = ["git", "-c", "user.name=w", "-c", "user.email=w@localhost"]
    subprocess.run(git + ["add", "src"], cwd=cwd, check=True, capture_output=True)
    subprocess.run(git + ["commit", "-q", "-m", "work"], cwd=cwd, check=True, capture_output=True)
emit({"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": "done"}})
emit({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5}})
