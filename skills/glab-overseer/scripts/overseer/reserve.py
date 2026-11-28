"""Explicit advisory reserve adjudication for a bound profile. No dispatcher calls this command."""

import datetime
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from . import approval, env, paths, profile, profile_transport, route_preflight, routes, slurm, store

# This adapter reads the exec JSONL and session-record formats of this version.
VERSION = "codex-cli 0.172.0"
DISABLED = ("apps", "plugins", "hooks", "shell_tool", "unified_exec", "multi_agent",
            "multi_agent_v2", "computer_use", "image_generation", "in_app_browser")


def configure(parser):
    parser.add_argument("unit")
    parser.add_argument("--plan")
    parser.add_argument("--dispute", required=True, help="public-safe statement of the specific dispute")
    parser.add_argument("--evidence", required=True, action="append",
                        help="public-safe evidence excerpt or reference, supplied literally")
    parser.add_argument("--timeout", default=600, type=int)


def _run(argv, child, cwd, timeout, prompt=None):
    result = env.run_tool(argv, child, timeout, cwd=cwd, stdin=prompt)
    if result["timed_out"]:
        raise ValueError("supervisor_timeout")
    if result["rc"] != 0:
        raise ValueError("cli_error")
    return result["stdout"], result["stderr"]


def _current_allowance(account_home):
    """Read only the current originating Codex thread's recent account limits."""
    thread = os.environ.get("CODEX_THREAD_ID")
    if not profile_transport.is_canonical_uuid(thread):
        raise ValueError("allowance_unknown")
    sessions = account_home / "sessions"
    files = list(sessions.glob("*/*/*/rollout-*-" + thread + ".jsonl"))
    if len(files) != 1 or files[0] != files[0].resolve() or not files[0].is_file():
        raise ValueError("allowance_unknown")
    latest = None
    with files[0].open() as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
                raise ValueError("allowance_unknown")
            payload = event["payload"]
            limits = payload.get("rate_limits")
            if (event.get("type") == "event_msg" and payload.get("type") == "token_count"
                    and isinstance(limits, dict) and limits.get("limit_id") == "codex"):
                latest = event["timestamp"], limits
    if latest is None:
        raise ValueError("allowance_unknown")
    stamp, limits = latest
    age = time.time() - datetime.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    if not 0 <= age <= 300:
        raise ValueError("allowance_unknown")
    windows = []
    for name in ("primary", "secondary"):
        v = limits.get(name)
        if v is None and name == "secondary":
            continue
        if not isinstance(v, dict):
            raise ValueError("allowance_unknown")
        used, minutes, reset = v.get("used_percent"), v.get("window_minutes"), v.get("resets_at")
        if (type(used) not in (int, float) or not 0 <= used <= 100
                or type(minutes) is not int or minutes <= 0
                or type(reset) is not int or reset <= time.time()):
            raise ValueError("allowance_unknown")
        if used == 100:
            raise ValueError("quota_exhausted")
        windows.append(dict(window_minutes=minutes, remaining_percent=100-used, resets_at=reset))
    return dict(group="codex", timestamp=stamp, windows=windows)


def _decision(output, account_home, scratch, route, started):
    """Accept one fresh thread, one model turn and a single final advisory message."""
    events = [json.loads(line) for line in output.splitlines() if line.strip()]
    if not all(isinstance(e, dict) for e in events):
        raise ValueError("unexpected_events")
    kinds = [e["type"] for e in events]
    if (kinds[:2] != ["thread.started", "turn.started"] or kinds[-1:] != ["turn.completed"]
            or any(k not in ("item.started", "item.completed") for k in kinds[2:-1])):
        raise ValueError("unexpected_events")
    sid = events[0]["thread_id"]
    if not profile_transport.is_canonical_uuid(sid):
        raise ValueError("unverified_session")
    items = [e["item"] for e in events if e["type"].startswith("item.")]
    if any(i.get("type") not in ("agent_message", "reasoning") for i in items):
        raise ValueError("unexpected_tools")
    answers = [e["item"]["text"] for e in events if e["type"] == "item.completed"
               and e["item"]["type"] == "agent_message"]
    if len(answers) != 1 or not isinstance(answers[0], str) or not answers[0].strip():
        raise ValueError("missing_advice")
    sessions = account_home / "sessions"
    files = list(sessions.glob("*/*/*/rollout-*-" + sid + ".jsonl"))
    if len(files) != 1 or files[0].is_symlink() or not files[0].is_file():
        raise ValueError("unverified_session")
    rows = [json.loads(line) for line in files[0].read_text().splitlines()]
    if not all(isinstance(r, dict) and isinstance(r.get("payload"), dict) for r in rows):
        raise ValueError("unverified_session")
    meta = [r["payload"] for r in rows if r.get("type") == "session_meta"]
    turns = [r for r in rows if r.get("type") == "turn_context"]
    if (len(meta) != 1 or meta[0].get("id") != sid or meta[0].get("cwd") != scratch
            or meta[0].get("model_provider") != "openai" or len(turns) != 1):
        raise ValueError("unverified_session")
    turn = turns[0]["payload"]
    ts = datetime.datetime.fromisoformat(turns[0]["timestamp"].replace("Z", "+00:00")).timestamp()
    if (not started - 1 <= ts <= time.time() + 1 or turn.get("cwd") != scratch
            or turn.get("model") != route.model or turn.get("effort") != route.effort):
        raise ValueError("unverified_route")
    return sid, answers[0]


def _invoke(route, root, prompt, timeout, record):
    placement = slurm.local_agent_problem(root)
    if placement:
        raise ValueError("allocation_required")
    seconds, _, error = profile_transport._host_slurm_budget(timeout)
    if error or seconds <= 0:
        raise ValueError("watchdog_error")
    deadline = time.monotonic() + seconds
    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise ValueError("supervisor_timeout")
        return left
    exe = env.resolve_exe("codex", os.environ.get("PATH", ""))
    if not exe or os.path.commonpath((os.path.realpath(exe), root)) == root:
        raise ValueError("missing_binary")
    account_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")).resolve()
    with route_preflight.neutral_scratch_dir(prefix="overseer-reserve-", forbidden=(root,)) as scratch:
        child = {k: os.environ[k] for k in ("LANG", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY",
                 "NO_PROXY") if k in os.environ}
        child.update(HOME=scratch, CODEX_HOME=str(account_home), PATH="/usr/bin:/bin")
        cli = [exe, "--no-daemon"]
        out, _ = _run(cli + ["--version"], child, scratch, remaining())
        if out.strip() != VERSION:
            raise ValueError("unsupported_version")
        out, err = _run(cli + ["login", "status"], child, scratch, remaining())
        if (out + err).strip() != "Logged in using ChatGPT":
            raise ValueError("account_auth_unverified")
        out, _ = _run(cli + ["debug", "models", "--bundled"], child, scratch, remaining())
        catalog = json.loads(out)
        models = catalog["models"] if isinstance(catalog, dict) else catalog
        if not isinstance(models, list) or not all(isinstance(m, dict) for m in models):
            raise ValueError("route_unavailable")
        matches = [m for m in models if m.get("slug") == route.model and m.get("visibility") == "list"]
        if len(matches) != 1 or not any(e.get("effort") == route.effort for e in matches[0]["supported_reasoning_levels"]):
            raise ValueError("route_unavailable")
        record["account_allowance"] = _current_allowance(account_home)
        record["selected"] = route._asdict()
        argv = cli + ["-a", "never", "exec", "--ignore-user-config", "--ignore-rules",
                      "--skip-git-repo-check", "--sandbox", "read-only", "--json", "--model", route.model]
        for flag in DISABLED:
            argv.extend(("--disable", flag))
        for setting in ('model_provider="openai"', 'forced_login_method="chatgpt"', 'web_search="disabled"',
                        'model_reasoning_effort="' + route.effort + '"', "project_doc_max_bytes=0"):
            argv.extend(("-c", setting))
        argv.append("-")
        started = time.time()
        output, _ = _run(argv, child, scratch, remaining(), prompt=prompt)
        return _decision(output, account_home, scratch, route, started)


def run(args):
    if profile.active_profile() != "zf1-annot":
        raise ValueError("explicit reserve adjudication requires the bound profile")
    if (not 1 <= args.timeout <= 3600 or not args.dispute.strip() or not all(e.strip() for e in args.evidence)):
        raise ValueError("provide a dispute, nonblank evidence and a timeout of 1 to 3600 seconds")
    prompt = ("Give an advisory judgment on this dispute using only the supplied evidence. "
              "Do not use tools or inspect files.\nDispute\n" + args.dispute + "\nEvidence\n"
              + "\n".join(args.evidence))
    if len(prompt.encode()) > 32000:
        raise ValueError("dispute and evidence exceed 32000 bytes")
    root = paths.find_root(args.root)
    with store.ProjectLock(root, "adjudicate"):
        pid = args.plan or approval.find_plan_for_unit(root, args.unit)
        approved = approval.require_approval(root, pid)
        plan = approval.effective_plan(root, pid)
        if plan.get("routing_profile") != "zf1-annot" or not any(u["id"] == args.unit for u in plan["units"]):
            raise ValueError("reserve action requires a unit in the approved profiled plan")
        route = routes.resolve("reserve")
        dest = Path(paths.unit_dir(root, pid, args.unit)) / "adjudications" / uuid.uuid4().hex
        dest.mkdir(mode=0o700, parents=True)
        record = dict(profile.profile_identity(), role="reserve", plan_id=pid, unit_id=args.unit,
                      approval_digest=approved["digest"], requested=route._asdict(), state="started",
                      input_sha256=hashlib.sha256(prompt.encode()).hexdigest(), time=store.utc_now())
        path = str(dest / "checkpoint.json")
        store.write_json_atomic(path, record)
        started = time.monotonic()
        try:
            sid, advice = _invoke(route, root, prompt, args.timeout, record)
            store.write_json_atomic(str(dest / "advice.json"), {"session_id": sid, "advice": advice})
        except (ValueError, OSError, TypeError, KeyError, IndexError, AttributeError, OverflowError) as exc:
            category = str(exc)
            codes = ("supervisor_timeout", "cli_error", "allocation_required", "watchdog_error",
                     "missing_binary", "unsupported_version", "account_auth_unverified", "route_unavailable",
                     "allowance_unknown", "quota_exhausted",
                     "unexpected_events", "unverified_session", "unexpected_tools", "missing_advice", "unverified_route")
            record.update(state="failed", category=category if category in codes else "invalid_evidence")
        else:
            record.update(state="complete", observed=route._asdict())
        record["elapsed_seconds"] = round(time.monotonic() - started, 3)
        store.write_json_atomic(path, record)
    result = dict(record, checkpoint_file=path)
    if record["state"] == "complete":
        result["advice_file"] = str(dest / "advice.json")
    print(json.dumps(result, sort_keys=True))
    return int(record["state"] != "complete")
