#!/usr/bin/python3
"""Synthetic Codex CLI for the explicit reserve path."""

import datetime
import json
import os
from pathlib import Path
import sys
import uuid

base = Path(__file__).resolve().parent
args = sys.argv[1:]
assert args[0] == "--no-daemon"
args = args[1:]
assert all(not k.startswith(("ANTHROPIC_", "CLAUDE_", "OPENAI_")) for k in os.environ)
with (base / "codex-calls").open("a") as f:
    f.write(json.dumps(args) + "\n")
mode = (base / "mode").read_text()
if args == ["--version"]:
    print("codex-cli 0.172.0")
elif args == ["login", "status"]:
    print("Logged in using API key" if mode == "auth" else "Logged in using ChatGPT")
elif args == ["debug", "models", "--bundled"]:
    if mode == "bad_catalog":
        print('["gpt-6.2-sol"]')
        sys.exit(0)
    print(
        json.dumps(
            [
                {
                    "slug": "gpt-6.2-sol",
                    "visibility": "list",
                    "supported_reasoning_levels": [{"effort": "high"}],
                }
            ]
        )
    )
else:
    assert args[:3] == ["-a", "never", "exec"] and args[-1] == "-"
    assert args[args.index("--model") + 1] == "gpt-6.2-sol"
    assert 'model_reasoning_effort="high"' in args and "--ignore-user-config" in args
    assert "--ignore-rules" in args and "read-only" in args
    assert "shell_tool" in args and "multi_agent" in args
    assert "synthetic disagreement" in sys.stdin.read()
    if mode == "quota":
        sys.exit(6)
    sid = str(uuid.uuid4())

    def emit(obj):
        print(json.dumps(obj))

    emit({"type": "thread.started", "thread_id": sid})
    emit({"type": "turn.started"})
    kind = "command_execution" if mode == "tool" else "agent_message"
    emit(
        {"type": "item.completed", "item": {"type": kind, "text": "Synthetic advice."}}
    )
    if mode == "two_messages":
        emit(
            {
                "type": "item.completed",
                "item": {"type": "agent_message", "text": "Second message."},
            }
        )
    emit({"type": "turn.completed"})
    now = datetime.datetime.now(datetime.timezone.utc)
    dest = Path(os.environ["CODEX_HOME"]) / "sessions" / now.strftime("%Y/%m/%d")
    dest.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "type": "session_meta",
            "payload": {"id": sid, "cwd": os.getcwd(), "model_provider": "openai"},
        },
        {
            "type": "turn_context",
            "timestamp": now.isoformat(),
            "payload": {
                "cwd": os.getcwd(),
                "model": "gpt-6.2-sol",
                "effort": "low" if mode == "drift" else "high",
            },
        },
    ]
    if mode != "missing":
        (dest / ("rollout-test-" + sid + ".jsonl")).write_text(
            "\n".join(map(json.dumps, rows)) + "\n"
        )
