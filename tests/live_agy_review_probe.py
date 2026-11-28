"""Live probe: one minimal schema-constrained reviewer call through the real adapters.

    python3 tests/live_agy_review_probe.py --root DIR [--family claude] [--harness agy|claude] [--model M]

Reads DIR/.overseer/models.json, defaults to the claude-family review role and its recorded harness,
makes ONE call (ask for the field "answer" set to "ok"), prints one JSON object
{harness, family, model, rc, ok, structured, classification} and exits 0 only when the reply parsed
as JSON with answer == "ok". It runs with the worker environment and never sets or reads API keys.
Not collected by pytest (the name has no test_ prefix).
"""
import argparse
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "skills", "glab-overseer", "scripts"))

from overseer import adapters, env as E, models  # noqa: E402

PROMPT = 'Set the field "answer" to the word ok.'


def choose(cache, family, harness, model):
    roles = models.roles_for(cache, family)
    if roles is None:
        raise SystemExit("family %s is unavailable in models.json" % family)
    if harness is None:
        harness = roles.get("review_harness") or adapters.BINARY[family]
    if model is None:
        model = roles["review_cli"] if harness == "claude" and roles.get("review_harness") == "agy" \
            and family == "claude" else roles["review"]
    return harness, model


def probe(root, family="claude", harness=None, model=None, timeout=180):
    cache = models.load_valid(root)
    if cache is None:
        raise SystemExit("models.json is missing or malformed")
    harness, model = choose(cache, family, harness, model)
    with tempfile.TemporaryDirectory(prefix="ovr-probe-cwd-") as cwd, \
            tempfile.TemporaryDirectory(prefix="ovr-probe-task-") as task_dir:
        inv = adapters.prepare(family, "reviewer", model, PROMPT, cwd, task_dir=task_dir,
                               schema=adapters.PROBE_SCHEMA, transport="file", schema_flag=True,
                               harness=harness)
        r = E.run_tool(inv["argv"], E.worker_env(), timeout, cwd=inv["cwd"], stdin=inv["stdin"])
    res = adapters.parse_result(family, r["rc"], r["stdout"], r["stderr"], harness=harness)
    structured = res["structured"]
    if not isinstance(structured, dict):
        structured = adapters.extract_json(res["text"])
    good = bool(res["ok"] and isinstance(structured, dict) and structured.get("answer") == "ok")
    return {"harness": harness, "family": family, "model": model, "rc": r["rc"], "ok": good,
            "structured": structured, "classification": res["classification"]}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--root", required=True)
    p.add_argument("--family", default="claude", choices=list(models.FAMILIES))
    p.add_argument("--harness", default=None, choices=list(adapters.HARNESSES))
    p.add_argument("--model", default=None)
    p.add_argument("--timeout", type=float, default=180)
    a = p.parse_args(argv)
    out = probe(a.root, a.family, a.harness, a.model, a.timeout)
    print(json.dumps(out, sort_keys=True))
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
