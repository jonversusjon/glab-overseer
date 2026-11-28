"""Read persisted worker results before restarting a profiled unit or accepting a retry."""

import hashlib
import os

from . import execution as X


class RecoveryError(X.ExecutionError):
    pass


ROUTE_FIELDS = ("profile", "supervisor_commit", "profile_digest", "role", "harness", "model", "effort")
TASK_FIELDS = ("plan_id", "unit_id", "kind", "task_sha256") + ROUTE_FIELDS
RETRYABLE = frozenset((
    "quota_exhausted", "rate_limited", "auth_error", "timeout", "watchdog_error",
    "cli_error", "cli_error_unattributed", "transport_error", "network_error",
    "transient_error", "preflight_error",
))


def _record(inv, name):
    path = os.path.join(inv["path"], name)
    obj = X._load(path) if os.path.isfile(path) and not os.path.islink(path) else None
    if not isinstance(obj, dict):
        raise RecoveryError("worker %s has no valid %s" % (inv["seq"], name))
    return obj


def terminal(inv):
    """Require mutually consistent worker, checkpoint, wrapper and task evidence."""
    intent = _record(inv, "intent.json")
    state = _record(inv, "profile_state.json")
    checkpoint = _record(inv, "checkpoint.json")
    exit_record = _record(inv, "exit.json")
    ok = state.get("ok")
    requested = state.get("requested")
    if (not X._valid_intent(intent, inv["path"]) or not X._exit_matches(exit_record, intent)
            or type(ok) is not bool or not isinstance(requested, dict)
            or intent.get("profile") != "zf1-annot"
            or any(intent.get(k) != inv[k] for k in ("plan_id", "unit_id", "attempt", "kind"))
            or any(intent.get(k) != state.get(k) for k in
                   ("profile", "supervisor_commit", "profile_digest", "plan_id", "unit_id", "attempt", "kind"))
            or any(intent.get(k) != requested.get(k) for k in ("role", "harness", "model", "effort"))
            or state.get("checkpoint") != checkpoint
            or any(checkpoint.get(k) != intent.get(k) for k in
                   ("profile", "plan_id", "unit_id", "attempt", "kind", "role", "harness", "model", "effort"))
            or checkpoint.get("same_route_only") is not True or checkpoint.get("fallback_allowed") is not False
            or state.get("status") != ("succeeded" if ok else "failed")
            or checkpoint.get("state") != ("completed" if ok else "failed")
            or checkpoint.get("outcome") != state.get("outcome")
            or checkpoint.get("category") != state.get("category")
            or exit_record.get("signal") is not None or exit_record.get("error") is not None
            or (exit_record["rc"] == 0) != ok):
        raise RecoveryError("worker %s has inconsistent terminal evidence" % inv["seq"])
    task = os.path.join(inv["path"], "task.md")
    if os.path.islink(task) or not os.path.isfile(task):
        raise RecoveryError("worker task is missing")
    with open(task, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    if digest != intent.get("task_sha256"):
        raise RecoveryError("worker task digest changed")
    return intent, checkpoint


def workers(root, plan_id, uid):
    return [inv for inv in X.iter_invocations(root, plan_id, uid) if inv["kind"] in ("author", "fixer")]


def never_executed(inv):
    status = X.invocation_status(inv["path"])["state"]
    if status not in ("NOT_LAUNCHED", "LAUNCH_FAILED"):
        return False
    if any(os.path.lexists(os.path.join(inv["path"], name)) for name in
           ("start.json", "exit.json", "profile_state.json", "checkpoint.json")):
        raise RecoveryError("worker %s has conflicting launch and execution evidence" % inv["seq"])
    return True


def latest_checkpoint(root, plan_id, uid):
    invs = workers(root, plan_id, uid)
    # A local spawn failure did not execute a provider. Keep the preceding worker checkpoint.
    for inv in reversed(invs):
        if never_executed(inv):
            continue
        intent, cp = terminal(inv)
        if cp["state"] == "failed":
            return inv, intent, cp
        break
    return None


def checkpoint_reason(inv, cp):
    checkpoint = "worker %s checkpointed (%s)" % (inv["seq"], cp.get("category"))
    if cp.get("retry_same_route") is True and cp.get("category") in RETRYABLE:
        return checkpoint + ": explicit same-task recovery required"
    return checkpoint + ": automatic continuation is closed; evaluate an owner-directed plan split"


def retry_token(root, plan_id, uid, kind, task_digest, route, explicit, cap):
    failure = latest_checkpoint(root, plan_id, uid)
    if not failure:
        if explicit:
            raise RecoveryError("no failed profiled worker to retry")
        return None
    inv, intent, cp = failure
    if not explicit or cp.get("retry_same_route") is not True or cp.get("category") not in RETRYABLE:
        raise RecoveryError(checkpoint_reason(inv, cp))
    if (kind != inv["kind"] or task_digest != intent.get("task_sha256")
            or any(intent.get(k) != route[k] for k in ROUTE_FIELDS)):
        raise RecoveryError("retry must preserve the failed worker's task, role and route")
    if kind == "fixer":
        # Consecutive retries share one correction budget. An unrelated earlier fix is separate.
        count = 1
        for row in reversed(workers(root, plan_id, uid)):
            if row["attempt"] != inv["attempt"] or row["kind"] != kind:
                break
            if never_executed(row):
                continue
            if not _record(row, "intent.json").get("retry_of"):
                break
            count += 1
        if count >= cap:
            raise RecoveryError("fixer retry would exceed the attempts cap")
    return intent["token"]


def effective_workers(invs):
    """Remove a failed fixer only when an explicit matching retry chain reaches success."""
    effective = []
    for inv in invs:
        intent, cp = terminal(inv)
        if effective and effective[-1][2]["state"] == "failed":
            prev, previous_intent, previous_cp = effective[-1]
            if (prev["kind"] != "fixer" or inv["kind"] != "fixer"
                    or previous_cp.get("retry_same_route") is not True
                    or previous_cp.get("category") not in RETRYABLE
                    or intent.get("retry_of") != previous_intent["token"]
                    or any(intent.get(k) != previous_intent.get(k) for k in TASK_FIELDS)):
                raise RecoveryError("unresolved worker failure at %s" % prev["seq"])
            effective.pop()
        effective.append((inv, intent, cp))
    return [inv for inv, _, _ in effective]
