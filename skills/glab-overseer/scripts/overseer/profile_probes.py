"""Profiled preflight and transport probe helpers.

Uses `route_preflight.inspect_agy(role)` as the sole model/account metadata
source and persists sanitized per-role/command state under a private profile
namespace separate from legacy `survey.json` and `models.json`.

Strict tool-free `probe-transport` execution depends on a reusable strict
generic route invocation helper to be supplied by the next scoped unit
(`STRICT_ROUTE_INVOKER` or explicit `invoker` argument). Until that helper is
configured, `probe-transport` fails closed after preflight verification.
"""
import hashlib
import math
import os
import re
import sys
import tempfile

from . import env as E, paths, profile, route_preflight, store

PREFLIGHT_TIMEOUT = 30
TRANSPORT_TIMEOUT = 60
TRANSPORT_VERDICT = "OK"
TRANSPORT_CHALLENGE_PROMPT = (
    "Synthetic transport verification only. Do not use any tools or subagents. "
    "Reply with the exact single token: OK"
)

# Documented dependency hook for the strict generic route invocation helper.
# Expected callable contract:
#   invoker(
#       preflight, prompt, *, cwd, env, timeout,
#       transport="argv", text_only=True, allow_tools=False,
#       allow_subagents=False, disable_slash_commands=True,
#       use_g1_credits=False, allow_alternate=False,
#   ) -> dict
# Expected dict keys on success:
#   ok=True, session_id=<non-empty str>, text=<str matching TRANSPORT_VERDICT>,
#   and optional verified metadata (model, effort, num_turns=1, used_tools=False,
#   used_subagents=False, used_alternate=False, disable_slash_commands=True,
#   use_g1_credits=False).
STRICT_ROUTE_INVOKER = None

FAILURE_MESSAGES = {
    "role_required": "an explicit agy --role is required under a routing profile",
    "legacy_option_rejected": "legacy --host is not allowed under a routing profile",
    "invalid_arguments": "invalid command arguments for active routing profile",
    "invalid_route": "unknown or invalid routing role",
    "unsupported_harness": "selected role does not use the agy harness",
    "missing_binary": "agy executable not found",
    "invalid_timeout": "invalid preflight or probe timeout",
    "timeout": "route preflight or transport probe timed out",
    "cli_error": "agy command failed",
    "malformed_output": "malformed output from agy",
    "model_not_found": "requested model not found in agy catalog",
    "model_mismatch": "selected model, label, or effort mismatch",
    "quota_missing": "selected model quota information is missing",
    "quota_exhausted": "selected model quota is exhausted",
    "unexpected_turns": "zero-turn preflight unexpectedly consumed model turns",
    "transport_helper_unavailable": "strict tool-free route invocation helper is not configured",
    "transport_error": "agy transport probe failed",
    "bad_session": "agy transport probe returned an invalid session",
    "empty_output": "agy transport probe returned empty output",
    "wrong_verdict": "agy transport probe returned an unexpected verdict",
    "policy_violation": "agy transport probe violated strict text-only policy",
}

_SAFE_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _active_profile():
    active = profile.active_profile()
    if not isinstance(active, str) or not active.strip():
        raise ValueError("no active routing profile")
    return active.strip()


def _slug(value, fallback):
    if isinstance(value, str):
        s = value.strip()
        if s and _SAFE_SLUG.match(s) and ".." not in s:
            return s
        if s:
            return "_invalid_" + hashlib.sha256(s.encode("utf-8", "replace")).hexdigest()[:12]
    return fallback


def clean_text(value, limit=200):
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit]


def _clean_role(role):
    if not isinstance(role, str):
        return None
    s = role.strip()
    return s if s else None


def _normalize_category(category, default="transport_error"):
    if isinstance(category, str) and category in FAILURE_MESSAGES:
        return category
    return default


def _validate_timeout(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        t = float(val)
    except OverflowError:
        return None
    if not math.isfinite(t) or t <= 0.0 or t > 2_000_000:
        return None
    return t


def state_path(root, profile_name, role, command):
    return os.path.join(
        paths.state_dir(root),
        "profiles",
        _slug(profile_name, "_profile"),
        "probes",
        _slug(role, "_missing"),
        "%s.json" % _slug(command, "_command"),
    )


def read_state(root, profile_name, role, command):
    try:
        data = store.read_json(state_path(root, profile_name, role, command), None)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _ensure_private_dirs(root, path):
    base_dir = paths.ensure_state_dir(root)
    target_dir = os.path.dirname(path)
    rel = os.path.relpath(target_dir, base_dir)
    cur = base_dir
    for part in rel.split(os.sep):
        if not part or part == ".":
            continue
        cur = os.path.join(cur, part)
        os.makedirs(cur, mode=0o700, exist_ok=True)
        try:
            os.chmod(cur, 0o700)
        except OSError:
            pass


def _write_state(root, active, role, command, record):
    path = state_path(root, active, role, command)
    _ensure_private_dirs(root, path)
    store.write_json_atomic(path, record)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    store.append_event(
        root,
        "profile-probe",
        profile=active,
        command=command,
        role=record["role"],
        status=record["status"],
        verified=record["verified"],
        category=record["category"],
    )
    return path


def _fail(root, active, role, command, category):
    cat = _normalize_category(category)
    msg = FAILURE_MESSAGES[cat]
    role_val = _clean_role(role)
    record = {
        "profile": active,
        "command": command,
        "role": clean_text(role_val, 128) if role_val is not None else None,
        "status": "failed",
        "verified": False,
        "category": cat,
        "message": msg,
        "time": store.utc_now(),
    }
    _write_state(root, active, role_val, command, record)
    sys.stderr.write("error: %s: %s\n" % (cat, msg))
    return 1, record


def _extract_allowance(info):
    selected = info.get("selected_quota_group")
    for g in info.get("quota_groups") or ():
        if isinstance(g, dict) and g.get("name") == selected:
            buckets = g.get("buckets")
            if isinstance(buckets, dict):
                out = {}
                for win in ("weekly", "5h"):
                    b = buckets.get(win)
                    if isinstance(b, dict):
                        frac = b.get("remaining_fraction")
                        pct = round(frac * 100.0, 1) if isinstance(frac, (int, float)) else None
                        out[win] = {
                            "remaining_fraction": frac,
                            "remaining_percent": pct,
                            "reset_time": b.get("reset_time"),
                        }
                return out
    return {}


def _format_allowance(allowance):
    parts = []
    for win in ("weekly", "5h"):
        entry = allowance.get(win) if isinstance(allowance, dict) else None
        if isinstance(entry, dict) and entry.get("remaining_percent") is not None:
            parts.append("%s=%.1f%% (reset %s)" % (
                win, entry["remaining_percent"], clean_text(entry.get("reset_time") or "unknown")))
    return ", ".join(parts) if parts else "unavailable"


def _inspect(role, base, timeout):
    t = _validate_timeout(timeout)
    if t is None:
        return None, "invalid_timeout"
    try:
        return route_preflight.inspect_agy(role, base=base, timeout=t), None
    except route_preflight.PreflightError as e:
        return None, _normalize_category(e.category, default="cli_error")
    except TimeoutError:
        return None, "timeout"
    except OSError:
        return None, "cli_error"


def _preflight_record(active, command, info, extra=None):
    rec = {
        "profile": active,
        "command": command,
        "role": info["role"],
        "status": "ok",
        "verified": True,
        "category": None,
        "time": store.utc_now(),
        "harness": info["harness"],
        "model": info["model"],
        "model_label": info["model_label"],
        "effort": info["effort"],
        "executable": info["executable"],
        "version": info["version"],
        "selected_quota_group": info["selected_quota_group"],
        "allowance": _extract_allowance(info),
    }
    if extra:
        rec.update(extra)
    return rec


def record_invalid_arguments(root, command, role):
    active = _active_profile()
    rc, _ = _fail(root, active, role, command, "invalid_arguments")
    return rc


def run_models(root, role, *, host=None, base=None, timeout=PREFLIGHT_TIMEOUT):
    active = _active_profile()
    if host is not None:
        rc, _ = _fail(root, active, role, "models", "legacy_option_rejected")
        return rc
    role_val = _clean_role(role)
    if role_val is None:
        rc, _ = _fail(root, active, None, "models", "role_required")
        return rc
    info, err_cat = _inspect(role_val, base, timeout)
    if err_cat is not None:
        rc, _ = _fail(root, active, role_val, "models", err_cat)
        return rc
    rec = _preflight_record(active, "models", info)
    _write_state(root, active, role_val, "models", rec)
    print("profile: %s" % clean_text(active))
    print("role: %s" % clean_text(rec["role"]))
    print("harness: %s" % clean_text(rec["harness"]))
    print("model: %s (%s, effort=%s)" % (
        clean_text(rec["model"]), clean_text(rec["model_label"]), clean_text(rec["effort"])))
    print("quota_group: %s" % clean_text(rec["selected_quota_group"]))
    print("allowance: %s" % _format_allowance(rec["allowance"]))
    return 0


def run_auth_probe(root, role, *, base=None, timeout=PREFLIGHT_TIMEOUT):
    active = _active_profile()
    role_val = _clean_role(role)
    if role_val is None:
        return _fail(root, active, None, "auth_probe", "role_required")
    info, err_cat = _inspect(role_val, base, timeout)
    if err_cat is not None:
        return _fail(root, active, role_val, "auth_probe", err_cat)
    rec = _preflight_record(active, "auth_probe", info, extra={"mode": "zero_turn_preflight"})
    _write_state(root, active, role_val, "auth_probe", rec)
    return 0, rec


def _validate_transport_result(info, res):
    if not isinstance(res, dict):
        return "malformed_output"
    if res.get("timed_out") is True:
        return "timeout"
    if res.get("ok") is not True:
        return _normalize_category(res.get("category"), default="transport_error")
    session_id = res.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return "bad_session"
    if res.get("model") is not None and res.get("model") != info["model"]:
        return "model_mismatch"
    if res.get("effort") is not None and res.get("effort") != info["effort"]:
        return "model_mismatch"
    turns = res.get("num_turns")
    if turns is not None and (isinstance(turns, bool) or not isinstance(turns, int) or turns != 1):
        return "bad_session"
    if (res.get("used_tools") or res.get("used_subagents")
            or res.get("used_alternate") or res.get("tool_calls")):
        return "policy_violation"
    if res.get("disable_slash_commands") is not None and res.get("disable_slash_commands") is not True:
        return "policy_violation"
    if res.get("use_g1_credits") is not None and res.get("use_g1_credits") is not False:
        return "policy_violation"
    text = res.get("text")
    if not isinstance(text, str) or not text.strip():
        return "empty_output"
    if text.strip() != TRANSPORT_VERDICT:
        return "wrong_verdict"
    return None


def run_probe_transport(
    root,
    role,
    *,
    base=None,
    preflight_timeout=PREFLIGHT_TIMEOUT,
    transport_timeout=TRANSPORT_TIMEOUT,
    invoker=None,
):
    active = _active_profile()
    role_val = _clean_role(role)
    if role_val is None:
        rc, _ = _fail(root, active, None, "probe_transport", "role_required")
        return rc
    info, err_cat = _inspect(role_val, base, preflight_timeout)
    if err_cat is not None:
        rc, _ = _fail(root, active, role_val, "probe_transport", err_cat)
        return rc
    t_timeout = _validate_timeout(transport_timeout)
    if t_timeout is None:
        rc, _ = _fail(root, active, role_val, "probe_transport", "invalid_timeout")
        return rc
    helper = STRICT_ROUTE_INVOKER if invoker is None else invoker
    if helper is None or not callable(helper):
        rc, _ = _fail(root, active, role_val, "probe_transport", "transport_helper_unavailable")
        return rc
    try:
        with tempfile.TemporaryDirectory(prefix="ovr-probe-") as cwd:
            res = helper(
                dict(info),
                TRANSPORT_CHALLENGE_PROMPT,
                cwd=cwd,
                env=E.worker_env(base),
                timeout=t_timeout,
                transport="argv",
                text_only=True,
                allow_tools=False,
                allow_subagents=False,
                disable_slash_commands=True,
                use_g1_credits=False,
                allow_alternate=False,
            )
    except route_preflight.PreflightError as e:
        rc, _ = _fail(root, active, role_val, "probe_transport", e.category)
        return rc
    except TimeoutError:
        rc, _ = _fail(root, active, role_val, "probe_transport", "timeout")
        return rc
    except Exception:
        rc, _ = _fail(root, active, role_val, "probe_transport", "transport_error")
        return rc
    bad_cat = _validate_transport_result(info, res)
    if bad_cat is not None:
        rc, _ = _fail(root, active, role_val, "probe_transport", bad_cat)
        return rc
    capabilities = {
        "argv_prompt": True,
        "text_only": True,
        "no_tools": True,
        "no_subagents": True,
        "disable_slash_commands": True,
        "use_g1_credits_false": True,
        "single_turn_verdict": True,
    }
    rec = _preflight_record(active, "probe_transport", info, extra={"capabilities": capabilities})
    _write_state(root, active, role_val, "probe_transport", rec)
    print("profile: %s" % clean_text(active))
    print("role: %s" % clean_text(rec["role"]))
    print("model: %s (effort=%s)" % (clean_text(rec["model"]), clean_text(rec["effort"])))
    print("transport: verified (argv_prompt, text_only, no_tools, no_subagents, disable_slash_commands, useG1Credits=false)")
    return 0
