"""Routing profile context, verified supervisor identity, and binding helpers."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import os
import re
import subprocess

from . import paths, routes

PROFILE_NAME = "zf1-annot"
SUPPORTED_PROFILES = (PROFILE_NAME,)
AUTHOR_ROLES = ("architecture", "feature", "routine-medium", "routine-high")
REVIEW_ROLES = ("review", "audit")
PROFILE_ROLES = (
    "orchestrate",
    "architecture",
    "feature",
    "routine-medium",
    "routine-high",
    "review",
    "audit",
    "reserve",
)
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
BINDING_KEYS = ("profile", "supervisor_commit", "profile_digest", "units")

_ACTIVE_PROFILE = ContextVar("overseer_routing_profile", default=None)
_GIT_ENV_STRIP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_CEILING_DIRECTORIES",
)


def check_profile_name(name):
    if not isinstance(name, str) or name not in SUPPORTED_PROFILES:
        raise ValueError("unsupported routing profile %r (supported: %s)"
                         % (name, ", ".join(SUPPORTED_PROFILES)))
    return name


def state_dirname(name=None):
    if name is None:
        return paths.DEFAULT_STATE_DIRNAME
    return ".overseer-%s" % check_profile_name(name)


def active_profile():
    return _ACTIVE_PROFILE.get()


@contextmanager
def use_profile(name):
    if name is not None:
        check_profile_name(name)
    dirname = state_dirname(name)
    token = _ACTIVE_PROFILE.set(name)
    prev_dirname = paths.STATE_DIRNAME
    paths.STATE_DIRNAME = dirname
    try:
        yield name
    finally:
        paths.STATE_DIRNAME = prev_dirname
        _ACTIVE_PROFILE.reset(token)


def supervisor_dir():
    return os.path.dirname(os.path.realpath(__file__))


def supervisor_commit():
    env = dict((k, v) for k, v in os.environ.items() if k not in _GIT_ENV_STRIP)
    try:
        out = subprocess.run(
            ["git", "-C", supervisor_dir(), "rev-parse", "--verify", "HEAD"],
            capture_output=True, text=True, timeout=15, env=env,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError("cannot determine supervisor git HEAD: %s" % e)
    head = out.stdout.strip()
    if out.returncode != 0 or not COMMIT_RE.fullmatch(head):
        detail = out.stderr.strip() or head or "exit %d" % out.returncode
        raise ValueError("cannot determine supervisor git HEAD: %s" % detail)
    return head


def canonical_roles(name=PROFILE_NAME):
    name = check_profile_name(name)
    resolved = {}
    for role in sorted(PROFILE_ROLES):
        r = routes.resolve(role)
        resolved[role] = {"harness": r.harness, "model": r.model, "effort": r.effort}
    return {
        "profile": name,
        "author_roles": list(AUTHOR_ROLES),
        "review_roles": list(REVIEW_ROLES),
        "roles": resolved,
    }


def profile_digest(name=PROFILE_NAME):
    raw = json.dumps(canonical_roles(name), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def profile_identity(name=None):
    if name is None:
        name = active_profile()
    if name is None:
        return None
    name = check_profile_name(name)
    return {
        "profile": name,
        "supervisor_commit": supervisor_commit(),
        "profile_digest": profile_digest(name),
    }


def valid_author_role(role):
    if not isinstance(role, str) or role not in AUTHOR_ROLES:
        return False
    try:
        routes.resolve(role)
    except ValueError:
        return False
    return True


def valid_review_role(role):
    if not isinstance(role, str) or role not in REVIEW_ROLES:
        return False
    try:
        routes.resolve(role)
    except ValueError:
        return False
    return True


def unit_role_map(units):
    out = {}
    for u in units:
        if isinstance(u, dict) and u.get("kind") == "code" and isinstance(u.get("id"), str):
            out[u["id"]] = {
                "author_role": u.get("author_role"),
                "review_role": u.get("review_role"),
            }
    return out


def build_binding(units, name=None):
    ident = profile_identity(name)
    if ident is None:
        raise ValueError("no active routing profile")
    return {
        "profile": ident["profile"],
        "supervisor_commit": ident["supervisor_commit"],
        "profile_digest": ident["profile_digest"],
        "units": unit_role_map(units),
    }


def binding_errors(binding, units, name=None):
    errors = []
    try:
        ident = profile_identity(name)
    except ValueError as e:
        return [str(e)]
    if ident is None:
        return ["routing_binding is not allowed without an active routing profile"]
    if not isinstance(binding, dict):
        return ["plan: routing_binding must be an object"]
    missing = [k for k in BINDING_KEYS if k not in binding]
    extra = sorted(k for k in binding if k not in BINDING_KEYS)
    if missing:
        errors.append("plan: routing_binding missing key(s) %s" % ", ".join(repr(k) for k in missing))
    if extra:
        errors.append("plan: routing_binding has unknown key(s) %s" % ", ".join(repr(k) for k in extra))
    if "profile" in binding and binding["profile"] != ident["profile"]:
        errors.append("plan: routing_binding.profile %r does not match active profile %r"
                      % (binding["profile"], ident["profile"]))
    if "supervisor_commit" in binding:
        sc = binding["supervisor_commit"]
        if not (isinstance(sc, str) and COMMIT_RE.fullmatch(sc)):
            errors.append("plan: routing_binding.supervisor_commit must be a 40-char lowercase hex SHA")
        elif sc != ident["supervisor_commit"]:
            errors.append("plan: routing_binding.supervisor_commit %s does not match current supervisor HEAD %s"
                          % (sc, ident["supervisor_commit"]))
    if "profile_digest" in binding:
        pd = binding["profile_digest"]
        if not (isinstance(pd, str) and SHA256_RE.fullmatch(pd)):
            errors.append("plan: routing_binding.profile_digest must be 64 lowercase hex digits")
        elif pd != ident["profile_digest"]:
            errors.append("plan: routing_binding.profile_digest %s does not match active profile digest %s"
                          % (pd, ident["profile_digest"]))
    if "units" in binding:
        bunits = binding["units"]
        expected = unit_role_map(units)
        if not isinstance(bunits, dict):
            errors.append("plan: routing_binding.units must be an object")
        elif bunits != expected:
            errors.append("plan: routing_binding.units does not match code unit roles")
    return errors
