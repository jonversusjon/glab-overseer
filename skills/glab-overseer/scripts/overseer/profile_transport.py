"""Bounded strict text-only agy transport with same-session identity proof.

Invokes a single verified agy subprocess inside a fresh, private synthetic
workspace with controlled `.agents/` scaffolding, strict settings, minimal
worker environment, host-side Slurm allocation watchdog capping, and read-only
UUID-bound SQLite `gen_metadata` verification for AGY 1.5.18.
"""
import json
import math
import os
import re
import shlex
import sqlite3
import stat
import sys
import threading
import time
import uuid
from pathlib import Path
from types import MappingProxyType

from . import env as E, routes

__all__ = (
    "STRICT_AGENT_NAME",
    "STRICT_PERMISSION_MODE",
    "SUPPORTED_AGY_VERSIONS",
    "expected_response_models",
    "invoke_text",
    "is_canonical_uuid",
    "is_supported_version",
    "matches_display_name",
)

SUPPORTED_AGY_VERSIONS = frozenset(("1.5.18",))
STRICT_AGENT_NAME = "zf1-text"
STRICT_PERMISSION_MODE = "strict"

_APPROVED_EFFORT_DISPLAY = MappingProxyType({
    "high": "(High)",
    "medium": "(Medium)",
})
_STRICT_FLAGS = MappingProxyType({
    "transport": "argv",
    "text_only": True,
    "allow_tools": False,
    "allow_subagents": False,
    "disable_slash_commands": True,
    "use_g1_credits": False,
    "allow_alternate": False,
})
_ENV_ALLOW = (
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "HTTPS_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
_FIXED_PATH = "/usr/bin:/bin"
_STRICT_DENY_PERMISSIONS = (
    "command(*)",
    "write_file(*)",
    "read_file(*)",
    "mcp(*)",
)
_FIXED_SETTINGS = MappingProxyType({
    "disableSlashCommands": True,
    "allowNonWorkspaceAccess": False,
    "toolPermission": STRICT_PERMISSION_MODE,
    "useG1Credits": False,
})
_FIXED_TAIL_ARGS = (
    "--agent",
    STRICT_AGENT_NAME,
    "--disable-slash-commands",
    "--print-timeout",
    "0s",
    "--output-format",
    "stream-json",
    "--print",
)

_HOOK_TIMEOUT_SECONDS = 5
_SLURM_MARGIN_SECONDS = 10
_SQUEUE_PATH = "/usr/bin/squeue"
_SQUEUE_TIMEOUT_SECONDS = 8
_MAX_PROMPT_CHARS = 120000
_MAX_TIMEOUT_SECONDS = 2000000

_REASON_RE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_QUOTA_RE = re.compile(
    r"\b(quota\s+exhausted|insufficient\s+quota|out\s+of\s+quota|"
    r"resource_exhausted|usage\s+limit\s+exceeded|rate\s+limit\s+exceeded)\b",
    re.IGNORECASE,
)
_AUTH_RE = re.compile(
    r"\b(not\s+logged\s+in|login\s+required|authentication\s+failed|"
    r"unauthenticated|unauthorized|invalid\s+credentials|"
    r"auth\s+token\s+expired|re-?authenticate)\b",
    re.IGNORECASE,
)
_SERVICE_REASONS = frozenset(("model_service_error", "provider_error", "upstream_error"))
_SERVICE_SOURCES = frozenset(("model_service", "provider", "upstream"))
_QUOTA_REASONS = frozenset((
    "quota_exhausted",
    "rate_limit",
    "rate_limited",
    "resource_exhausted",
    "insufficient_quota",
))
_AUTH_REASONS = frozenset((
    "auth_error",
    "authentication_error",
    "unauthorized",
    "unauthenticated",
    "invalid_credentials",
    "login_required",
))
_FORBIDDEN_EVENTS = frozenset((
    "tool_use",
    "tool_call",
    "tool_result",
    "subagent",
    "subagent_start",
    "subagent_end",
))
_FORBIDDEN_STEP_TYPES = frozenset((
    "tool",
    "tool_call",
    "tool_use",
    "subagent",
    "command",
    "mcp",
    "delegate",
))
_RESPONSE_STEP_TYPES = frozenset((
    "planner_response",
    "response",
    "assistant",
    "message",
    "final_response",
    "text",
))

_FAILURE_MESSAGES = MappingProxyType({
    "invalid_arguments": "invalid arguments or prompt for strict agy transport",
    "invalid_route": "unknown or invalid routing role",
    "unsupported_harness": "selected role does not use the agy harness",
    "unsupported_version": "unsupported agy CLI version for strict transport",
    "missing_binary": "agy executable not found or not executable",
    "invalid_timeout": "invalid transport timeout",
    "invalid_workspace": "synthetic transport workspace failed safety validation",
    "watchdog_error": "unable to establish safe Slurm allocation watchdog budget",
    "supervisor_timeout": "agy transport timed out under supervisor watchdog",
    "agy_print_timeout": "agy transport reported print_timeout",
    "quota_exhausted": "selected model quota is exhausted",
    "auth_error": "agy authentication or credential error",
    "model_service_error": "model service or provider reported an error",
    "cli_error_unattributed": "agy reported an error with unverified origin",
    "cli_error": "agy process exited nonzero",
    "malformed_output": "malformed stream-json output from agy",
    "missing_evidence": "missing or unreadable same-session generation evidence",
    "model_mismatch": "selected or observed model or effort mismatch",
    "bad_session": "invalid, mismatched, or reused agy session",
    "policy_violation": "strict text-only transport policy violation",
    "empty_output": "agy returned empty response text",
    "transport_error": "agy transport failed",
})

_AGENT_MD = (
    "---\n"
    "name: zf1-text\n"
    "description: Strict text-only response agent for overseer transport.\n"
    "mainAgent: true\n"
    "subagent: false\n"
    "tools: [finish]\n"
    "model: inherit\n"
    'commandExecutionPolicy: "off"\n'
    "inheritMcp: false\n"
    "inheritCustomizations: false\n"
    "---\n"
    "Work only from the supplied text. Return your answer directly.\n"
)

_HOOK_SCRIPT = (
    "import argparse\n"
    "import json\n"
    "import sys\n"
    "\n"
    "\n"
    "def main():\n"
    "    parser = argparse.ArgumentParser(add_help=False)\n"
    "    parser.add_argument('--event', choices=('start', 'tool'), required=True)\n"
    "    args = parser.parse_args()\n"
    "    try:\n"
    "        record = json.load(sys.stdin)\n"
    "    except Exception:\n"
    "        record = {}\n"
    "    if not isinstance(record, dict):\n"
    "        record = {}\n"
    "    if args.event == 'tool' and record.get('toolName') != 'finish':\n"
    "        print(json.dumps({'decision': 'deny', 'reason': 'Strict text-only transport forbids tools other than finish.'}))\n"
    "    else:\n"
    "        print('{}')\n"
    "    return 0\n"
    "\n"
    "\n"
    "if __name__ == '__main__':\n"
    "    raise SystemExit(main())\n"
)

_SEEN_SESSIONS_LOCK = threading.Lock()
_SEEN_SESSIONS = set()


def is_canonical_uuid(value):
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return False
    return parsed.int != 0 and str(parsed) == value


def is_supported_version(version):
    return isinstance(version, str) and version == version.strip() and version in SUPPORTED_AGY_VERSIONS


def expected_response_models(model_slug, effort):
    if not isinstance(model_slug, str) or not model_slug.strip():
        return frozenset()
    if effort not in _APPROVED_EFFORT_DISPLAY:
        return frozenset()
    slug = model_slug.strip()
    accepted = [slug]
    suffix = "-%s" % effort
    if slug.startswith("gemini-") and slug.endswith(suffix) and len(slug) > len(suffix):
        accepted.append(slug[:-len(suffix)])
    return frozenset(accepted)


def matches_display_name(display_name, effort, *, expected_label=None, model_slug=None):
    if not isinstance(display_name, str) or not display_name.strip():
        return False
    tag = _APPROVED_EFFORT_DISPLAY.get(effort)
    if tag is None:
        return False
    cleaned = display_name.strip()
    suffix = " %s" % tag
    if not cleaned.endswith(suffix):
        return False
    base = cleaned[:-len(suffix)].strip()
    if not base:
        return False
    if expected_label is not None:
        if not isinstance(expected_label, str) or not expected_label.strip():
            return False
        if cleaned != expected_label.strip():
            return False
    elif isinstance(model_slug, str) and model_slug:
        low_base = base.lower()
        if model_slug.startswith("gemini-") and "gemini" not in low_base:
            return False
        if model_slug.startswith("claude-") and "claude" not in low_base:
            return False
    return True


def _failure(
    category,
    *,
    outcome=None,
    timed_out=False,
    elapsed_seconds=0.0,
    effective_timeout=None,
    role=None,
    harness=None,
    model=None,
    effort=None,
    executable=None,
    version=None,
    session_id=None,
    finished_reason=None,
):
    cat = category if category in _FAILURE_MESSAGES else "transport_error"
    return {
        "ok": False,
        "category": cat,
        "outcome": outcome or cat,
        "message": _FAILURE_MESSAGES[cat],
        "timed_out": bool(timed_out),
        "transport": "argv",
        "role": role,
        "harness": harness,
        "model": model,
        "effort": effort,
        "executable": executable,
        "version": version,
        "session_id": session_id,
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "effective_timeout_seconds": effective_timeout,
        "agy_finished_reason": finished_reason,
        "text": "",
    }


def _validate_timeout(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        t = float(val)
    except OverflowError:
        return None
    if not math.isfinite(t) or t <= 0.0 or t > _MAX_TIMEOUT_SECONDS:
        return None
    return t


def _validate_flags(flags):
    for key, val in flags.items():
        if key not in _STRICT_FLAGS:
            return "invalid_arguments"
        if val is not _STRICT_FLAGS[key] and val != _STRICT_FLAGS[key]:
            return "policy_violation"
        if isinstance(_STRICT_FLAGS[key], bool) and val is not _STRICT_FLAGS[key]:
            return "policy_violation"
    return None


def _validate_info(info):
    if not isinstance(info, dict):
        return None, "invalid_arguments"
    role = info.get("role")
    if not isinstance(role, str) or not role.strip() or role != role.strip():
        return None, "invalid_route"
    try:
        route = routes.resolve(role)
    except ValueError:
        return None, "invalid_route"
    if route.harness != "agy":
        return None, "unsupported_harness"
    if info.get("harness") != "agy":
        return None, "unsupported_harness"
    if info.get("model") != route.model or info.get("effort") != route.effort:
        return None, "model_mismatch"
    if route.effort not in _APPROVED_EFFORT_DISPLAY:
        return None, "model_mismatch"
    model_label = info.get("model_label")
    if model_label is not None:
        if not isinstance(model_label, str) or not model_label.strip():
            return None, "invalid_arguments"
        if not matches_display_name(model_label, route.effort, model_slug=route.model):
            return None, "model_mismatch"
        model_label = model_label.strip()
    version = info.get("version")
    if not is_supported_version(version):
        return None, "unsupported_version"
    exe = info.get("executable")
    if not isinstance(exe, str) or not exe or "\x00" in exe or not os.path.isabs(exe):
        return None, "invalid_arguments"
    if not os.path.isfile(exe) or not os.access(exe, os.X_OK):
        return None, "missing_binary"
    return {
        "role": role,
        "route": route,
        "model_label": model_label,
        "executable": exe,
        "version": version,
    }, None


def _validate_prompt(prompt):
    if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt:
        return "invalid_arguments"
    try:
        encoded = prompt.encode("utf-8")
    except UnicodeEncodeError:
        return "invalid_arguments"
    if len(encoded) > 120000:
        return "invalid_arguments"
    return None


def _build_child_env(env):
    if env is not None and not isinstance(env, dict):
        return None, None, "invalid_arguments"
    sanitized = E.worker_env(env)
    child = {}
    for key in _ENV_ALLOW:
        val = sanitized.get(key)
        if isinstance(val, str) and val and "\x00" not in val:
            child[key] = val
    child["PATH"] = _FIXED_PATH
    home = child.get("HOME")
    if not home or not os.path.isabs(home) or not os.path.isdir(home):
        return None, None, "invalid_arguments"
    return child, os.path.realpath(home), None


def _host_slurm_budget(unit_timeout):
    job = os.environ.get("SLURM_JOB_ID")
    if not job:
        job = os.environ.get("SLURM_JOBID")
    if not job:
        return unit_timeout, None, None
    if not isinstance(job, str) or not job.isdecimal():
        return None, None, "watchdog_error"
    squeue_env = E.worker_env(
        os.environ,
        extras={"TZ": "UTC", "SLURM_TIME_FORMAT": "%s"},
    )
    res = E.run_tool(
        [_SQUEUE_PATH, "-h", "-j", job, "-o", "%i|%T|%e"],
        squeue_env,
        _SQUEUE_TIMEOUT_SECONDS,
    )
    if res.get("timed_out") or res.get("rc") != 0:
        return None, None, "watchdog_error"
    out = (res.get("stdout") or "").strip()
    if not out or "\n" in out or "\r" in out:
        return None, None, "watchdog_error"
    parts = out.split("|")
    if len(parts) != 3 or parts[0] != job or parts[1] != "RUNNING" or not parts[2].isdecimal():
        return None, None, "watchdog_error"
    end_epoch = int(parts[2])
    remaining = math.floor(end_epoch - time.time() - _SLURM_MARGIN_SECONDS)
    if remaining <= 0:
        return None, None, "watchdog_error"
    budget = min(unit_timeout, float(remaining))
    meta = {
        "slurm_job_id": job,
        "allocation_end_epoch": end_epoch,
        "allocation_margin_seconds": _SLURM_MARGIN_SECONDS,
    }
    return budget, meta, None


def _resolve_supervisor_python(real_cwd):
    py = sys.executable
    if not isinstance(py, str) or not py or any(ch in py for ch in ("\x00", "\n", "\r")):
        return None
    if not os.path.isabs(py):
        return None
    real_py = os.path.realpath(py)
    if not os.path.isabs(real_py) or any(ch in real_py for ch in ("\x00", "\n", "\r")):
        return None
    try:
        st = os.stat(real_py)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or not os.access(real_py, os.X_OK):
        return None
    if stat.S_IMODE(st.st_mode) & 0o002:
        return None
    cwd_prefix = real_cwd.rstrip(os.sep) + os.sep
    if real_py == real_cwd or real_py.startswith(cwd_prefix):
        return None
    return real_py


def _write_private_file(path, payload):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _scaffold_workspace(cwd, real_home):
    if not isinstance(cwd, str) or not cwd or "\x00" in cwd or not os.path.isabs(cwd):
        return None, None, "invalid_workspace"
    try:
        st = os.lstat(cwd)
    except OSError:
        return None, None, "invalid_workspace"
    if not stat.S_ISDIR(st.st_mode):
        return None, None, "invalid_workspace"
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        return None, None, "invalid_workspace"
    if stat.S_IMODE(st.st_mode) & 0o077:
        return None, None, "invalid_workspace"
    real_cwd = os.path.realpath(cwd)
    try:
        proc_cwd = os.path.realpath(os.getcwd())
    except OSError:
        proc_cwd = None
    if real_cwd in (os.sep, real_home, proc_cwd):
        return None, None, "invalid_workspace"
    try:
        if os.listdir(real_cwd):
            return None, None, "invalid_workspace"
    except OSError:
        return None, None, "invalid_workspace"
    real_py = _resolve_supervisor_python(real_cwd)
    if real_py is None:
        return None, None, "invalid_workspace"
    agents_root = os.path.join(real_cwd, ".agents")
    agents_dir = os.path.join(agents_root, "agents")
    agent_path = os.path.join(agents_dir, "%s.md" % STRICT_AGENT_NAME)
    hook_path = os.path.join(agents_root, "zf1-text-hook.py")
    hooks_path = os.path.join(agents_root, "hooks.json")
    cmd_prefix = "%s -B -I %s" % (shlex.quote(real_py), shlex.quote(hook_path))
    hooks_obj = {
        STRICT_AGENT_NAME: {
            "enabled": True,
            "SessionStart": [
                {
                    "type": "command",
                    "command": "%s --event start" % cmd_prefix,
                    "timeout": _HOOK_TIMEOUT_SECONDS,
                }
            ],
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": "%s --event tool" % cmd_prefix,
                            "timeout": _HOOK_TIMEOUT_SECONDS,
                        }
                    ],
                }
            ],
        }
    }
    agent_bytes = _AGENT_MD.encode("utf-8")
    hook_bytes = _HOOK_SCRIPT.encode("utf-8")
    hooks_bytes = (json.dumps(hooks_obj, indent=2) + "\n").encode("utf-8")
    try:
        os.mkdir(agents_root, 0o700)
        os.mkdir(agents_dir, 0o700)
        _write_private_file(agent_path, agent_bytes)
        _write_private_file(hook_path, hook_bytes)
        _write_private_file(hooks_path, hooks_bytes)
    except OSError:
        return None, None, "invalid_workspace"
    expected_files = {
        ".agents/agents/%s.md" % STRICT_AGENT_NAME: agent_bytes,
        ".agents/zf1-text-hook.py": hook_bytes,
        ".agents/hooks.json": hooks_bytes,
    }
    return real_cwd, expected_files, None


def _verify_workspace_untouched(real_cwd, expected_files):
    expected_dirs = frozenset((".agents", ".agents/agents"))
    seen_dirs = set()
    seen_files = set()
    try:
        for dirpath, dirnames, filenames in os.walk(real_cwd, followlinks=False):
            for name in dirnames:
                full = os.path.join(dirpath, name)
                st = os.lstat(full)
                if not stat.S_ISDIR(st.st_mode):
                    return False
                rel = os.path.relpath(full, real_cwd).replace(os.sep, "/")
                seen_dirs.add(rel)
            for name in filenames:
                full = os.path.join(dirpath, name)
                st = os.lstat(full)
                if not stat.S_ISREG(st.st_mode):
                    return False
                rel = os.path.relpath(full, real_cwd).replace(os.sep, "/")
                seen_files.add(rel)
                expected = expected_files.get(rel)
                if expected is None:
                    return False
                with open(full, "rb") as fh:
                    if fh.read() != expected:
                        return False
    except OSError:
        return False
    return seen_dirs == expected_dirs and seen_files == set(expected_files.keys())


def _build_argv(exe, route, real_cwd, prompt):
    settings = dict(_FIXED_SETTINGS)
    settings["permissions"] = {"allow": [], "deny": list(_STRICT_DENY_PERMISSIONS)}
    settings["trustedWorkspaces"] = [real_cwd]
    argv = [
        exe,
        "--settings",
        json.dumps(settings, separators=(",", ":")),
        "--add-dir",
        real_cwd,
        "--model",
        route.model,
        "--effort",
        route.effort,
    ]
    argv.extend(_FIXED_TAIL_ARGS)
    argv.append(prompt)
    if not argv or argv[0] != exe:
        return None
    if any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
        return None
    return argv


def _clean_reason(val):
    if isinstance(val, str) and _REASON_RE.fullmatch(val):
        return val
    return None


def _error_text_for_classification(last_result, stderr):
    parts = []
    if isinstance(last_result, dict):
        err = last_result.get("error")
        if isinstance(err, str):
            parts.append(err)
        elif isinstance(err, dict):
            for key in ("code", "type", "message", "reason"):
                val = err.get(key)
                if isinstance(val, str):
                    parts.append(val)
        reason = last_result.get("finished_reason")
        if isinstance(reason, str):
            parts.append(reason)
    if isinstance(stderr, str) and stderr:
        parts.append(stderr)
    return " ".join(parts)


def _classify_failure(rc, timed_out, events, stderr):
    if timed_out:
        return "supervisor_timeout", "supervisor_timeout", True, None
    last_result = None
    for ev in events:
        if isinstance(ev, dict) and ev.get("event") == "result" and isinstance(ev.get("result"), dict):
            last_result = ev["result"]
    reason = _clean_reason(last_result.get("finished_reason")) if last_result else None
    source = last_result.get("source") if last_result else None
    status = last_result.get("status") if last_result else None
    if reason == "print_timeout":
        return "agy_print_timeout", "agy_print_timeout", True, reason
    diag = _error_text_for_classification(last_result, stderr)
    if reason in _QUOTA_REASONS or (diag and _QUOTA_RE.search(diag)):
        return "quota_exhausted", "quota_exhausted", False, reason
    if reason in _AUTH_REASONS or (diag and _AUTH_RE.search(diag)):
        return "auth_error", "auth_error", False, reason
    if status == "ERROR":
        if reason in _SERVICE_REASONS or source in _SERVICE_SOURCES:
            return "model_service_error", "model_service_error", False, reason
        return "cli_error_unattributed", "agy_reported_error_origin_unverified", False, reason
    if rc == 127 and isinstance(stderr, str) and "command not found" in stderr.lower():
        return "missing_binary", "supervisor_launch_error", False, reason
    if rc != 0:
        return "cli_error", "agy_process_error", False, reason
    if last_result is not None and status != "SUCCESS":
        return "cli_error_unattributed", "agy_reported_error_origin_unverified", False, reason
    return "malformed_output", "malformed_output", False, reason


def _parse_json_lines_best_effort(stdout):
    events = []
    for line in (stdout or "").splitlines():
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def _extract_text_from_payload(obj):
    if isinstance(obj, str):
        return obj
    if not isinstance(obj, dict):
        return None
    for key in ("response", "final_response", "text", "output", "content"):
        val = obj.get(key)
        if isinstance(val, str):
            return val
        if key == "content" and isinstance(val, list):
            chunks = []
            for block in val:
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    chunks.append(block["text"])
            if chunks:
                return "".join(chunks)
    nested = obj.get("planner_response")
    if isinstance(nested, dict):
        return _extract_text_from_payload(nested)
    return None


def _parse_and_validate_stream(stdout, route):
    raw_lines = (stdout or "").splitlines()
    if not raw_lines:
        return None, None, "malformed_output"
    events = []
    for line in raw_lines:
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            return None, None, "malformed_output"
        if not isinstance(obj, dict) or not isinstance(obj.get("event"), str):
            return None, None, "malformed_output"
        events.append(obj)
    result_indices = [idx for idx, ev in enumerate(events) if ev.get("event") == "result"]
    if len(result_indices) != 1:
        if result_indices:
            return None, events, "malformed_output"
        return None, events, "malformed_output"
    res_idx = result_indices[0]
    res_ev = events[res_idx].get("result")
    if not isinstance(res_ev, dict):
        return None, events, "malformed_output"
    if res_ev.get("status") != "SUCCESS":
        return None, events, "_non_success_result"
    if res_idx != len(events) - 1:
        return None, events, "malformed_output"
    init_ev = events[0]
    if init_ev.get("event") != "init" or not isinstance(init_ev.get("init"), dict):
        return None, events, "malformed_output"
    cid = init_ev.get("conversation_id")
    if not is_canonical_uuid(cid):
        return None, events, "bad_session"
    init_data = init_ev["init"]
    init_model = init_data.get("model")
    if not isinstance(init_model, str) or not init_model.strip():
        return None, events, "missing_evidence"
    if init_model != route.model:
        return None, events, "model_mismatch"
    init_agent = init_data.get("agent")
    if init_agent != STRICT_AGENT_NAME:
        return None, events, "policy_violation"
    perm_mode = init_data.get("permission_mode")
    if perm_mode != STRICT_PERMISSION_MODE:
        return None, events, "policy_violation"
    if init_data.get("effort") is not None and init_data.get("effort") != route.effort:
        return None, events, "model_mismatch"
    if "use_g1_credits" in init_data and init_data["use_g1_credits"] is not False:
        return None, events, "policy_violation"
    if "disable_slash_commands" in init_data and init_data["disable_slash_commands"] is not True:
        return None, events, "policy_violation"
    step_texts = {}
    delta_chunks = []
    msg_chunks = []
    for idx, ev in enumerate(events):
        ev_type = ev["event"]
        if idx > 0 and ev_type == "init":
            return None, events, "malformed_output"
        ev_cid = ev.get("conversation_id")
        if ev_cid is not None and ev_cid != cid:
            return None, events, "bad_session"
        ev_sid = ev.get("session_id")
        if ev_sid is not None and ev_sid != cid:
            return None, events, "bad_session"
        if ev_type in _FORBIDDEN_EVENTS:
            return None, events, "policy_violation"
        if ev_type == "step_update":
            su = ev.get("step_update")
            if not isinstance(su, dict):
                return None, events, "malformed_output"
            step_type = su.get("step_type")
            if step_type in _FORBIDDEN_STEP_TYPES or su.get("tool_name") or su.get("tool_calls"):
                return None, events, "policy_violation"
            if step_type in _RESPONSE_STEP_TYPES:
                if isinstance(su.get("delta"), str):
                    delta_chunks.append(su["delta"])
                else:
                    extracted = _extract_text_from_payload(su)
                    if isinstance(extracted, str):
                        step_key = su.get("step_index", su.get("index", su.get("id", "_default")))
                        step_texts[step_key] = extracted
        elif ev_type in ("assistant", "message", "response", "text"):
            if ev.get("role") in (None, "assistant"):
                extracted = _extract_text_from_payload(ev)
                if extracted is None and isinstance(ev.get(ev_type), dict):
                    extracted = _extract_text_from_payload(ev[ev_type])
                if isinstance(extracted, str):
                    msg_chunks.append(extracted)
    if res_ev.get("error"):
        return None, events, "_non_success_result"
    turns = res_ev.get("num_turns")
    if isinstance(turns, bool) or not isinstance(turns, int) or turns != 1:
        return None, events, "bad_session"
    if res_ev.get("conversation_id") is not None and res_ev.get("conversation_id") != cid:
        return None, events, "bad_session"
    if res_ev.get("session_id") is not None and res_ev.get("session_id") != cid:
        return None, events, "bad_session"
    if res_ev.get("model") is not None and res_ev.get("model") != init_model:
        return None, events, "model_mismatch"
    if res_ev.get("effort") is not None and res_ev.get("effort") != route.effort:
        return None, events, "model_mismatch"
    if res_ev.get("agent") is not None and res_ev.get("agent") != STRICT_AGENT_NAME:
        return None, events, "policy_violation"
    if res_ev.get("permission_mode") is not None and res_ev.get("permission_mode") != STRICT_PERMISSION_MODE:
        return None, events, "policy_violation"
    if (
        res_ev.get("tool_calls")
        or res_ev.get("tool_steps")
        or ("used_tools" in res_ev and res_ev["used_tools"] is not False)
        or ("used_subagents" in res_ev and res_ev["used_subagents"] is not False)
    ):
        return None, events, "policy_violation"
    result_text = _extract_text_from_payload(res_ev)
    if isinstance(result_text, str) and result_text.strip():
        final_text = result_text
    elif step_texts:
        final_text = "".join(step_texts.values())
    elif delta_chunks:
        final_text = "".join(delta_chunks)
    elif msg_chunks:
        final_text = "".join(msg_chunks)
    else:
        final_text = ""
    if not isinstance(final_text, str) or not final_text.strip():
        return None, events, "empty_output"
    return {
        "conversation_id": cid,
        "init_model": init_model,
        "agent": init_agent,
        "permission_mode": perm_mode,
        "num_turns": turns,
        "tool_steps": 0,
        "text": final_text,
    }, events, None


def _claim_session_id(real_home, cid):
    key = (real_home, cid)
    with _SEEN_SESSIONS_LOCK:
        if key in _SEEN_SESSIONS:
            return False
        _SEEN_SESSIONS.add(key)
        return True


def _protobuf_fields(data):
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ValueError("expected protobuf bytes")
    buf = bytes(data)
    length = len(buf)

    def varint(pos):
        value = 0
        for shift in range(0, 70, 7):
            if pos >= length:
                raise ValueError("truncated protobuf varint")
            byte = buf[pos]
            pos += 1
            value |= (byte & 0x7F) << shift
            if byte < 0x80:
                return value, pos
        raise ValueError("invalid protobuf varint")

    pos = 0
    while pos < length:
        key, pos = varint(pos)
        field_num = key >> 3
        wire = key & 7
        if field_num <= 0:
            raise ValueError("invalid protobuf field number")
        if wire == 0:
            value, pos = varint(pos)
        elif wire == 1:
            end = pos + 8
            if end > length:
                raise ValueError("truncated 64-bit protobuf field")
            value, pos = buf[pos:end], end
        elif wire == 2:
            size, pos = varint(pos)
            end = pos + size
            if end > length:
                raise ValueError("truncated length-delimited protobuf field")
            value, pos = buf[pos:end], end
        elif wire == 5:
            end = pos + 4
            if end > length:
                raise ValueError("truncated 32-bit protobuf field")
            value, pos = buf[pos:end], end
        else:
            raise ValueError("unknown protobuf wire format")
        yield field_num, value


def _decode_proto_str(mapping, field_num):
    val = mapping.get(field_num)
    if not isinstance(val, bytes):
        return ""
    return val.decode("utf-8")


def _read_gen_metadata(real_home, cid):
    if not is_canonical_uuid(cid):
        return None, "bad_session"
    conv_dir = os.path.join(real_home, ".gemini", "antigravity-cli", "conversations")
    db_path = os.path.join(conv_dir, "%s.db" % cid)
    if os.path.dirname(db_path) != conv_dir:
        return None, "bad_session"
    try:
        st = os.lstat(db_path)
    except OSError:
        return None, "missing_evidence"
    if not stat.S_ISREG(st.st_mode):
        return None, "missing_evidence"
    conn = None
    try:
        uri = Path(db_path).as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        rows = []
        for (blob,) in conn.execute("SELECT data FROM gen_metadata ORDER BY idx"):
            # Field numbers verified against AGY 1.5.18 gen_metadata schema.
            row_fields = {}
            gen_error = False
            for field_num, val in _protobuf_fields(blob):
                row_fields[field_num] = val
                if field_num == 5 and bool(val):
                    gen_error = True
            model_blob = row_fields.get(1)
            planner_blob = row_fields.get(3)
            if not isinstance(model_blob, bytes) or not isinstance(planner_blob, bytes):
                return None, "missing_evidence"
            model_fields = dict(_protobuf_fields(model_blob))
            planner_fields = dict(_protobuf_fields(planner_blob))
            rows.append({
                "planner_model": _decode_proto_str(planner_fields, 28),
                "response_model": _decode_proto_str(model_fields, 19),
                "display_name": _decode_proto_str(model_fields, 21),
                "generation_error": gen_error,
            })
        return rows, None
    except (OSError, sqlite3.Error, ValueError, UnicodeDecodeError):
        return None, "missing_evidence"
    finally:
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass


def _verify_generation_evidence(rows, route, model_label):
    if not rows:
        return None, "missing_evidence"
    allowed_response_models = expected_response_models(route.model, route.effort)
    for item in rows:
        if item["generation_error"]:
            return None, "cli_error_unattributed"
        planner_model = item["planner_model"]
        response_model = item["response_model"]
        display_name = item["display_name"]
        if not (planner_model.strip() and response_model.strip() and display_name.strip()):
            return None, "missing_evidence"
        if planner_model != route.model:
            return None, "model_mismatch"
        if response_model not in allowed_response_models:
            return None, "model_mismatch"
        if not matches_display_name(
            display_name,
            route.effort,
            expected_label=model_label,
            model_slug=route.model,
        ):
            return None, "model_mismatch"
    if len(rows) != 1:
        return None, "bad_session"
    return rows[0], None


def invoke_text(info, prompt, *, cwd, env, timeout, **flags):
    """Execute one strict text-only agy invocation with same-session identity proof."""
    flag_err = _validate_flags(flags)
    if flag_err is not None:
        return _failure(flag_err)
    validated, info_err = _validate_info(info)
    if info_err is not None:
        return _failure(
            info_err,
            role=info.get("role") if isinstance(info, dict) and isinstance(info.get("role"), str) else None,
            harness=info.get("harness") if isinstance(info, dict) and isinstance(info.get("harness"), str) else None,
        )
    role = validated["role"]
    route = validated["route"]
    exe = validated["executable"]
    version = validated["version"]
    model_label = validated["model_label"]
    common = {
        "role": role,
        "harness": route.harness,
        "model": route.model,
        "effort": route.effort,
        "executable": exe,
        "version": version,
    }
    prompt_err = _validate_prompt(prompt)
    if prompt_err is not None:
        return _failure(prompt_err, **common)
    unit_timeout = _validate_timeout(timeout)
    if unit_timeout is None:
        return _failure("invalid_timeout", **common)
    child_env, real_home, env_err = _build_child_env(env)
    if env_err is not None:
        return _failure(env_err, **common)
    effective_timeout, slurm_meta, slurm_err = _host_slurm_budget(unit_timeout)
    if slurm_err is not None:
        return _failure(slurm_err, **common)
    real_cwd, expected_files, ws_err = _scaffold_workspace(cwd, real_home)
    if ws_err is not None:
        return _failure(ws_err, effective_timeout=effective_timeout, **common)
    argv = _build_argv(exe, route, real_cwd, prompt)
    if argv is None:
        return _failure("invalid_arguments", effective_timeout=effective_timeout, **common)
    if slurm_meta is not None:
        available = math.floor(
            slurm_meta["allocation_end_epoch"] - time.time() - slurm_meta["allocation_margin_seconds"]
        )
        effective_timeout = min(effective_timeout, float(available))
        if effective_timeout <= 0.0:
            return _failure("watchdog_error", effective_timeout=0.0, **common)
    t0 = time.monotonic()
    run_res = E.run_tool(argv, child_env, effective_timeout, cwd=real_cwd)
    elapsed = round(time.monotonic() - t0, 3)
    if run_res.get("timed_out") or run_res.get("rc") != 0:
        best_events = _parse_json_lines_best_effort(run_res.get("stdout", ""))
        cat, out_label, is_to, reason = _classify_failure(
            run_res.get("rc"),
            bool(run_res.get("timed_out")),
            best_events,
            run_res.get("stderr", ""),
        )
        return _failure(
            cat,
            outcome=out_label,
            timed_out=is_to,
            elapsed_seconds=elapsed,
            effective_timeout=effective_timeout,
            finished_reason=reason,
            **common,
        )
    stream, raw_events, stream_err = _parse_and_validate_stream(run_res.get("stdout", ""), route)
    if stream_err == "_non_success_result":
        cat, out_label, is_to, reason = _classify_failure(
            0, False, raw_events or [], run_res.get("stderr", "")
        )
        return _failure(
            cat,
            outcome=out_label,
            timed_out=is_to,
            elapsed_seconds=elapsed,
            effective_timeout=effective_timeout,
            finished_reason=reason,
            **common,
        )
    if stream_err is not None:
        return _failure(
            stream_err,
            elapsed_seconds=elapsed,
            effective_timeout=effective_timeout,
            **common,
        )
    cid = stream["conversation_id"]
    if not _claim_session_id(real_home, cid):
        return _failure(
            "bad_session",
            elapsed_seconds=elapsed,
            effective_timeout=effective_timeout,
            session_id=cid,
            **common,
        )
    if not _verify_workspace_untouched(real_cwd, expected_files):
        return _failure(
            "policy_violation",
            elapsed_seconds=elapsed,
            effective_timeout=effective_timeout,
            session_id=cid,
            **common,
        )
    gen_rows, db_err = _read_gen_metadata(real_home, cid)
    if db_err is not None:
        return _failure(
            db_err,
            elapsed_seconds=elapsed,
            effective_timeout=effective_timeout,
            session_id=cid,
            **common,
        )
    gen, gen_err = _verify_generation_evidence(gen_rows, route, model_label)
    if gen_err is not None:
        return _failure(
            gen_err,
            outcome="generation_error" if gen_err == "cli_error_unattributed" else gen_err,
            elapsed_seconds=elapsed,
            effective_timeout=effective_timeout,
            session_id=cid,
            **common,
        )
    return {
        "ok": True,
        "category": None,
        "outcome": "success",
        "timed_out": False,
        "transport": "argv",
        "role": role,
        "harness": route.harness,
        "model": route.model,
        "effort": route.effort,
        "model_label": model_label if model_label is not None else gen["display_name"],
        "executable": exe,
        "version": version,
        "session_id": cid,
        "conversation_id": cid,
        "agent": stream["agent"],
        "permission_mode": stream["permission_mode"],
        "observed_init_model": stream["init_model"],
        "observed_planner_model": gen["planner_model"],
        "observed_response_model": gen["response_model"],
        "observed_display_name": gen["display_name"],
        "num_turns": stream["num_turns"],
        "tool_steps": stream["tool_steps"],
        "used_tools": False,
        "used_subagents": False,
        "used_alternate": False,
        "disable_slash_commands": True,
        "use_g1_credits": False,
        "elapsed_seconds": elapsed,
        "effective_timeout_seconds": effective_timeout,
        "text": stream["text"],
    }
