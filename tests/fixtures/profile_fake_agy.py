#!/usr/bin/python3
"""Synthetic CLI and same-session metadata for private acceptance. No provider connection."""

import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

root = Path(__file__).resolve().parent
args = sys.argv[1:]
mode = (root / "mode").read_text().strip()
with (root / "calls").open("a") as f:
    f.write(
        json.dumps({"args": args, "cwd": os.getcwd(), "env_names": sorted(os.environ)})
        + "\n"
    )
assert not any(k.startswith("ANTHROPIC_") for k in os.environ)
if args == ["--version"]:
    print("1.5.18")
    sys.exit()
roles = {
    "gemini-4-neon-high": "Gemini 4 Neon (High)",
    "claude-sonnet-5-5-high": "Claude Sonnet 5.5 (High)",
    "claude-opus-5-5-high": "Claude Opus 5.5 (High)",
    "gemini-4-hydrogen-high": "Gemini 4 Hydrogen (High)",
}
if args == ["models"]:
    print("\n".join(k + "\t" + v for k, v in roles.items()))
    sys.exit()


def arg(name):
    return args[args.index(name) + 1]


model, effort, prompt = arg("--model"), arg("--effort"), arg("--print")
label = roles[model]
if prompt in ("/model", "/usage"):
    if mode == "preflight_auth":
        sys.exit(3)
    if prompt == "/model":
        data = {"id": model, "effort": effort, "label": label, "is_default": False}
    else:
        groups = []
        for name, members in [
            ("Gemini Models", ["Gemini 4 Neon", "Gemini 4 Hydrogen"]),
            ("Claude and GPT models", ["Claude Sonnet 5.5", "Claude Opus 5.5"]),
        ]:
            groups.append(
                dict(
                    name=name,
                    description="Models within this group: " + ", ".join(members),
                    buckets=[
                        dict(
                            id=name + "-" + w,
                            window=w,
                            remaining_fraction=(
                                0.0 if mode == "preflight_quota" else 0.8
                            ),
                            reset_time="2027-01-01T00:00:00Z",
                        )
                        for w in ("weekly", "5h")
                    ],
                )
            )
        data = dict(groups=groups)
    print(
        json.dumps(
            dict(
                status="SUCCESS", num_turns=0, command=dict(name=prompt[1:], data=data)
            )
        )
    )
    sys.exit()
assert (
    arg("--print-timeout") == "0s"
    and arg("--output-format") == "stream-json"
    and "--disable-slash-commands" in args
)
assert arg("--effort") == "high"
assert json.loads(arg("--settings"))["useG1Credits"] is False
if mode == "timeout":
    time.sleep(10)
session_file = root / "fixed-session-id"
cid = (
    str(uuid.UUID(session_file.read_text().strip()))
    if session_file.exists()
    else str(uuid.uuid4())
)
agent = arg("--agent")


def emit(**obj):
    print(json.dumps(obj), flush=True)


emit(
    event="init",
    conversation_id=cid,
    init=dict(
        model=model, agent=agent, permission_mode="strict", cwd=os.getcwd(), tools=[]
    ),
)
if mode in ("auth", "quota", "service"):
    emit(
        event="result",
        result=dict(
            conversation_id=cid,
            num_turns=0,
            status="ERROR",
            error={
                "auth": "authentication failed",
                "quota": "quota exhausted",
                "service": "service unavailable",
            }[mode],
            finished_reason={
                "auth": "auth_error",
                "quota": "quota_exhausted",
                "service": "model_service_error",
            }[mode],
        ),
    )
    sys.exit(3)


def vint(n):
    out = bytearray()
    while n >= 128:
        out.append((n & 127) | 128)
        n >>= 7
    out.append(n)
    return bytes(out)


def field(n, data):
    if isinstance(data, str):
        data = data.encode()
    return vint(n * 8 + 2) + vint(len(data)) + data


db = Path.home() / ".gemini/antigravity-cli/conversations" / (cid + ".db")
db.parent.mkdir(parents=True, exist_ok=True)
if mode != "no_db":
    response_model = (
        model.removesuffix("-high") if model.startswith("gemini-") else model
    )
    gen = field(
        1,
        field(19, response_model if mode != "wrong_model" else "other-model")
        + field(21, label),
    ) + field(3, field(28, model))
    with sqlite3.connect(db) as c:
        c.execute("create table if not exists gen_metadata(idx integer, data blob)")
        if session_file.exists():
            c.execute("delete from gen_metadata")
        c.execute(
            "insert into gen_metadata values (0,?)",
            (b"bad" if mode == "malformed_db" else gen,),
        )
if mode == "malformed_stream":
    print("not json")
    sys.exit()
if mode == "tool":
    emit(
        event="step_update",
        step_update=dict(
            conversation_id=cid, step_type="tool", state="done", step_index=1
        ),
    )
if (root / "answer").exists():
    response = (root / "answer").read_text()
else:
    nons = re.findall(r"OK-[0-9a-f]{16,64}|[0-9a-f]{24,64}", prompt)
    response = nons[-1] if nons else "OK"
if mode == "wrong_answer":
    response = "wrong-answer"
emit(
    event="step_update",
    step_update=dict(
        conversation_id=cid, step_type="agent_response", state="done", step_index=2
    ),
)
emit(
    event="result",
    result=dict(
        conversation_id=str(uuid.uuid4()) if mode == "wrong_session" else cid,
        status="SUCCESS",
        response=response,
        num_turns=1,
        usage={"total_tokens": 10},
    ),
)
