"""Profiled preflight and transport probe helpers.

Uses `route_preflight.inspect_agy(role)` as the sole model/account metadata
source and persists sanitized per-role/command state under a private profile
namespace separate from legacy `survey.json` and `models.json`.

Strict tool-free `probe-transport` execution depends on a reusable strict
generic route invocation helper to be supplied by the next scoped unit
(`STRICT_ROUTE_INVOKER` or explicit `invoker` argument). Until that helper is
configured, `probe-transport` fails closed after preflight verification.
"""
import math
import os
import re
import subprocess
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
#   and required verified metadata (model, effort, num_turns=1, used_tools=False,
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


INVALID_ROLE = "_invalid"
MISSING_ROLE = "_missing"
_FALLBACK_ROLES = frozenset((
    "author", "review", "reviewer", "judge", "fix", "fixer",
    "reproduce", "reproducer", "plan", "planner",
))


def _names_from_collection(obj):
    if isinstance(obj, (dict, list, tuple, set, frozenset)):
        names = {k for k in obj if isinstance(k, str) and k.strip()}
        return frozenset(names) if names else None
    return None


def _extract_role_names(obj):
    if isinstance(obj, dict):
        for key in ("roles", "routes", "role_routes"):
            if key in obj:
                names = _names_from_collection(obj[key])
                if names:
                    return names
    else:
        for attr in ("roles", "routes", "role_routes"):
            sub = getattr(obj, attr, None)
            if sub is not None:
                names = _names_from_collection(sub)
                if names:
                    return names
    return None


def _known_roles(profile_name):
    if isinstance(profile_name, str) and profile_name.strip():
        pname = profile_name.strip()
        for fn_name in ("roles_for", "role_names", "known_roles", "roles", "routes", "active_roles"):
            fn = getattr(profile, fn_name, None)
            if callable(fn):
                for call_args in ((pname,), ()):
                    try:
                        res = fn(*call_args)
                    except TypeError:
                        continue
                    except Exception:
                        break
                    names = _names_from_collection(res)
                    if names:
                        return names
                    break
        for fn_name in ("get_profile", "load_profile", "profile_spec", "spec",
                        "current_profile", "active_spec", "active_profile_spec"):
            fn = getattr(profile, fn_name, None)
            if callable(fn):
                for call_args in ((pname,), ()):
                    try:
                        res = fn(*call_args)
                    except TypeError:
                        continue
                    except Exception:
                        break
                    names = _extract_role_names(res)
                    if names:
                        return names
                    break
        for val in vars(profile).values():
            if isinstance(val, dict) and pname in val:
                names = _extract_role_names(val[pname])
                if names:
                    return names
    for mod in (profile, route_preflight):
        for attr in ("ROLES", "KNOWN_ROLES", "VALID_ROLES", "ROLE_NAMES", "ROLE_ROUTES", "ROUTES"):
            names = _names_from_collection(getattr(mod, attr, None))
            if names:
                return names
    return None


def _is_known_role(profile_name, role):
    role_val = _clean_role(role)
    if role_val is None or not _SAFE_SLUG.match(role_val) or ".." in role_val:
        return False
    names = _known_roles(profile_name)
    if names is not None:
        return role_val in names
    pname = profile_name.strip() if isinstance(profile_name, str) and profile_name.strip() else None
    for mod in (profile, route_preflight):
        for fn_name in ("route_for", "resolve_role", "get_route", "role_route", "resolve_route", "lookup_role"):
            fn = getattr(mod, fn_name, None)
            if callable(fn):
                attempts = ((role_val,), (pname, role_val), (role_val, pname)) if pname else ((role_val,),)
                for call_args in attempts:
                    try:
                        res = fn(*call_args)
                    except TypeError:
                        continue
                    except Exception:
                        return False
                    return res is not None
    return role_val in _FALLBACK_ROLES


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
    base_dir = paths.ensure_state_dir(root)
    probe_dir = os.path.join(base_dir, "probes")
    try:
        os.mkdir(probe_dir, 0o700)
    except FileExistsError:
        return probe_dir
    try:
        fd = os.open(probe_dir, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    except OSError:
        pass
    return probe_dir


def _write_state_file(root, active, role, command, record):
    path = state_path(root, active, role, command)
    _ensure_private_probe_dir(root)
    store.write_json_atomic(path, record)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except OSError:
        pass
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
    if not isinstance(info, dict):
        return None, "malformed_output"
    for key in ("role", "harness", "model", "model_label", "effort", "executable", "selected_quota_group"):
        val = info.get(key)
        if not isinstance(val, str) or not val.strip():
            return None, "malformed_output"
    if info["role"] != role:
        return None, "malformed_output"
    if info["harness"] != "agy":
        return None, "unsupported_harness"
    if "version" not in info:
        return None, "malformed_output"
    version = info["version"]
    if version is not None and (not isinstance(version, str) or not version.strip()):
        return None, "malformed_output"
    groups = info.get("quota_groups")
    if not isinstance(groups, (list, tuple)):
        return None, "malformed_output"
    selected = info["selected_quota_group"]
    matches = []
    for g in groups:
        if not isinstance(g, dict):
            return None, "malformed_output"
        gname = g.get("name")
        if not isinstance(gname, str) or not gname.strip():
            return None, "malformed_output"
        if gname == selected:
            matches.append(g)
    if len(matches) > 1:
        return None, "malformed_output"
    if len(matches) == 0:
        return None, "quota_missing"
    buckets = matches[0].get("buckets")
    if not isinstance(buckets, dict):
        return None, "malformed_output"
    allowance = {}
    for win in ("weekly", "5h"):
        if win not in buckets or buckets[win] is None:
            continue
        b = buckets[win]
        if not isinstance(b, dict):
            return None, "malformed_output"
        frac = b.get("remaining_fraction")
        if frac is None:
            frac_f = None
            pct = None
        else:
            if isinstance(frac, bool) or not isinstance(frac, (int, float)):
                return None, "malformed_output"
            frac_f = float(frac)
            if not math.isfinite(frac_f) or frac_f < 0.0 or frac_f > 1.0:
                return None, "malformed_output"
            pct = round(frac_f * 100.0, 1)
        reset_time = b.get("reset_time")
        if reset_time is not None and not isinstance(reset_time, str):
            return None, "malformed_output"
        allowance[win] = {
            "remaining_fraction": frac_f,
            "remaining_percent": pct,
            "reset_time": reset_time,
        }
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
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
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
    if not _is_known_role(active, role_val):
        rc, _ = _fail(root, active, role_val, "probe_transport", "invalid_route")
        return rc
    _invalidate_state(root, active, role_val, "probe_transport")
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
        rc, _ = _fail(root, active, role_val, "probe_transport",
                      _normalize_category(getattr(e, "category", None), default="transport_error"))
        return rc
    except (TimeoutError, subprocess.TimeoutExpired):
        rc, _ = _fail(root, active, role_val, "probe_transport", "timeout")
        return rc
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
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
    rec = _preflight_record(active, "probe_transport", info, allowance, extra={"capabilities": capabilities})
    _write_state(root, active, role_val, "probe_transport", rec)
    print("profile: %s" % clean_text(active))
    print("role: %s" % clean_text(rec["role"]))
    print("model: %s (effort=%s)" % (clean_text(rec["model"]), clean_text(rec["effort"])))
    print("transport: verified (argv_prompt, text_only, no_tools, no_subagents, disable_slash_commands, useG1Credits=false)")
    return 0
