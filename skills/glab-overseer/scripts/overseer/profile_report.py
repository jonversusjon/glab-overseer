"""Project only recognized routing evidence into a public report."""

import math
from . import profile, profile_transport as transport, reserve, routes

# Failure text and CLI output stay in private state. Unknown labels use a constant.
FAILURES = frozenset((
    "quota_exhausted", "rate_limited", "auth_error", "timeout", "watchdog_error",
    "cli_error", "cli_error_unattributed", "transport_error", "network_error",
    "transient_error", "preflight_error", "model_mismatch", "policy_violation",
    "unverified_identity", "bad_session", "missing_binary", "unsupported_version",
    "malformed_output", "malformed_patch", "empty_response", "scope_violation",
    "missing_evidence", "wrong_verdict", "model_service_error", "allowance_unknown",
    "account_auth_unverified", "route_unavailable", "invalid_evidence", "unexpected_tools",
    "unverified_session", "unverified_route", "supervisor_timeout", "worker_error", "review_error", "orphaned", "approval_error", "binding_mismatch",
)) | reserve.RESERVE_FAILURES


def project(record, reserve=False):
    if not isinstance(record, dict):
        return None
    requested = record.get("requested")
    if not isinstance(requested, dict):
        return None
    role = record.get("role") if reserve else requested.get("role")
    allowed = ("reserve",) if reserve else profile.AUTHOR_ROLES + profile.REVIEW_ROLES
    if role not in allowed:
        return None
    route = routes.resolve(role)
    expected = route._asdict()
    if any(requested.get(k) != v for k, v in expected.items()):
        return None
    selected = record.get("selected")
    observed = record.get("observed")
    if not isinstance(observed, dict):
        observed = {}
    response = observed.get("response_model")
    if not isinstance(response, str) or response not in transport.expected_response_models(route.model, route.effort):
        response = None
    elapsed = record.get("elapsed_seconds")
    category = record.get("category")
    reserve_observed = reserve and record.get("state") == "complete" and observed == dict(expected)
    return {
        "role": role, "requested": dict(expected),
        "selected": dict(expected) if isinstance(selected, dict) and all(
            selected.get(k) == v for k, v in expected.items()) else None,
        "observed_planner": route.model if observed.get("planner_model") == route.model or reserve_observed else None,
        "observed_response": response,
        "observed_effort": route.effort if reserve_observed or transport.matches_display_name(
            observed.get("display_name"), route.effort, model_slug=route.model) else None,
        "elapsed_seconds": round(elapsed, 3) if type(elapsed) in (float, int)
            and 0 <= elapsed <= 2_000_000 and math.isfinite(elapsed) else None,
        "category": category if isinstance(category, str) and category in FAILURES else
            ("other_failure" if category is not None else None),
    }


def render(record):
    req = record["requested"]
    selected = record["selected"]
    return ("  - %s via %s, requested %s (%s), selected %s, observed planner %s, "
            "response %s, effort %s, elapsed %s s, category %s" % (
                record["role"], req["harness"], req["model"], req["effort"],
                selected["model"] if selected else "unknown", record["observed_planner"] or "unknown",
                record["observed_response"] or "unknown", record["observed_effort"] or "unknown",
                record["elapsed_seconds"] if record["elapsed_seconds"] is not None else "unknown",
                record["category"] or "none"))
