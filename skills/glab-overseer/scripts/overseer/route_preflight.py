"""Preflight checks for approved agy routes without consuming model turns."""
import contextlib
import contextvars
import json
import math
import os
import shutil
import stat
import tempfile

from . import env as E, routes

__all__ = (
    "PreflightError",
    "forbidden_boundaries",
    "inspect_agy",
    "make_neutral_child",
    "neutral_scratch_dir",
    "sanitize_provider_env",
    "verify_neutral_dir",
)

_NEUTRAL_TMP_BASES = ("/tmp",)
_FORBIDDEN_BOUNDARIES = contextvars.ContextVar("route_preflight_forbidden", default=())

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


@contextlib.contextmanager
def forbidden_boundaries(*paths):
    cur = _FORBIDDEN_BOUNDARIES.get()
    merged = cur + tuple(p for p in paths if isinstance(p, str) and p)
    token = _FORBIDDEN_BOUNDARIES.set(merged)
    try:
        yield
    finally:
        _FORBIDDEN_BOUNDARIES.reset(token)


def _effective_forbidden(forbidden=()):
    extra = (forbidden,) if isinstance(forbidden, str) else tuple(forbidden or ())
    return tuple(p for p in (_FORBIDDEN_BOUNDARIES.get() + extra) if isinstance(p, str) and p)


def _is_same_or_within(path, boundary):
    p = os.path.realpath(path)
    b = os.path.realpath(boundary)
    try:
        return os.path.commonpath([p, b]) == b
    except ValueError:
        return False


def _has_git_ancestor(path):
    cur = os.path.realpath(path)
    while True:
        if os.path.lexists(os.path.join(cur, ".git")):
            return True
        if (os.path.isfile(os.path.join(cur, "HEAD"))
                and os.path.isdir(os.path.join(cur, "objects"))
                and os.path.isdir(os.path.join(cur, "refs"))):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def verify_neutral_dir(path, *, forbidden=(), require_empty=True):
    if not isinstance(path, str) or not path or not os.path.isabs(path) or os.path.islink(path):
        raise PreflightError("containment_error", "invalid neutral scratch directory")
    try:
        st = os.lstat(path)
    except OSError:
        raise PreflightError("containment_error", "neutral scratch directory unavailable") from None
    uid = os.getuid()
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700:
        raise PreflightError("containment_error", "neutral scratch directory ownership or permissions invalid")
    real = os.path.realpath(path)
    if real != path:
        try:
            rst = os.lstat(real)
        except OSError:
            raise PreflightError("containment_error", "neutral scratch directory unavailable") from None
        if not stat.S_ISDIR(rst.st_mode) or rst.st_uid != uid or stat.S_IMODE(rst.st_mode) != 0o700:
            raise PreflightError("containment_error", "neutral scratch directory ownership or permissions invalid")
    if require_empty:
        try:
            if os.listdir(real):
                raise PreflightError("containment_error", "neutral scratch directory must be empty")
        except OSError:
            raise PreflightError("containment_error", "unable to inspect neutral scratch directory") from None
    if _has_git_ancestor(real):
        raise PreflightError("containment_error", "neutral scratch directory is inside a git repository")
    for bound in _effective_forbidden(forbidden):
        if _is_same_or_within(real, bound) or _is_same_or_within(bound, real):
            raise PreflightError("containment_error", "neutral scratch directory overlaps forbidden boundary")
    return real


def _select_neutral_base(forbidden=()):
    bounds = _effective_forbidden(forbidden)
    for base in _NEUTRAL_TMP_BASES:
        real_base = os.path.realpath(base)
        if not os.path.isdir(real_base) or not os.access(real_base, os.W_OK | os.X_OK):
            continue
        if _has_git_ancestor(real_base):
            continue
        if any(_is_same_or_within(real_base, b) for b in bounds):
            continue
        return real_base
    raise PreflightError("containment_error", "no neutral temporary parent directory available")


def _rmtree_safe(path):
    if not os.path.lexists(path):
        return
    try:
        shutil.rmtree(path)
    except OSError:
        for cur, dirs, files in os.walk(path, topdown=True, followlinks=False):
            try:
                os.chmod(cur, 0o700)
            except OSError:
                pass
            for name in dirs:
                p = os.path.join(cur, name)
                if not os.path.islink(p):
                    try:
                        os.chmod(p, 0o700)
                    except OSError:
                        pass
            for name in files:
                p = os.path.join(cur, name)
                if not os.path.islink(p):
                    try:
                        os.chmod(p, 0o600)
                    except OSError:
                        pass
        shutil.rmtree(path, ignore_errors=True)


@contextlib.contextmanager
def neutral_scratch_dir(prefix="zf1-agy-", *, forbidden=()):
    base = _select_neutral_base(forbidden)
    try:
        d = tempfile.mkdtemp(prefix=prefix, dir=base)
    except OSError:
        raise PreflightError("containment_error", "failed to create neutral scratch directory") from None
    try:
        os.chmod(d, 0o700)
        real_d = verify_neutral_dir(d, forbidden=forbidden, require_empty=True)
        yield real_d
    finally:
        _rmtree_safe(d)


def make_neutral_child(parent, name, *, forbidden=()):
    real_parent = verify_neutral_dir(parent, forbidden=forbidden, require_empty=False)
    if not isinstance(name, str) or not name or "/" in name or "\\" in name or name in (".", ".."):
        raise PreflightError("containment_error", "invalid neutral scratch child name")
    child = os.path.join(real_parent, name)
    if os.path.lexists(child):
        raise PreflightError("containment_error", "neutral scratch child already exists")
    try:
        os.mkdir(child, 0o700)
        os.chmod(child, 0o700)
    except OSError:
        raise PreflightError("containment_error", "failed to create neutral scratch child") from None
    return verify_neutral_dir(child, forbidden=forbidden, require_empty=True)


def sanitize_provider_env(env, *, forbidden=()):
    out = dict(env)
    bounds = _effective_forbidden(forbidden)
    for key in ("TMPDIR", "TEMP", "TMP"):
        val = out.get(key)
        if val is None:
            continue
        if not isinstance(val, str) or not val or not os.path.isabs(val):
            out.pop(key, None)
            continue
        rval = os.path.realpath(val)
        if (not os.path.isdir(rval) or _has_git_ancestor(rval)
                or any(_is_same_or_within(rval, b) or _is_same_or_within(b, rval) for b in bounds)):
            out.pop(key, None)
    return out


def _run(exe, args, env, timeout, cwd):
    res = E.run_tool([exe, *args], env, timeout, cwd=cwd)
    if res["timed_out"]:
        raise PreflightError("timeout", "agy command timed out")
    if res["rc"] != 0:
        raise PreflightError("cli_error", "agy command exited nonzero")
    return res["stdout"]


def _builtin(exe, route, name, env, timeout, cwd):
    argv = [
        "--model", route.model, "--effort", route.effort, "--settings", _SETTINGS,
        "--output-format", "json", "--print", f"/{name}",
    ]
    raw = _run(exe, argv, env, timeout, cwd)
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


def inspect_agy(role, *, base=None, timeout=30, cwd=None, forbidden=()):
    timeout = _timeout(timeout)
    try:
        route = routes.resolve(role)
    except ValueError:
        raise PreflightError("invalid_route", "unknown or invalid role") from None
    if route.harness != "agy":
        raise PreflightError("unsupported_harness", "role does not use agy harness")
    env = sanitize_provider_env(E.worker_env(base), forbidden=forbidden)
    exe = E.resolve_exe("agy", env.get("PATH", ""))
    if exe is None:
        raise PreflightError("missing_binary", "agy executable not found")

    def _inspect_with_cwd(run_cwd):
        version = next((ln.strip() for ln in _run(exe, ["--version"], env, timeout, run_cwd).splitlines() if ln.strip()), "")
        if not version:
            raise PreflightError("malformed_output", "empty agy version output")
        lines = [ln.split("\t") for ln in _run(exe, ["models"], env, timeout, run_cwd).splitlines() if ln.strip()]
        if not lines or any(len(p) < 2 or not p[0].strip() or not p[1].strip() for p in lines):
            raise PreflightError("malformed_output", "malformed agy models catalog")
        matches = [p for p in lines if p[0] == route.model]
        if not matches:
            raise PreflightError("model_not_found", "requested model not in agy catalog")
        if len(matches) != 1:
            raise PreflightError("malformed_output", "duplicate requested model in agy catalog")
        catalog_label = matches[0][1].strip()
        mdata = _builtin(exe, route, "model", env, timeout, run_cwd)
        if not all(_text(mdata.get(k)) for k in ("id", "label", "effort")) or not isinstance(mdata.get("is_default"), bool):
            raise PreflightError("malformed_output", "malformed agy /model data")
        if mdata["id"] != route.model or mdata["effort"] != route.effort or mdata["label"].strip() != catalog_label:
            raise PreflightError("model_mismatch", "selected model, label, or effort mismatch")
        selected_group, groups = _parse_groups(_builtin(exe, route, "usage", env, timeout, run_cwd), catalog_label)
        return {
            "role": role, "harness": route.harness, "model": mdata["id"], "model_label": mdata["label"],
            "effort": mdata["effort"], "executable": exe, "version": version,
            "selected_quota_group": selected_group, "quota_groups": groups,
        }

    if cwd is None:
        with neutral_scratch_dir(prefix="zf1-agy-preflight-", forbidden=forbidden) as run_cwd:
            return _inspect_with_cwd(run_cwd)
    run_cwd = verify_neutral_dir(cwd, forbidden=forbidden, require_empty=True)
    return _inspect_with_cwd(run_cwd)
