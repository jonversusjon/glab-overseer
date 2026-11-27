"""Preflight checks for approved agy routes without consuming model turns."""
import json
import math

from . import env as E, routes

__all__ = ("PreflightError", "inspect_agy")

_SETTINGS = '{"disableSlashCommands":false,"useG1Credits":false}'
_GROUP_PREFIX = "Models within this group:"
_WINDOWS = ("weekly", "5h")


class PreflightError(ValueError):
    """Labeled, sanitized route preflight error."""

    def __init__(self, category, message):
        self.category = category
        super().__init__(f"{category}: {message}")


def _text(val):
    return isinstance(val, str) and bool(val.strip())


def _fraction(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not (0.0 <= val <= 1.0) or not math.isfinite(val):
        raise PreflightError("malformed_output", "invalid quota remaining_fraction")
    return float(val)


def _timeout(val):
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise PreflightError("invalid_timeout", "invalid preflight timeout")
    try:
        t = float(val)
    except OverflowError:
        raise PreflightError("invalid_timeout", "invalid preflight timeout") from None
    if not math.isfinite(t) or t <= 0.0 or t > 2_000_000:
        raise PreflightError("invalid_timeout", "invalid preflight timeout")
    return t


def _run(exe, args, env, timeout):
    res = E.run_tool([exe, *args], env, timeout)
    if res["timed_out"]:
        raise PreflightError("timeout", "agy command timed out")
    if res["rc"] != 0:
        raise PreflightError("cli_error", "agy command exited nonzero")
    return res["stdout"]


def _builtin(exe, route, name, env, timeout):
    argv = [
        "--model", route.model, "--effort", route.effort, "--settings", _SETTINGS,
        "--output-format", "json", "--print", f"/{name}",
    ]
    raw = _run(exe, argv, env, timeout)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise PreflightError("malformed_output", "invalid json from agy built-in") from None
    if not isinstance(payload, dict) or not isinstance(payload.get("status"), str):
        raise PreflightError("malformed_output", "malformed agy built-in envelope")
    if payload["status"] != "SUCCESS":
        raise PreflightError("cli_error", "agy built-in did not succeed")
    turns = payload.get("num_turns")
    if isinstance(turns, bool) or not isinstance(turns, int):
        raise PreflightError("malformed_output", "invalid num_turns in agy built-in")
    if turns != 0:
        raise PreflightError("unexpected_turns", "agy built-in consumed model turns")
    cmd = payload.get("command")
    if not isinstance(cmd, dict) or cmd.get("name") not in (name, f"/{name}") or not isinstance(cmd.get("data"), dict):
        raise PreflightError("malformed_output", "malformed agy built-in command payload")
    return cmd["data"]


def _parse_groups(data, label):
    target = (label.removesuffix(" (High)") if label.endswith(" (High)") else label.removesuffix(" (Medium)")).strip()
    raw_groups = data.get("groups")
    if not target or not isinstance(raw_groups, list) or not raw_groups:
        raise PreflightError("malformed_output", "missing or malformed quota groups")
    groups, matches = [], []
    for g in raw_groups:
        if not isinstance(g, dict) or not _text(g.get("name")) or not _text(g.get("description")) or not isinstance(g.get("buckets"), list):
            raise PreflightError("malformed_output", "malformed quota group")
        buckets = {}
        for b in g["buckets"]:
            if not isinstance(b, dict) or not all(_text(b.get(k)) for k in ("id", "window", "reset_time")):
                raise PreflightError("malformed_output", "malformed quota bucket")
            frac, win = _fraction(b.get("remaining_fraction")), b["window"]
            if win in _WINDOWS:
                if win in buckets:
                    raise PreflightError("malformed_output", "duplicate quota bucket window")
                buckets[win] = {"id": b["id"], "window": win, "remaining_fraction": frac, "reset_time": b["reset_time"]}
        groups.append({"name": g["name"], "description": g["description"], "buckets": buckets})
        desc = g["description"].strip()
        if desc.startswith(_GROUP_PREFIX):
            members = {m.strip().rstrip(".") for m in desc[len(_GROUP_PREFIX):].split(",") if m.strip().rstrip(".")}
            if target in members:
                matches.append(groups[-1])
    if len(matches) != 1:
        raise PreflightError("quota_missing" if not matches else "malformed_output", "selected model quota group mismatch")
    if any(w not in matches[0]["buckets"] for w in _WINDOWS):
        raise PreflightError("quota_missing", "missing required weekly or 5h quota bucket")
    if any(matches[0]["buckets"][w]["remaining_fraction"] <= 0.0 for w in _WINDOWS):
        raise PreflightError("quota_exhausted", "selected model quota bucket is exhausted")
    return matches[0]["name"], groups


def inspect_agy(role, *, base=None, timeout=30):
    timeout = _timeout(timeout)
    try:
        route = routes.resolve(role)
    except ValueError:
        raise PreflightError("invalid_route", "unknown or invalid role") from None
    if route.harness != "agy":
        raise PreflightError("unsupported_harness", "role does not use agy harness")
    env = E.worker_env(base)
    exe = E.resolve_exe("agy", env.get("PATH", ""))
    if exe is None:
        raise PreflightError("missing_binary", "agy executable not found")
    version = next((ln.strip() for ln in _run(exe, ["--version"], env, timeout).splitlines() if ln.strip()), "")
    if not version:
        raise PreflightError("malformed_output", "empty agy version output")
    lines = [ln.split("\t") for ln in _run(exe, ["models"], env, timeout).splitlines() if ln.strip()]
    if not lines or any(len(p) < 2 or not p[0].strip() or not p[1].strip() for p in lines):
        raise PreflightError("malformed_output", "malformed agy models catalog")
    matches = [p for p in lines if p[0] == route.model]
    if not matches:
        raise PreflightError("model_not_found", "requested model not in agy catalog")
    if len(matches) != 1:
        raise PreflightError("malformed_output", "duplicate requested model in agy catalog")
    catalog_label = matches[0][1].strip()
    mdata = _builtin(exe, route, "model", env, timeout)
    if not all(_text(mdata.get(k)) for k in ("id", "label", "effort")) or not isinstance(mdata.get("is_default"), bool):
        raise PreflightError("malformed_output", "malformed agy /model data")
    if mdata["id"] != route.model or mdata["effort"] != route.effort or mdata["label"].strip() != catalog_label:
        raise PreflightError("model_mismatch", "selected model, label, or effort mismatch")
    selected_group, groups = _parse_groups(_builtin(exe, route, "usage", env, timeout), catalog_label)
    return {
        "role": role, "harness": route.harness, "model": mdata["id"], "model_label": mdata["label"],
        "effort": mdata["effort"], "executable": exe, "version": version,
        "selected_quota_group": selected_group, "quota_groups": groups,
    }
