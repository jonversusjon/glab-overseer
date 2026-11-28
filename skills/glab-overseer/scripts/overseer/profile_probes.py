"""Profiled preflight and transport probe helpers.

Uses `route_preflight.inspect_agy(role)` as the sole model/account metadata
source and persists sanitized per-role/command state under a private profile
namespace separate from legacy `survey.json` and `models.json`.

Strict tool-free `probe-transport` execution uses `profile_transport.invoke_text`
by default (`STRICT_ROUTE_INVOKER` or explicit `invoker` argument).
"""
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile

from . import env as E, paths, profile, profile_transport, route_preflight, store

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
#   and required verified metadata (model, effort, num_turns=1, used_tools=False,
#   used_subagents=False, used_alternate=False, disable_slash_commands=True,
#   use_g1_credits=False).
STRICT_ROUTE_INVOKER = profile_transport.invoke_text

FAILURE_MESSAGES = {
    "role_required": "an explicit agy --role is required under a routing profile",
    "legacy_option_rejected": "legacy --host is not allowed under a routing profile",
    "invalid_arguments": "invalid command arguments for active routing profile",
    "invalid_route": "unknown or invalid routing role",
    "unsupported_harness": "selected role does not use the agy harness",
    "unsupported_version": "unsupported agy CLI version for strict transport",
    "missing_binary": "agy executable not found",
    "invalid_timeout": "invalid preflight or probe timeout",
    "timeout": "route preflight or transport probe timed out",
    "supervisor_timeout": "agy transport timed out under supervisor watchdog",
    "agy_print_timeout": "agy transport reported print_timeout",
    "watchdog_error": "unable to establish safe Slurm allocation watchdog budget",
    "auth_error": "agy authentication or credential error",
    "cli_error": "agy command failed",
    "cli_error_unattributed": "agy reported an error with unverified origin",
    "model_service_error": "model service or provider reported an error",
    "malformed_output": "malformed output from agy",
    "missing_evidence": "missing or unreadable same-session generation evidence",
    "invalid_workspace": "synthetic transport workspace failed safety validation",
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


INVALID_ROLE = "_invalid"
MISSING_ROLE = "_missing"


def _is_known_role(profile_name, role):
    role_val = _clean_role(role)
    return role_val is not None and role_val in profile.PROFILE_ROLES


def _persist_role(profile_name, role, category=None):
    role_val = _clean_role(role)
    if role_val is None:
        return None
    if category == "invalid_route" or not _is_known_role(profile_name, role_val):
        return INVALID_ROLE
    return role_val


def _slug(value, fallback):
    if isinstance(value, str):
        s = value.strip()
        if s and _SAFE_SLUG.match(s) and ".." not in s:
            return s
        if s:
            return INVALID_ROLE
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
    persisted = _persist_role(profile_name, role)
    role_slug = MISSING_ROLE if persisted is None else persisted
    return os.path.join(
        paths.state_dir(root),
        "probes",
        "%s__%s__%s.json" % (
            _slug(profile_name, "_profile"),
            role_slug,
            _slug(command, "_command"),
        ),
    )


def read_state(root, profile_name, role, command):
    try:
        data = store.read_json(state_path(root, profile_name, role, command), None)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _ensure_private_probe_dir(root):
    import stat

    base_dir = paths.ensure_state_dir(root)
    probe_dir = os.path.join(base_dir, "probes")
    try:
        os.mkdir(probe_dir, 0o700)
        return probe_dir
    except FileExistsError:
        pass
    st = os.lstat(probe_dir)
    if not stat.S_ISDIR(st.st_mode):
        raise OSError("probe directory is not a real directory")
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        raise OSError("probe directory has unexpected owner")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise OSError("probe directory permissions are not private")
    return probe_dir


def _write_state_file(root, active, role, command, record):
    path = state_path(root, active, role, command)
    _ensure_private_probe_dir(root)
    store.write_json_atomic(path, record)
    return path


def _invalidate_state(root, active, role, command):
    persisted = _persist_role(active, role)
    path = state_path(root, active, persisted, command)
    if not os.path.exists(path):
        return
    record = {
        "profile": active,
        "command": command,
        "role": persisted,
        "status": "invalidated",
        "verified": False,
        "category": None,
        "message": "prior verification invalidated pending new check",
        "time": store.utc_now(),
    }
    _write_state_file(root, active, persisted, command, record)


def _write_state(root, active, role, command, record):
    path = _write_state_file(root, active, role, command, record)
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
    persisted = _persist_role(active, role, category=cat)
    record = {
        "profile": active,
        "command": command,
        "role": persisted,
        "status": "failed",
        "verified": False,
        "category": cat,
        "message": msg,
        "time": store.utc_now(),
    }
    _write_state(root, active, persisted, command, record)
    sys.stderr.write("error: %s: %s\n" % (cat, msg))
    return 1, record


def _validate_preflight_info(role, info):
    if not isinstance(info, dict) or info.get("role") != role:
        return None, "malformed_output"
    harness = info.get("harness")
    if not isinstance(harness, str) or not harness.strip():
        return None, "malformed_output"
    if harness != "agy":
        return None, "unsupported_harness"
    for key in ("model", "model_label", "effort", "executable", "version", "selected_quota_group"):
        val = info.get(key)
        if not isinstance(val, str) or not val.strip():
            return None, "malformed_output"
    groups = info.get("quota_groups")
    if not isinstance(groups, (list, tuple)):
        return None, "malformed_output"
    selected = info["selected_quota_group"]
    matched = None
    seen = set()
    for g in groups:
        if not isinstance(g, dict):
            return None, "malformed_output"
        gname = g.get("name")
        if not isinstance(gname, str) or not gname.strip() or gname in seen:
            return None, "malformed_output"
        seen.add(gname)
        if gname == selected:
            matched = g
    if matched is None:
        return None, "quota_missing"
    buckets = matched.get("buckets")
    if not isinstance(buckets, dict):
        return None, "malformed_output"
    allowance = {}
    exhausted = False
    for win in ("weekly", "5h"):
        if win not in buckets or buckets[win] is None:
            return None, "quota_missing"
        b = buckets[win]
        if not isinstance(b, dict):
            return None, "malformed_output"
        if "remaining_fraction" not in b or b["remaining_fraction"] is None:
            return None, "quota_missing"
        frac = b["remaining_fraction"]
        if isinstance(frac, bool) or not isinstance(frac, (int, float)):
            return None, "malformed_output"
        if isinstance(frac, int):
            if frac < 0 or frac > 1:
                return None, "malformed_output"
        elif not math.isfinite(frac) or frac < 0.0 or frac > 1.0:
            return None, "malformed_output"
        frac_f = float(frac)
        if not math.isfinite(frac_f) or frac_f < 0.0 or frac_f > 1.0:
            return None, "malformed_output"
        reset_time = b.get("reset_time")
        if not isinstance(reset_time, str) or not reset_time.strip():
            return None, "malformed_output"
        if frac_f == 0.0:
            exhausted = True
            continue
        pct = round(frac_f * 100.0, 1)
        allowance[win] = {
            "remaining_fraction": frac_f,
            "remaining_percent": pct,
            "reset_time": reset_time,
        }
    if exhausted:
        return None, "quota_exhausted"
    return allowance, None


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
        return None, None, "invalid_timeout"
    try:
        info = route_preflight.inspect_agy(role, base=base, timeout=t)
    except route_preflight.PreflightError as e:
        return None, None, _normalize_category(getattr(e, "category", None), default="cli_error")
    except (TimeoutError, subprocess.TimeoutExpired):
        return None, None, "timeout"
    except Exception:
        return None, None, "cli_error"
    allowance, err_cat = _validate_preflight_info(role, info)
    if err_cat is not None:
        return None, None, err_cat
    return info, allowance, None


def _preflight_record(active, command, info, allowance, extra=None):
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
        "allowance": allowance,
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
    if not _is_known_role(active, role_val):
        rc, _ = _fail(root, active, role_val, "models", "invalid_route")
        return rc
    _invalidate_state(root, active, role_val, "models")
    info, allowance, err_cat = _inspect(role_val, base, timeout)
    if err_cat is not None:
        rc, _ = _fail(root, active, role_val, "models", err_cat)
        return rc
    rec = _preflight_record(active, "models", info, allowance)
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
    if not _is_known_role(active, role_val):
        return _fail(root, active, role_val, "auth_probe", "invalid_route")
    _invalidate_state(root, active, role_val, "auth_probe")
    info, allowance, err_cat = _inspect(role_val, base, timeout)
    if err_cat is not None:
        return _fail(root, active, role_val, "auth_probe", err_cat)
    rec = _preflight_record(active, "auth_probe", info, allowance, extra={"mode": "zero_turn_preflight"})
    _write_state(root, active, role_val, "auth_probe", rec)
    return 0, rec


def _make_transport_challenge():
    nonce = secrets.token_hex(8)
    expected = "%s-%s" % (TRANSPORT_VERDICT, nonce)
    prompt = (
        "Synthetic transport verification only. Do not use any tools or subagents. "
        "Reply with the exact single token: %s" % expected
    )
    return expected, prompt


def _validate_transport_result(info, res, *, expected_verdict=None, require_evidence=None):
    if require_evidence is None:
        require_evidence = expected_verdict is not None
    if not isinstance(res, dict):
        return "malformed_output"
    if res.get("timed_out") is True:
        cat = res.get("category")
        if isinstance(cat, str) and cat in FAILURE_MESSAGES:
            return cat
        return "timeout"
    if res.get("ok") is not True:
        return _normalize_category(res.get("category"), default="transport_error")
    session_id = res.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        return "bad_session"
    if require_evidence and not profile_transport.is_canonical_uuid(session_id):
        return "bad_session"
    model = res.get("model")
    if not isinstance(model, str) or not model.strip() or model != info.get("model"):
        return "model_mismatch"
    effort = res.get("effort")
    if not isinstance(effort, str) or not effort.strip() or effort != info.get("effort"):
        return "model_mismatch"
    turns = res.get("num_turns")
    if isinstance(turns, bool) or not isinstance(turns, int) or turns != 1:
        return "bad_session"
    if (res.get("used_tools") is not False
            or res.get("used_subagents") is not False
            or res.get("used_alternate") is not False
            or res.get("tool_calls")):
        return "policy_violation"
    if res.get("disable_slash_commands") is not True:
        return "policy_violation"
    if res.get("use_g1_credits") is not False:
        return "policy_violation"
    if require_evidence or "tool_steps" in res:
        tool_steps = res.get("tool_steps")
        if isinstance(tool_steps, bool) or not isinstance(tool_steps, int) or tool_steps != 0:
            return "policy_violation"
    if require_evidence or "transport" in res:
        if res.get("transport") != "argv":
            return "policy_violation"
    if require_evidence or "role" in res:
        if res.get("role") != info.get("role"):
            return "model_mismatch"
    if require_evidence or "harness" in res:
        if res.get("harness") != info.get("harness") or res.get("harness") != "agy":
            return "unsupported_harness"
    if require_evidence or "executable" in res:
        exe = res.get("executable")
        if not isinstance(exe, str) or not exe.strip() or not os.path.isabs(exe):
            return "missing_evidence"
        if exe != info.get("executable"):
            return "policy_violation"
    if require_evidence or "version" in res:
        ver = res.get("version")
        if not isinstance(ver, str) or not ver.strip():
            return "missing_evidence"
        if ver != info.get("version") or not profile_transport.is_supported_version(ver):
            return "unsupported_version"
    if require_evidence or "agent" in res:
        if res.get("agent") != profile_transport.STRICT_AGENT_NAME:
            return "policy_violation"
    if require_evidence or "permission_mode" in res:
        if res.get("permission_mode") != profile_transport.STRICT_PERMISSION_MODE:
            return "policy_violation"
    if require_evidence:
        init_model = res.get("observed_init_model")
        planner_model = res.get("observed_planner_model")
        response_model = res.get("observed_response_model")
        display_name = res.get("observed_display_name")
        if not all(isinstance(v, str) and v.strip() for v in (init_model, planner_model, response_model, display_name)):
            return "missing_evidence"
        if init_model != info.get("model") or planner_model != info.get("model"):
            return "model_mismatch"
        expected_resp = profile_transport.expected_response_models(info.get("model"), info.get("effort"))
        if response_model not in expected_resp:
            return "model_mismatch"
        if not profile_transport.matches_display_name(
            display_name,
            info.get("effort"),
            expected_label=info.get("model_label"),
            model_slug=info.get("model"),
        ):
            return "model_mismatch"
        elapsed = res.get("elapsed_seconds")
        if isinstance(elapsed, bool) or not isinstance(elapsed, (int, float)) or not math.isfinite(elapsed) or elapsed < 0.0:
            return "missing_evidence"
    text = res.get("text")
    if not isinstance(text, str) or not text.strip():
        return "empty_output"
    target_verdict = TRANSPORT_VERDICT if expected_verdict is None else expected_verdict
    if not isinstance(target_verdict, str) or not target_verdict.strip():
        return "malformed_output"
    if text.strip() != target_verdict:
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
    if not _is_known_role(active, role_val):
        rc, _ = _fail(root, active, role_val, "probe_transport", "invalid_route")
        return rc
    prior_state = read_state(root, active, role_val, "probe_transport")
    prior_session_id = prior_state.get("session_id") if isinstance(prior_state, dict) else None
    if not isinstance(prior_session_id, str) or not prior_session_id.strip():
        prior_session_id = None
    _invalidate_state(root, active, role_val, "probe_transport")
    forbidden = (root,) if isinstance(root, str) and root else ()
    with route_preflight.forbidden_boundaries(*forbidden):
        info, allowance, err_cat = _inspect(role_val, base, preflight_timeout)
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
    worker_env = route_preflight.sanitize_provider_env(E.worker_env(base), forbidden=forbidden)
    expected_verdict, challenge_prompt = _make_transport_challenge()
    err_cat = None
    try:
        with route_preflight.neutral_scratch_dir(prefix="ovr-probe-", forbidden=forbidden) as cwd:
            res = helper(
                dict(info),
                challenge_prompt,
                cwd=cwd,
                env=worker_env,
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
        err_cat = _normalize_category(getattr(e, "category", None), default="transport_error")
    except (TimeoutError, subprocess.TimeoutExpired):
        err_cat = "timeout"
    except Exception:
        err_cat = "transport_error"
    if err_cat is not None:
        rc, _ = _fail(root, active, role_val, "probe_transport", err_cat)
        return rc
    bad_cat = _validate_transport_result(
        info, res, expected_verdict=expected_verdict, require_evidence=True
    )
    if bad_cat is None and prior_session_id is not None and res.get("session_id") == prior_session_id:
        bad_cat = "bad_session"
    if bad_cat is not None:
        rc, _ = _fail(root, active, role_val, "probe_transport", bad_cat)
        return rc
    capabilities = {
        "transport": res["transport"],
        "argv_prompt": True,
        "text_only": True,
        "no_tools": True,
        "no_subagents": True,
        "disable_slash_commands": True,
        "use_g1_credits_false": True,
        "single_turn_verdict": True,
        "nonce_verified": True,
        "agent": res["agent"],
        "permission_mode": res["permission_mode"],
        "executable": res["executable"],
        "version": res["version"],
        "model": res["model"],
        "effort": res["effort"],
    }
    transport_evidence = {
        "transport": res["transport"],
        "role": res["role"],
        "harness": res["harness"],
        "selected_model": res["model"],
        "selected_effort": res["effort"],
        "observed_init_model": res["observed_init_model"],
        "observed_planner_model": res["observed_planner_model"],
        "observed_response_model": res["observed_response_model"],
        "observed_display_name": res["observed_display_name"],
        "session_id": res["session_id"],
        "executable": res["executable"],
        "version": res["version"],
        "agent": res["agent"],
        "permission_mode": res["permission_mode"],
        "num_turns": res["num_turns"],
        "tool_steps": res["tool_steps"],
        "elapsed_seconds": float(res["elapsed_seconds"]),
    }
    rec = _preflight_record(
        active,
        "probe_transport",
        info,
        allowance,
        extra={
            "session_id": res["session_id"],
            "elapsed_seconds": float(res["elapsed_seconds"]),
            "capabilities": capabilities,
            "transport_evidence": transport_evidence,
        },
    )
    _write_state(root, active, role_val, "probe_transport", rec)
    print("profile: %s" % clean_text(active))
    print("role: %s" % clean_text(rec["role"]))
    print("model: %s (effort=%s)" % (clean_text(rec["model"]), clean_text(rec["effort"])))
    print("transport: verified (argv_prompt, text_only, no_tools, no_subagents, disable_slash_commands, useG1Credits=false)")
    return 0
