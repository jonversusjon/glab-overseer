"""Profiled bounded review, retry, checkpointing and eligibility checks.

Enforces active routing_binding verification, strict agy preflight and transport,
neutral scratch isolation, author/fixer and prior-review session independence,
per-call sanitized metadata/checkpoint persistence, and independent release eligibility.
"""
import hmac
import json
import math
import os
import re
import subprocess
import time

from . import (
    adapters,
    approval,
    env as E,
    execution as X,
    profile,
    profile_probes,
    profile_transport,
    route_preflight,
    routes,
    store,
    workspace as W,
)

PREFLIGHT_TIMEOUT = 30.0
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]+")


class _CallFailure(Exception):
    def __init__(self, category, outcome=None, reason="", timed_out=False):
        super().__init__(reason or category)
        self.category = _sanitize_code(category, "review_error")
        self.outcome = _sanitize_code(outcome, self.category)
        self.reason = _sanitize_msg(reason) or self.category
        self.timed_out = bool(timed_out)


def _finite_number(val):
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val >= 0


def _sanitize_code(val, default):
    if isinstance(val, str):
        s = val.strip().lower().replace("-", "_").replace(" ", "_")
        s = re.sub(r"[^a-z0-9_]+", "_", s).strip("_")
        if _CODE_RE.fullmatch(s):
            return s
    return default


def _sanitize_observed_str(val, max_len=256):
    if not isinstance(val, str):
        return None
    s = " ".join(_CTRL_RE.sub(" ", val).split()).strip()
    if not s:
        return None
    return s[:max_len]


def _sanitize_msg(val, max_len=240):
    if not isinstance(val, str):
        return ""
    s = " ".join(_CTRL_RE.sub(" ", val).split()).strip()
    return s[:max_len]


def _preflight_error_info(exc):
    cat = _sanitize_code(getattr(exc, "category", None), "preflight_error")
    msg = _sanitize_msg(str(exc)) or cat
    return cat, msg


def _session_in(sid, sids):
    if not isinstance(sid, str) or not sid:
        return False
    sb = sid.encode("utf-8")
    return any(hmac.compare_digest(sb, other.encode("utf-8")) for other in sids)


def is_profiled_plan(plan, rounds=()):
    try:
        if profile.active_profile() is not None:
            return True
    except ValueError:
        return True
    if isinstance(plan, dict) and "routing_binding" in plan:
        return True
    for _, _, rd in (rounds or ()):
        if isinstance(rd, dict) and rd.get("profile"):
            return True
    return False


def profiled_failure_stop_reason(num, rd):
    cp = rd.get("checkpoint") if isinstance(rd, dict) else None
    cat = cp.get("category") if isinstance(cp, dict) else None
    if not cat and isinstance(rd, dict) and isinstance(rd.get("calls"), list) and rd["calls"]:
        last_c = rd["calls"][-1]
        if isinstance(last_c, dict):
            cat = last_c.get("category") or last_c.get("classification")
    cat_s = _sanitize_code(cat, "unknown") if cat else _sanitize_code(
        rd.get("state") if isinstance(rd, dict) else None, "unknown"
    )
    if isinstance(rd, dict) and rd.get("retried"):
        return "profiled review round r%d failed after retry (%s); explicit owner resolution is required" % (num, cat_s)
    return "profiled review round r%d failed (%s); run explicit `review --retry` once or resolve per owner stop" % (num, cat_s)


def needs_profiled_mode(root, plan_id, plan=None, review_mod=None):
    err_cls = review_mod.ReviewError if review_mod is not None else X.ExecutionError
    try:
        active = profile.active_profile()
    except ValueError as e:
        raise err_cls(str(e)) from None
    if active is not None:
        return True
    if plan is None:
        plan = approval.effective_plan(root, plan_id)
    return isinstance(plan, dict) and "routing_binding" in plan


def resolve_profiled_unit(root, plan_id, unit, plan=None, review_mod=None):
    err_cls = review_mod.ReviewError if review_mod is not None else X.ExecutionError
    try:
        active = profile.active_profile()
    except ValueError as e:
        raise err_cls(str(e)) from None
    if plan is None:
        plan = approval.effective_plan(root, plan_id)
    has_binding = isinstance(plan, dict) and "routing_binding" in plan
    if active is None:
        if has_binding:
            raise err_cls("plan has routing_binding but no active routing profile is set")
        return None
    if not isinstance(plan, dict) or not isinstance(plan.get("units"), list):
        raise err_cls("approved effective_plan is malformed")
    if not isinstance(unit, dict) or not isinstance(unit.get("id"), str) or not unit["id"].strip():
        raise err_cls("caller unit must be a valid unit object with an id")
    unit_id = unit["id"]
    matches = [u for u in plan["units"] if isinstance(u, dict) and u.get("id") == unit_id]
    if len(matches) != 1:
        raise err_cls("unit %s is missing or duplicated in approved effective_plan" % unit_id)
    approved_unit = matches[0]
    if unit != approved_unit:
        raise err_cls("caller unit %s does not match approved effective_plan" % unit_id)
    if approved_unit.get("kind") != "code":
        raise err_cls("unit %s is not a code unit" % unit_id)
    errs = profile.binding_errors(plan.get("routing_binding"), plan["units"], active)
    if errs:
        raise err_cls("invalid routing_binding: %s" % "; ".join(errs[:3]))
    try:
        ident = profile.profile_identity(active)
    except ValueError as e:
        raise err_cls(str(e)) from None
    if not isinstance(ident, dict):
        raise err_cls("unable to resolve active profile identity")
    binding = plan["routing_binding"]
    b_units = binding.get("units") if isinstance(binding, dict) else None
    b_entry = b_units.get(unit_id) if isinstance(b_units, dict) else None
    if not isinstance(b_entry, dict):
        raise err_cls("unit %s is missing from routing_binding.units" % unit_id)
    review_role = b_entry.get("review_role")
    author_role = b_entry.get("author_role")
    if review_role != approved_unit.get("review_role") or author_role != approved_unit.get("author_role"):
        raise err_cls("unit %s roles do not match routing_binding" % unit_id)
    if not profile.valid_review_role(review_role):
        raise err_cls("unit %s has invalid review_role %r" % (unit_id, review_role))
    if not profile.valid_author_role(author_role):
        raise err_cls("unit %s has invalid author_role %r" % (unit_id, author_role))
    try:
        route = routes.resolve(review_role)
    except ValueError as e:
        raise err_cls(str(e)) from None
    if route.harness != "agy":
        raise err_cls("review_role %r does not resolve to strict agy harness" % review_role)
    try:
        author_route = routes.resolve(author_role)
    except ValueError as e:
        raise err_cls(str(e)) from None
    if author_route.harness != "agy":
        raise err_cls("author_role %r does not resolve to strict agy harness" % author_role)
    return {
        "plan": plan,
        "unit": approved_unit,
        "identity": ident,
        "review_role": review_role,
        "author_role": author_role,
        "route": route,
        "author_route": author_route,
    }


def _validate_selected(route, sel):
    if not isinstance(sel, dict):
        return "model_mismatch", "selected route metadata is missing"
    if (sel.get("harness") != route.harness
            or sel.get("model") != route.model
            or sel.get("effort") != route.effort):
        return "model_mismatch", "selected model or effort does not match bound route"
    raw_label = sel.get("model_label")
    if (not isinstance(raw_label, str) or _CTRL_RE.search(raw_label)
            or not profile_transport.matches_display_name(raw_label, route.effort, model_slug=route.model)):
        return "model_mismatch", "selected model_label failed verification"
    for field in ("executable", "version", "quota_group"):
        if not _sanitize_observed_str(sel.get(field)):
            return "model_mismatch", "selected %s metadata is missing" % field
    return None, None


def _validate_route_evidence(role, route, req, sel, obs, sid, cid):
    if (not isinstance(req, dict) or req.get("role") != role
            or req.get("harness") != route.harness
            or req.get("model") != route.model
            or req.get("effort") != route.effort):
        return "model_mismatch", "requested route metadata failed verification"
    sel_err, sel_msg = _validate_selected(route, sel)
    if sel_err is not None:
        return sel_err, sel_msg
    if not isinstance(obs, dict):
        return "unverified_identity", "observed metadata is missing"
    for field in ("init_model", "planner_model", "response_model", "display_name"):
        val = obs.get(field)
        if not isinstance(val, str) or not val.strip() or _CTRL_RE.search(val):
            return "unverified_identity", "missing or invalid observed field: %s" % field
    if obs["init_model"] != route.model:
        return "model_mismatch", "observed init_model mismatch"
    if obs["planner_model"] != route.model:
        return "model_mismatch", "observed planner_model mismatch"
    allowed_response = profile_transport.expected_response_models(route.model, route.effort)
    if obs["response_model"] not in allowed_response:
        return "model_mismatch", "observed response_model mismatch"
    if not profile_transport.matches_display_name(
            obs["display_name"], route.effort,
            expected_label=sel["model_label"], model_slug=route.model):
        return "model_mismatch", "observed display_name mismatch"
    if (obs.get("agent") != profile_transport.STRICT_AGENT_NAME
            or obs.get("permission_mode") != profile_transport.STRICT_PERMISSION_MODE
            or obs.get("used_tools") is not False
            or obs.get("used_subagents") is not False
            or obs.get("used_alternate") is not False):
        return "policy_violation", "observed strict tool or agent policy failed verification"
    tool_steps = obs.get("tool_steps")
    if isinstance(tool_steps, bool) or not isinstance(tool_steps, int) or tool_steps != 0:
        return "policy_violation", "observed tool_steps failed verification"
    num_turns = obs.get("num_turns")
    if isinstance(num_turns, bool) or not isinstance(num_turns, int) or num_turns != 1:
        return "bad_session", "observed num_turns failed verification"
    if not isinstance(sid, str) or not profile_transport.is_canonical_uuid(sid):
        return "bad_session", "session_id failed canonical session verification"
    if not isinstance(cid, str) or not profile_transport.is_canonical_uuid(cid):
        return "bad_session", "conversation_id failed canonical session verification"
    if not hmac.compare_digest(sid.encode("utf-8"), cid.encode("utf-8")):
        return "bad_session", "session_id and conversation_id mismatch"
    return None, None


def _resolve_author_binding(root, plan_id, unit_id, ident=None, author_role=None, author_route=None):
    if ident is not None and author_role is not None and author_route is not None:
        return ident, author_role, author_route, None
    try:
        plan = approval.effective_plan(root, plan_id)
    except Exception as e:
        return None, None, None, _sanitize_msg(str(e)) or "unable to load approved effective_plan"
    if not isinstance(plan, dict) or not isinstance(plan.get("units"), list):
        return None, None, None, "approved effective_plan is malformed"
    matches = [u for u in plan["units"] if isinstance(u, dict) and u.get("id") == unit_id]
    if len(matches) != 1:
        return None, None, None, "unit %s is missing or duplicated in approved effective_plan" % unit_id
    try:
        prof = resolve_profiled_unit(root, plan_id, matches[0], plan=plan)
    except (X.ExecutionError, ValueError) as e:
        return None, None, None, str(e)
    if prof is None:
        return None, None, None, "routing profile is not active"
    return prof["identity"], prof["author_role"], prof["author_route"], None


def _validate_author_checkpoint(ps, chk, inv_path, plan_id, unit_id, attempt, inv_kind,
                                ident, author_role, author_route, ok_flag, sid):
    if not isinstance(chk, dict):
        return "missing or invalid checkpoint in profile_state.json for %s invocation in attempt %d" % (inv_kind, attempt)
    if "version" in chk and (isinstance(chk["version"], bool) or chk["version"] != 1):
        return "profile_state.json checkpoint has invalid version in attempt %d" % attempt
    if (chk.get("profile") != ident["profile"]
            or chk.get("plan_id") != plan_id
            or chk.get("unit_id") != unit_id
            or isinstance(chk.get("attempt"), bool) or chk.get("attempt") != attempt
            or chk.get("kind") != inv_kind
            or chk.get("role") != author_role
            or chk.get("harness") != author_route.harness
            or chk.get("model") != author_route.model
            or chk.get("effort") != author_route.effort
            or chk.get("same_route_only") is not True
            or chk.get("fallback_allowed") is not False
            or not _finite_number(chk.get("elapsed_seconds"))
            or not isinstance(chk.get("time"), str) or not chk["time"].strip()):
        return "profile_state.json checkpoint identity mismatch for %s invocation in attempt %d" % (inv_kind, attempt)
    chk_sid = chk.get("session_id")
    if ok_flag:
        if (chk.get("state") != "completed"
                or chk.get("retry_same_route") is not False
                or chk.get("category") is not None
                or chk.get("outcome") != "success"
                or chk.get("reason") is not None):
            return "profile_state.json checkpoint is not in completed state for %s invocation in attempt %d" % (inv_kind, attempt)
        if not isinstance(chk_sid, str) or not hmac.compare_digest(chk_sid.encode("utf-8"), sid.encode("utf-8")):
            return "profile_state.json checkpoint session_id mismatch for %s invocation in attempt %d" % (inv_kind, attempt)
    else:
        if (chk.get("state") != "failed"
                or not isinstance(chk.get("retry_same_route"), bool)
                or chk.get("category") != ps.get("category")
                or chk.get("outcome") != ps.get("outcome")):
            return "profile_state.json checkpoint is not a valid failed checkpoint for %s invocation in attempt %d" % (inv_kind, attempt)
        if sid is None:
            if chk_sid is not None:
                return "profile_state.json checkpoint session_id mismatch for failed %s invocation in attempt %d" % (inv_kind, attempt)
        elif not isinstance(chk_sid, str) or not hmac.compare_digest(chk_sid.encode("utf-8"), sid.encode("utf-8")):
            return "profile_state.json checkpoint session_id mismatch for failed %s invocation in attempt %d" % (inv_kind, attempt)
    import stat

    if not isinstance(inv_path, str) or not inv_path:
        return "missing invocation directory for %s invocation in attempt %d" % (inv_kind, attempt)
    inv_dir = os.path.normpath(inv_path)
    try:
        inv_st = os.lstat(inv_dir)
    except OSError:
        return "missing or inaccessible invocation directory for %s invocation in attempt %d" % (inv_kind, attempt)
    if not stat.S_ISDIR(inv_st.st_mode):
        return "invocation directory must be a regular directory for %s invocation in attempt %d" % (inv_kind, attempt)
    loaded = {}
    for name in ("checkpoint.json", "intent.json", "exit.json"):
        path = os.path.join(inv_dir, name)
        try:
            st = os.lstat(path)
        except OSError:
            return "missing or inaccessible %s for %s invocation in attempt %d" % (name, inv_kind, attempt)
        if stat.S_ISLNK(st.st_mode):
            return "%s must not be a symlink for %s invocation in attempt %d" % (name, inv_kind, attempt)
        if not stat.S_ISREG(st.st_mode):
            return "%s must be a regular file for %s invocation in attempt %d" % (name, inv_kind, attempt)
        data = X._load(path)
        if data is X.BAD or not isinstance(data, dict):
            return "%s is unreadable or invalid for %s invocation in attempt %d" % (name, inv_kind, attempt)
        if name == "checkpoint.json" and data != chk:
            return "checkpoint.json is unreadable or inconsistent with profile_state.json in attempt %d" % attempt
        loaded[name] = data
    intent = loaded["intent.json"]
    if not X._valid_intent(intent, inv_dir) or intent.get("kind") != inv_kind:
        return "intent.json is invalid or mismatched for %s invocation in attempt %d" % (inv_kind, attempt)
    ex = loaded["exit.json"]
    if not X._exit_matches(ex, intent):
        return "exit.json is invalid or does not match intent.json for %s invocation in attempt %d" % (inv_kind, attempt)
    if ok_flag and (type(ex.get("rc")) is not int or ex.get("rc") != 0
                    or ex.get("signal") is not None or ex.get("error") is not None):
        return "exit.json does not confirm clean success for %s invocation in attempt %d" % (inv_kind, attempt)
    return None


def verified_author_sessions(root, plan_id, unit_id, attempt, ident=None, author_role=None, author_route=None):
    """Return (set_of_session_ids, None) or (None, error_reason) from attempt's author/fixer profile_state.json."""
    ident, author_role, author_route, bind_err = _resolve_author_binding(
        root, plan_id, unit_id, ident=ident, author_role=author_role, author_route=author_route,
    )
    if bind_err is not None:
        return None, bind_err
    invs = [i for i in X.iter_invocations(root, plan_id, unit_id)
            if i.get("attempt") == attempt and i.get("kind") in ("author", "fixer")]
    if not invs:
        return None, "no author or fixer invocation found for attempt %d" % attempt
    sessions = set()
    verified_count = 0
    last_idx = len(invs) - 1
    for idx, inv in enumerate(invs):
        inv_kind = inv.get("kind")
        inv_path = inv.get("path")
        if not isinstance(inv_path, str) or not inv_path:
            return None, "author/fixer invocation path is missing"
        ps_path = os.path.join(inv_path, "profile_state.json")
        if os.path.islink(ps_path):
            return None, "profile_state.json must not be a symlink for %s invocation in attempt %d" % (inv_kind, attempt)
        ps = X._load(ps_path)
        if ps is X.BAD or not isinstance(ps, dict):
            return None, "missing or unreadable profile_state.json for %s invocation in attempt %d" % (inv_kind, attempt)
        if "version" in ps and (isinstance(ps["version"], bool) or ps["version"] != 1):
            return None, "profile_state.json has invalid version for %s invocation in attempt %d" % (inv_kind, attempt)
        if (ps.get("profile") != ident["profile"]
                or ps.get("supervisor_commit") != ident["supervisor_commit"]
                or ps.get("profile_digest") != ident["profile_digest"]
                or ps.get("plan_id") != plan_id
                or ps.get("unit_id") != unit_id
                or isinstance(ps.get("attempt"), bool) or ps.get("attempt") != attempt
                or ps.get("kind") != inv_kind
                or ps.get("role") != author_role
                or ps.get("harness") != author_route.harness):
            return None, "profile_state.json identity mismatch for %s invocation in attempt %d" % (inv_kind, attempt)
        req = ps.get("requested")
        if (not isinstance(req, dict) or req.get("role") != author_role
                or req.get("harness") != author_route.harness
                or req.get("model") != author_route.model
                or req.get("effort") != author_route.effort):
            return None, "profile_state.json requested route mismatch for %s invocation in attempt %d" % (inv_kind, attempt)
        ok_flag = ps.get("ok")
        status = ps.get("status")
        if not isinstance(ok_flag, bool) or status not in ("succeeded", "failed"):
            return None, "incomplete %s invocation in attempt %d (ok=%r, status=%r)" % (inv_kind, attempt, ok_flag, status)
        if (ok_flag and status != "succeeded") or (not ok_flag and status != "failed"):
            return None, "inconsistent %s invocation terminal state in attempt %d" % (inv_kind, attempt)
        if not isinstance(ps.get("finished_at"), str) or not ps["finished_at"].strip():
            return None, "incomplete %s invocation missing finished_at in attempt %d" % (inv_kind, attempt)
        if not _finite_number(ps.get("elapsed_seconds")):
            return None, "invalid elapsed_seconds for %s invocation in attempt %d" % (inv_kind, attempt)
        raw_sid = ps.get("session_id")
        raw_cid = ps.get("conversation_id")
        if ok_flag:
            if (ps.get("outcome") != "success"
                    or ps.get("category") is not None
                    or ps.get("error") is not None):
                return None, "succeeded %s invocation in attempt %d has invalid terminal outcome" % (inv_kind, attempt)
            ev_cat, ev_msg = _validate_route_evidence(
                author_role, author_route, req, ps.get("selected"), ps.get("observed"), raw_sid, raw_cid,
            )
            if ev_cat is not None:
                return None, "verified %s invocation in attempt %d failed evidence check (%s): %s" % (inv_kind, attempt, ev_cat, ev_msg)
            cp_err = _validate_author_checkpoint(
                ps, ps.get("checkpoint"), inv_path, plan_id, unit_id, attempt, inv_kind,
                ident, author_role, author_route, True, raw_sid,
            )
            if cp_err is not None:
                return None, cp_err
            sessions.add(raw_sid)
            verified_count += 1
        else:
            if (not isinstance(ps.get("category"), str) or not ps["category"].strip()
                    or not isinstance(ps.get("outcome"), str) or not ps["outcome"].strip()):
                return None, "failed %s invocation in attempt %d has incomplete failure metadata" % (inv_kind, attempt)
            if (raw_sid is None) != (raw_cid is None):
                return None, "failed %s invocation in attempt %d has mismatched session_id and conversation_id" % (inv_kind, attempt)
            sid = None
            cid = None
            if raw_sid is not None:
                sid = _sanitize_observed_str(raw_sid)
                if not sid:
                    return None, "failed %s invocation in attempt %d has invalid session_id" % (inv_kind, attempt)
            if raw_cid is not None:
                cid = _sanitize_observed_str(raw_cid)
                if not cid:
                    return None, "failed %s invocation in attempt %d has invalid conversation_id" % (inv_kind, attempt)
            if sid and cid and not hmac.compare_digest(sid.encode("utf-8"), cid.encode("utf-8")):
                return None, "failed %s invocation in attempt %d has mismatched session_id and conversation_id" % (inv_kind, attempt)
            cp_err = _validate_author_checkpoint(
                ps, ps.get("checkpoint"), inv_path, plan_id, unit_id, attempt, inv_kind,
                ident, author_role, author_route, False, sid,
            )
            if cp_err is not None:
                return None, cp_err
            if sid:
                sessions.add(sid)
            if cid:
                sessions.add(cid)
            if idx == last_idx:
                return None, "latest %s invocation in attempt %d failed (%s); unresolved failure" % (
                    inv_kind, attempt, _sanitize_code(ps.get("category"), "worker_error"),
                )
    if verified_count == 0 or not sessions:
        return None, "no verified author or fixer session found in profile_state.json for attempt %d" % attempt
    return sessions, None


def prior_review_sessions(adir, review_mod, exclude_round=None, exclude_seq=None):
    sessions = set()
    for R, _, rd in review_mod._rounds(adir):
        calls = rd.get("calls") if isinstance(rd, dict) else None
        if not isinstance(calls, list):
            continue
        for c in calls:
            if not isinstance(c, dict):
                continue
            if (exclude_round is not None and exclude_seq is not None
                    and R == exclude_round and c.get("seq") == exclude_seq):
                continue
            for key in ("session_id", "conversation_id"):
                val = _sanitize_observed_str(c.get(key))
                if val:
                    sessions.add(val)
    return sessions


def _selected_snapshot(info):
    if not isinstance(info, dict):
        return None
    return {
        "harness": _sanitize_observed_str(info.get("harness")),
        "model": _sanitize_observed_str(info.get("model")),
        "model_label": _sanitize_observed_str(info.get("model_label")),
        "effort": _sanitize_observed_str(info.get("effort")),
        "executable": _sanitize_observed_str(info.get("executable")),
        "version": _sanitize_observed_str(info.get("version")),
        "quota_group": _sanitize_observed_str(info.get("selected_quota_group")),
    }


def _observed_snapshot(res):
    if not isinstance(res, dict):
        return None
    return {
        "init_model": _sanitize_observed_str(res.get("observed_init_model")),
        "planner_model": _sanitize_observed_str(res.get("observed_planner_model")),
        "response_model": _sanitize_observed_str(res.get("observed_response_model")),
        "display_name": _sanitize_observed_str(res.get("observed_display_name")),
        "agent": _sanitize_observed_str(res.get("agent")),
        "permission_mode": _sanitize_observed_str(res.get("permission_mode")),
        "num_turns": res.get("num_turns") if isinstance(res.get("num_turns"), int) and not isinstance(res.get("num_turns"), bool) else None,
        "tool_steps": res.get("tool_steps") if isinstance(res.get("tool_steps"), int) and not isinstance(res.get("tool_steps"), bool) else None,
        "used_tools": res.get("used_tools") if isinstance(res.get("used_tools"), bool) else None,
        "used_subagents": res.get("used_subagents") if isinstance(res.get("used_subagents"), bool) else None,
        "used_alternate": res.get("used_alternate") if isinstance(res.get("used_alternate"), bool) else None,
    }


def _parse_review_json(text):
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    try:
        obj = json.loads(stripped)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    obj = adapters.extract_json(stripped)
    return obj if isinstance(obj, dict) else None


def _check_retry_round_matches(rd, ident, review_role, route, review_mod):
    if (rd.get("profile") != ident["profile"]
            or rd.get("supervisor_commit") != ident["supervisor_commit"]
            or rd.get("profile_digest") != ident["profile_digest"]
            or rd.get("review_role") != review_role
            or rd.get("role") != review_role
            or rd.get("harness") != route.harness
            or rd.get("model") != route.model
            or rd.get("effort") != route.effort
            or rd.get("same_family_fallback") is not False):
        raise review_mod.ReviewError(
            "round r%s does not match the bound profile tuple (%s, %s, %s, %s)"
            % (rd.get("round"), ident["profile"], review_role, route.model, route.effort)
        )
    req = rd.get("requested")
    if (not isinstance(req, dict)
            or req.get("role") != review_role or req.get("harness") != route.harness
            or req.get("model") != route.model or req.get("effort") != route.effort):
        raise review_mod.ReviewError("round r%s requested tuple mismatch" % rd.get("round"))


def _make_checkpoint(plan_id, unit_id, attempt, round_num, cand, ident, review_role, route, requested, call, purpose, retried):
    return {
        "kind": "review_failure",
        "plan_id": plan_id,
        "unit_id": unit_id,
        "attempt": attempt,
        "round": round_num,
        "call_seq": call["seq"],
        "purpose": purpose,
        "candidate": cand,
        "profile": ident["profile"],
        "role": review_role,
        "harness": route.harness,
        "requested": dict(requested),
        "selected": call.get("selected"),
        "observed": call.get("observed"),
        "elapsed_seconds": call.get("elapsed_seconds"),
        "category": call.get("category"),
        "outcome": call.get("outcome"),
        "reason": call.get("reason"),
        "retried": bool(retried),
        "retry_allowed": not bool(retried),
        "next_action": "review --retry" if not retried else "owner_stop",
        "time": store.utc_now(),
    }


def _profile_call(root, plan_id, unit_id, attempt, adir, rdir, round_num, cand, wt,
                  ident, review_role, route, requested, purpose, retried, task, timeout, review_mod):
    seq = review_mod._next_call_dir(rdir)
    cdir = os.path.join(rdir, "c%d" % seq)
    os.mkdir(cdir)
    call = {
        "seq": seq,
        "purpose": purpose,
        "profile": ident["profile"],
        "role": review_role,
        "review_role": review_role,
        "harness": route.harness,
        "family": route.harness,
        "model": route.model,
        "effort": route.effort,
        "dir": "c%d" % seq,
        "state": "started",
        "ok": False,
        "classification": None,
        "category": None,
        "outcome": None,
        "session_id": None,
        "conversation_id": None,
        "reason": None,
        "timed_out": False,
        "elapsed_seconds": None,
        "effective_timeout_seconds": None,
        "requested": dict(requested),
        "selected": None,
        "observed": None,
        "started_at": store.utc_now(),
        "finished_at": None,
    }
    review_mod._update_round(root, rdir, lambda r: r["calls"].append(dict(call)))
    t0 = time.monotonic()
    review_obj = None
    try:
        real_root = os.path.realpath(root)
        real_wt = os.path.realpath(wt)
        forbidden = (real_root, real_wt)
        preflight_timeout = min(PREFLIGHT_TIMEOUT, timeout)
        with route_preflight.neutral_scratch_dir(prefix="zf1-agy-review-", forbidden=forbidden) as scratch_parent:
            preflight_cwd = route_preflight.make_neutral_child(scratch_parent, "preflight", forbidden=forbidden)
            model_cwd = route_preflight.make_neutral_child(scratch_parent, "model", forbidden=forbidden)
            try:
                info = route_preflight.inspect_agy(
                    review_role, base=None, timeout=preflight_timeout,
                    cwd=preflight_cwd, forbidden=forbidden,
                )
            except route_preflight.PreflightError as e:
                cat, msg = _preflight_error_info(e)
                raise _CallFailure(cat, cat, msg, timed_out=(cat == "timeout"))
            except (TimeoutError, subprocess.TimeoutExpired):
                raise _CallFailure("timeout", "timeout", "preflight timed out", timed_out=True)
            except Exception as e:
                raise _CallFailure("cli_error", "cli_error", _sanitize_msg(str(e)) or "preflight failed")
            if isinstance(info, dict):
                call["selected"] = _selected_snapshot(info)
            if (not isinstance(info, dict) or info.get("role") != review_role
                    or info.get("harness") != route.harness
                    or info.get("model") != route.model
                    or info.get("effort") != route.effort):
                raise _CallFailure("model_mismatch", "model_mismatch", "preflight route mismatch")
            try:
                allowance, err_cat = profile_probes._validate_preflight_info(review_role, info)
            except Exception:
                raise _CallFailure("malformed_output", "malformed_output", "preflight validation error")
            if err_cat is not None:
                ec = _sanitize_code(err_cat, "quota_error")
                raise _CallFailure(ec, ec, "preflight quota or model validation failed (%s)" % ec)
            if not isinstance(allowance, dict) or not allowance:
                raise _CallFailure("quota_unavailable", "quota_unavailable", "preflight returned no usable quota allowance")
            sel_cat, sel_msg = _validate_selected(route, call["selected"])
            if sel_cat is not None:
                raise _CallFailure(sel_cat, sel_cat, sel_msg)
            route_preflight.verify_neutral_dir(model_cwd, forbidden=forbidden, require_empty=True)
            worker_env = route_preflight.sanitize_provider_env(E.worker_env(), forbidden=forbidden)
            try:
                res = profile_transport.invoke_text(
                    info, task, cwd=model_cwd, env=worker_env, timeout=timeout,
                )
            except route_preflight.PreflightError as e:
                cat, msg = _preflight_error_info(e)
                raise _CallFailure(cat, cat, msg, timed_out=(cat == "timeout"))
            except (TimeoutError, subprocess.TimeoutExpired):
                raise _CallFailure("timeout", "timeout", "provider invocation timed out", timed_out=True)
            except Exception as e:
                raise _CallFailure("transport_error", "transport_error", "provider invocation failed: %s" % _sanitize_msg(str(e)))
        raw_sid = None
        raw_cid = None
        if isinstance(res, dict):
            raw_sid = res.get("session_id")
            raw_cid = res.get("conversation_id")
            sid = _sanitize_observed_str(raw_sid)
            cid = _sanitize_observed_str(raw_cid)
            if sid:
                call["session_id"] = sid
            if cid:
                call["conversation_id"] = cid
            elif sid and raw_cid is None:
                call["conversation_id"] = sid
            if _finite_number(res.get("elapsed_seconds")):
                call["elapsed_seconds"] = float(res["elapsed_seconds"])
            if _finite_number(res.get("effective_timeout_seconds")):
                call["effective_timeout_seconds"] = float(res["effective_timeout_seconds"])
            elif _finite_number(res.get("effective_timeout")):
                call["effective_timeout_seconds"] = float(res["effective_timeout"])
            if isinstance(res.get("timed_out"), bool):
                call["timed_out"] = res["timed_out"]
            call["observed"] = _observed_snapshot(res)
        if not isinstance(res, dict) or res.get("ok") is not True:
            cat = _sanitize_code(res.get("category") if isinstance(res, dict) else None, "transport_error")
            out = _sanitize_code(res.get("outcome") if isinstance(res, dict) else None, cat)
            reason_raw = res.get("finished_reason") if isinstance(res, dict) and isinstance(res.get("finished_reason"), str) else out
            raise _CallFailure(
                cat, out, "transport failed (%s): %s" % (out, _sanitize_msg(reason_raw)),
                timed_out=bool(isinstance(res, dict) and res.get("timed_out") is True) or cat == "timeout",
            )
        if (res.get("role") != review_role or res.get("harness") != route.harness
                or res.get("model") != route.model or res.get("effort") != route.effort):
            raise _CallFailure("model_mismatch", "model_mismatch", "transport result failed route identity checks")
        if (res.get("outcome") != "success" or res.get("timed_out") is not False
                or res.get("used_tools") is not False or res.get("used_subagents") is not False
                or res.get("used_alternate") is not False):
            raise _CallFailure("policy_violation", "policy_violation", "transport result failed policy checks")
        if not isinstance(raw_sid, str) or not profile_transport.is_canonical_uuid(raw_sid):
            raise _CallFailure("bad_session", "bad_session", "transport returned invalid session_id")
        if raw_cid is not None and (
                not isinstance(raw_cid, str) or not profile_transport.is_canonical_uuid(raw_cid)
                or not hmac.compare_digest(raw_sid.encode("utf-8"), raw_cid.encode("utf-8"))):
            raise _CallFailure("bad_session", "bad_session", "transport returned mismatched conversation_id")
        ev_cat, ev_msg = _validate_route_evidence(
            review_role, route, call["requested"], call["selected"], call["observed"],
            call["session_id"], call["conversation_id"],
        )
        if ev_cat is not None:
            raise _CallFailure(ev_cat, ev_cat, ev_msg)
        author_sids, auth_err = verified_author_sessions(root, plan_id, unit_id, attempt)
        if auth_err is not None:
            raise _CallFailure("missing_author_evidence", "missing_author_evidence", auth_err)
        if _session_in(call["session_id"], author_sids):
            raise _CallFailure("session_collision", "session_collision", "reviewer session id equals an author or fixer session id")
        prior_sids = prior_review_sessions(adir, review_mod, exclude_round=round_num, exclude_seq=seq)
        if _session_in(call["session_id"], prior_sids):
            raise _CallFailure("session_collision", "session_collision", "reviewer session id repeats an earlier review session")
        text = res.get("text")
        if not isinstance(text, str) or not text.strip():
            raise _CallFailure("empty_response", "empty_response", "empty reviewer response text")
        parsed = _parse_review_json(text)
        if parsed is None:
            raise _CallFailure("invalid_json", "invalid_json", "reviewer output is not a valid JSON object")
        review_obj, errs = review_mod.validate_review(parsed)
        if review_obj is None:
            raise _CallFailure("malformed_output", "malformed_output", _sanitize_msg("; ".join(errs[:5])) or "invalid review payload")
        call.update(state="ok", ok=True, classification="OK", category=None, outcome="success", reason=None)
    except _CallFailure as e:
        call.update(state="failed", ok=False, classification=e.category, category=e.category, outcome=e.outcome, reason=e.reason)
        if e.timed_out:
            call["timed_out"] = True
    except route_preflight.PreflightError as e:
        cat, msg = _preflight_error_info(e)
        call.update(state="failed", ok=False, classification=cat, category=cat, outcome=cat, reason=msg)
        if cat == "timeout":
            call["timed_out"] = True
    except (TimeoutError, subprocess.TimeoutExpired):
        call.update(state="failed", ok=False, classification="timeout", category="timeout", outcome="timeout",
                    reason="reviewer call timed out", timed_out=True)
    except Exception as e:
        call.update(state="failed", ok=False, classification="review_error", category="review_error",
                    outcome="review_error", reason=_sanitize_msg(str(e)) or "unexpected review failure")
    if not _finite_number(call.get("elapsed_seconds")):
        call["elapsed_seconds"] = round(max(0.0, time.monotonic() - t0), 6)
    call["finished_at"] = store.utc_now()
    cp_path = os.path.join(rdir, "checkpoint.json")
    if call["state"] == "ok":
        store.write_json_atomic(os.path.join(rdir, "review.json"), review_obj)
        try:
            os.unlink(cp_path)
        except FileNotFoundError:
            pass
        store.write_json_atomic(os.path.join(cdir, "parsed.json"), {"call": call, "review": review_obj})
        rd = review_mod._update_round(
            root, rdir, lambda r: (r["calls"].__setitem__(-1, call), r.update(state="complete", verdict=review_obj["verdict"], checkpoint=None)),
        )
    else:
        checkpoint = _make_checkpoint(
            plan_id, unit_id, attempt, round_num, cand, ident, review_role, route, requested, call, purpose, retried,
        )
        store.write_json_atomic(cp_path, checkpoint)
        store.write_json_atomic(os.path.join(cdir, "parsed.json"), {"call": call, "checkpoint": checkpoint, "review": None})
        rd = review_mod._update_round(
            root, rdir, lambda r: (r["calls"].__setitem__(-1, call), r.update(state="failed", verdict=None, checkpoint=checkpoint)),
        )
    return rd, call, review_obj


def run_profiled_review(root, plan_id, unit, retry=False, timeout=900.0, max_chars=150000, review_mod=None):
    if not _finite_number(timeout) or float(timeout) <= 0:
        raise review_mod.ReviewError("review timeout must be a positive finite number")
    timeout = float(timeout)
    with store.ProjectLock(root, "review"):
        prof = resolve_profiled_unit(root, plan_id, unit, review_mod=review_mod)
        if prof is None:
            raise review_mod.ReviewError("no active routing profile")
        plan = prof["plan"]
        approved_unit = prof["unit"]
        ident = prof["identity"]
        review_role = prof["review_role"]
        route = prof["route"]
        j, n, adir, wt = review_mod._current(root, plan_id, approved_unit)
        cand = j["candidate"]
        _, auth_err = verified_author_sessions(
            root, plan_id, approved_unit["id"], n,
            ident=ident, author_role=prof["author_role"], author_route=prof["author_route"],
        )
        if auth_err is not None:
            raise review_mod.ReviewError(auth_err)
        rounds = review_mod._rounds(adir)
        for _, rdir0, rd0 in rounds:
            if not os.path.exists(os.path.join(rdir0, "round.json")):
                store.write_json_atomic(os.path.join(rdir0, "round.json"), rd0)
        last = rounds[-1] if rounds else None
        aborted = bool(last and last[2].get("state") == "aborted")
        eq = review_mod.equivalent_candidates(adir, cand)
        same_cand_failed = bool(last and last[2].get("state") in ("started", "failed") and last[2].get("candidate") in eq)
        open_round = bool(same_cand_failed and not last[2].get("retried"))
        reuse = None
        if retry:
            if not open_round and not aborted:
                if same_cand_failed and last[2].get("retried"):
                    raise review_mod.ReviewError(
                        "round r%d already exhausted its retry on this candidate; explicit owner resolution is required" % last[0]
                    )
                raise review_mod.ReviewError(
                    "--retry needs a latest round for this candidate that failed or has an unknown outcome and has not been retried"
                )
            reuse = last if open_round else None
        elif same_cand_failed:
            if last[2].get("retried"):
                raise review_mod.ReviewError(
                    "round r%d failed after retry on this candidate; plain review cannot bypass the failure checkpoint; "
                    "resolve via explicit owner stop" % last[0]
                )
            raise review_mod.ReviewError(
                "round r%d has no verdict and is checkpointed; rerun with explicit --retry (once), after which the round is consumed" % last[0]
            )
        requested = {"role": review_role, "harness": route.harness, "model": route.model, "effort": route.effort}
        if reuse:
            R, rdir, rd = reuse
            _check_retry_round_matches(rd, ident, review_role, route, review_mod)
            with open(os.path.join(rdir, "input.md"), encoding="utf-8") as f:
                text = f.read()
            known = set(c.get("dir") for c in rd.get("calls", []) if isinstance(c, dict))
            for name in sorted(os.listdir(rdir), key=lambda x: (len(x), x)):
                if re.match(r"^c[0-9]+$", name) and name not in known:
                    rd["calls"].append({
                        "seq": int(name[1:]), "purpose": "orphan", "dir": name, "state": "failed", "ok": False,
                        "classification": "orphaned", "category": "orphaned", "outcome": "orphaned",
                        "session_id": None, "conversation_id": None, "profile": ident["profile"],
                        "role": review_role, "review_role": review_role, "harness": route.harness,
                        "family": route.harness, "model": route.model, "effort": route.effort,
                        "requested": dict(requested), "selected": None, "observed": None,
                        "elapsed_seconds": None, "timed_out": False,
                        "reason": "call directory had no recorded call (interrupted before it was recorded)",
                    })
            rd.update(retried=True, state="started")
            store.write_json_atomic(os.path.join(rdir, "round.json"), rd)
        else:
            R = last[0] if (retry and aborted) else (last[0] if last else 0) + 1
            if R > review_mod._cap(plan):
                raise review_mod.ReviewError(
                    "review rounds are capped at %d; profiled release requires independent review (owner stop required)" % review_mod._cap(plan)
                )
            diff = W.git(wt, "diff", "--text", "--no-ext-diff", "--no-textconv", "--no-color", review_mod._diff_base(adir, j), cand)["stdout"]
            text = review_mod.build_input(approved_unit, j, diff, review_mod._earlier(rounds))
            if len(text) > max_chars:
                raise review_mod.ReviewError(
                    "review input is %d characters, above the limit %d; it is not truncated. Split the unit "
                    "(`plan split %s --into SPEC.json --reason TEXT`)" % (len(text), max_chars, approved_unit["id"])
                )
            rdir = os.path.join(adir, "reviews", "r%d" % R)
            os.makedirs(rdir, exist_ok=True)
            with open(os.path.join(rdir, "input.md"), "w", encoding="utf-8") as f:
                f.write(text)
            rd = {
                "round": R, "candidate": cand, "base": j["base"],
                "profile": ident["profile"], "supervisor_commit": ident["supervisor_commit"],
                "profile_digest": ident["profile_digest"], "review_role": review_role, "role": review_role,
                "harness": route.harness, "host": route.harness, "reviewer_family": route.harness,
                "model": route.model, "effort": route.effort, "requested": dict(requested),
                "time": store.utc_now(), "state": "started", "retried": False,
                "same_family_fallback": False, "calls": [], "verdict": None, "checkpoint": None,
            }
            store.write_json_atomic(os.path.join(rdir, "round.json"), rd)
            st = approval.load_unit_state(root, plan_id, approved_unit["id"])
            st["counters"]["review_rounds"] = R
            approval.save_unit_state(root, plan_id, approved_unit["id"], st)
            store.append_event(root, "review_round_started", plan_id=plan_id, unit_id=approved_unit["id"],
                               round=R, candidate=cand, profile=ident["profile"], role=review_role, harness=route.harness)
    task = review_mod.INSTRUCTIONS + text
    purpose = "retry" if reuse else "primary"
    rd, last_call, review_obj = _profile_call(
        root, plan_id, approved_unit["id"], n, adir, rdir, R, cand, wt,
        ident, review_role, route, requested, purpose, bool(reuse), task, timeout, review_mod,
    )
    with store.ProjectLock(root, "review"):
        store.append_event(
            root, "review_round_finished", plan_id=plan_id, unit_id=approved_unit["id"], round=R,
            state=rd["state"], verdict=rd["verdict"], candidate=cand, same_family_fallback=False,
            profile=ident["profile"], role=review_role, harness=route.harness, category=last_call.get("category"),
        )
    return {
        "round": R,
        "state": rd["state"],
        "verdict": rd["verdict"],
        "candidate": cand,
        "profile": ident["profile"],
        "role": review_role,
        "review_role": review_role,
        "harness": route.harness,
        "reviewer_family": last_call["family"],
        "model": last_call["model"],
        "effort": route.effort,
        "session_id": last_call["session_id"],
        "same_family_fallback": False,
        "findings": len(review_obj["findings"]) if (rd["state"] == "complete" and isinstance(review_obj, dict)) else None,
        "category": last_call.get("category"),
        "outcome": last_call.get("outcome"),
        "elapsed_seconds": last_call.get("elapsed_seconds"),
        "requested": last_call.get("requested"),
        "selected": last_call.get("selected"),
        "observed": last_call.get("observed"),
        "checkpoint": rd.get("checkpoint"),
        "reason": None if rd["state"] == "complete" else last_call.get("reason") or last_call.get("category") or last_call.get("classification"),
    }


def profiled_review_state(root, plan_id, unit, plan=None, review_mod=None):
    def no(*reasons):
        return {"state": "NOT_ELIGIBLE", "reasons": list(reasons), "orchestrator_decision": False}

    try:
        prof = resolve_profiled_unit(root, plan_id, unit, plan=plan, review_mod=review_mod)
    except review_mod.ReviewError as e:
        return no(str(e))
    if prof is None:
        return no("routing profile is not active")
    approved_unit = prof["unit"]
    ident = prof["identity"]
    review_role = prof["review_role"]
    route = prof["route"]
    try:
        j, n, adir, _ = review_mod._current(root, plan_id, approved_unit)
        cand = j["candidate"]
        rounds = review_mod._rounds(adir)
        eq = review_mod.equivalent_candidates(adir, cand)
    except review_mod.ReviewError as e:
        return no(str(e))
    if not rounds:
        return no("no review round")
    R, rdir, rd = rounds[-1]
    if rd.get("state") != "complete":
        return no("round r%d has no verdict (%s)" % (R, rd.get("state")))
    if rd.get("candidate") not in eq:
        return no("round r%d reviewed %s, not the current candidate" % (R, str(rd.get("candidate"))[:12]))
    if rd.get("same_family_fallback") is not False:
        return no("round r%d used a disallowed fallback" % R)
    if rd.get("checkpoint") is not None or os.path.lexists(os.path.join(rdir, "checkpoint.json")):
        return no("round r%d still has an unresolved failure checkpoint" % R)
    if (rd.get("profile") != ident["profile"]
            or rd.get("supervisor_commit") != ident["supervisor_commit"]
            or rd.get("profile_digest") != ident["profile_digest"]
            or rd.get("review_role") != review_role
            or rd.get("role") != review_role
            or rd.get("harness") != route.harness
            or rd.get("model") != route.model
            or rd.get("effort") != route.effort):
        return no("round r%d does not match the bound profile route (%s, %s, %s)" % (R, review_role, route.harness, route.model))
    rd_req = rd.get("requested")
    if (not isinstance(rd_req, dict) or rd_req.get("role") != review_role
            or rd_req.get("harness") != route.harness or rd_req.get("model") != route.model
            or rd_req.get("effort") != route.effort):
        return no("round r%d requested route metadata failed verification" % R)
    calls = rd.get("calls")
    if not isinstance(calls, list) or not calls:
        return no("round r%d has no recorded reviewer calls" % R)
    ok_calls = [c for c in calls if isinstance(c, dict) and (c.get("state") == "ok" or c.get("ok") is True)]
    if len(ok_calls) != 1 or calls[-1] is not ok_calls[0]:
        return no("round r%d does not end with a single verified ok reviewer call" % R)
    c_ok = ok_calls[0]
    req = c_ok.get("requested")
    sel = c_ok.get("selected")
    obs = c_ok.get("observed")
    c_seq = c_ok.get("seq")
    if (c_ok.get("state") != "ok" or c_ok.get("ok") is not True
            or c_ok.get("classification") != "OK" or c_ok.get("category") is not None
            or c_ok.get("outcome") != "success" or c_ok.get("timed_out") is not False
            or c_ok.get("profile") != ident["profile"]
            or c_ok.get("role") != review_role or c_ok.get("review_role") != review_role
            or c_ok.get("harness") != route.harness or c_ok.get("family") != route.harness
            or c_ok.get("model") != route.model or c_ok.get("effort") != route.effort
            or isinstance(c_seq, bool) or not isinstance(c_seq, int) or c_seq < 1
            or not _finite_number(c_ok.get("elapsed_seconds"))):
        return no("round r%d reviewer call metadata failed verification" % R)
    ev_cat, ev_msg = _validate_route_evidence(
        review_role, route, req, sel, obs, c_ok.get("session_id"), c_ok.get("conversation_id"),
    )
    if ev_cat is not None:
        return no("round r%d reviewer evidence failed verification (%s): %s" % (R, ev_cat, ev_msg))
    sid = c_ok["session_id"]
    author_sids, auth_err = verified_author_sessions(
        root, plan_id, approved_unit["id"], n,
        ident=ident, author_role=prof["author_role"], author_route=prof["author_route"],
    )
    if auth_err is not None:
        return no(auth_err)
    if _session_in(sid, author_sids):
        return no("round r%d reviewer session id equals an author or fixer session id" % R)
    prior_sids = prior_review_sessions(adir, review_mod, exclude_round=R, exclude_seq=c_seq)
    if _session_in(sid, prior_sids):
        return no("round r%d reviewer session id repeats an earlier review session" % R)
    try:
        rv = review_mod._obj(os.path.join(rdir, "review.json"))
    except review_mod.ReviewError as e:
        return no(str(e))
    clean_rv, _ = review_mod.validate_review(rv)
    if clean_rv is None or clean_rv.get("verdict") != rd.get("verdict"):
        return no("round r%d review.json is missing or invalid" % R)
    findings = clean_rv["findings"]
    blocking = [f for f in findings if f["severity"] == "blocking"]
    if rd["verdict"] == "PASS" and not blocking:
        return {"state": "ELIGIBLE", "reasons": [], "orchestrator_decision": False}
    if review_role == "audit":
        if blocking:
            return no(
                "round r%d release audit has %d blocking finding(s) (verdict %s); "
                "a fresh independent audit PASS with zero blocking findings is required"
                % (R, len(blocking), rd["verdict"])
            )
        return no(
            "round r%d release audit verdict is %s; "
            "a fresh independent audit PASS with zero blocking findings is required"
            % (R, rd["verdict"])
        )
    try:
        disp = review_mod._obj(os.path.join(rdir, "dispositions.json"))
    except review_mod.ReviewError as e:
        return no(str(e))
    cand = disp.get("candidate") if disp else None
    if not disp or not isinstance(cand, str) or cand not in eq:
        return no("round r%d has findings without dispositions bound to the current candidate" % R)
    rnd = disp.get("round")
    if isinstance(rnd, bool) or not isinstance(rnd, int) or rnd != R:
        return no("round r%d has dispositions with invalid round" % R)
    dmap = disp.get("dispositions")
    if not isinstance(dmap, dict):
        return no("round r%d has missing or malformed dispositions map" % R)
    fids = {f["id"] for f in findings}
    unknown = [k for k in dmap if k not in fids]
    if unknown:
        return no("round r%d dispositions contain unknown findings: %s" % (R, ", ".join(sorted(map(str, unknown)))))
    reasons = []
    for f in findings:
        d = dmap.get(f["id"])
        if d is None:
            reasons.append("finding %s has no disposition" % f["id"])
            continue
        if not isinstance(d, dict) or set(d) != {"ruling", "evidence", "note"}:
            reasons.append("finding %s has malformed disposition" % f["id"])
            continue
        ruling, ev, note = d["ruling"], d["evidence"], d["note"]
        if (not isinstance(ruling, str) or ruling not in review_mod.RULINGS
                or not isinstance(ev, list) or not all(isinstance(e, str) for e in ev)
                or not isinstance(note, str)):
            reasons.append("finding %s has malformed disposition" % f["id"])
            continue
        if f["severity"] == "blocking":
            if ruling in ("inconclusive", "blocked"):
                reasons.append("blocking finding %s is %s" % (f["id"], ruling))
            elif ruling == "fixed":
                reasons.append("blocking finding %s is ruled fixed; the fix must be reviewed in a later round" % f["id"])
            elif not ev or not all(review_mod._evidence_ok(adir, e) for e in ev):
                reasons.append("blocking finding %s lacks existing evidence" % f["id"])
        elif not all(review_mod._evidence_ok(adir, e) for e in ev):
            reasons.append("finding %s lacks existing evidence" % f["id"])
    if reasons:
        return no(*reasons)
    return {"state": "ELIGIBLE", "reasons": [], "orchestrator_decision": False}
