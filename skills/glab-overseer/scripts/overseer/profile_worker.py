"""Profiled zf1-annot author/fixer dispatch, strict text worker, and atomic Git diff application."""
import hashlib
import json
import math
import os
import posixpath
import re
import stat
import subprocess
import sys
import time

from . import approval, env as E, execution as X, paths, profile, profile_recovery, profile_transport, route_preflight, routes, store, workspace as W

PROFILE_NAME = "zf1-annot"
DEFAULT_INVOKE_TIMEOUT = 600
PREFLIGHT_TIMEOUT = 30
MAX_PROMPT_BYTES = getattr(profile_transport, "MAX_PROMPT_BYTES", 120000)
_ALLOWED_KINDS = ("author", "fixer")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_INDEX_RE = re.compile(r"^index ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})(?: (100644|100755))?$")
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_DIFF_CONTRACT = (
    "## Response contract",
    "- Respond ONLY with a strict unified diff (raw or inside one ```diff code fence) with no prose outside it.",
    "- Only regular-text file edits (--- a/<path> / +++ b/<path>) and new regular-text files (--- /dev/null / +++ b/<path>, optional 'new file mode 100644') are allowed.",
    "- No renames, copies, deletions, mode changes, symlinks, submodules, binary patches, or shell commands.",
    "- Every path must match the declared scope; you do not have filesystem or shell access.",
    "",
)


class WorkerError(Exception):
    def __init__(self, category, message, outcome=None):
        super().__init__(message)
        self.category = category
        self.message = message
        self.outcome = outcome or category


def _sanitize_msg(msg):
    if not isinstance(msg, str):
        msg = str(msg)
    msg = _ANSI_RE.sub(" ", msg)
    cleaned = " ".join("".join(c if 32 <= ord(c) < 127 else " " for c in msg).split())
    return cleaned[:300]


def _sanitize_code(val, default):
    if isinstance(val, str) and _CODE_RE.match(val):
        return val
    return default


def _sanitize_observed_str(val):
    if not isinstance(val, str):
        return None
    cleaned = _ANSI_RE.sub(" ", val)
    cleaned = "".join(c for c in cleaned if ord(c) >= 32 and ord(c) != 127).strip()
    return cleaned[:300] if cleaned else None


def _finite_number(val):
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(val)


def _sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_prompt_bytes(text):
    if not isinstance(text, str) or not text.strip() or "\x00" in text:
        raise W.WorkspaceError("task prompt is empty or contains NUL")
    try:
        raw = text.encode("utf-8")
    except UnicodeEncodeError:
        raise W.WorkspaceError("task prompt is not valid UTF-8")
    if len(raw) > MAX_PROMPT_BYTES:
        raise W.WorkspaceError("task prompt exceeds %d UTF-8 bytes" % MAX_PROMPT_BYTES)
    return raw


def _write_text_atomic(path, text):
    tmp = "%s.tmp.%d" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _entry_script():
    p = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "profile_worker.py")
    if not os.path.isfile(p) or os.path.islink(p):
        raise W.WorkspaceError("pinned profile worker entry script missing: %s" % p)
    return p


def _approved_code_unit(plan, uid):
    units = plan.get("units") if isinstance(plan, dict) else None
    if not isinstance(units, list) or not isinstance(uid, str) or not uid:
        raise WorkerError("approval_error", "approved plan lacks units or unit id")
    matches = [u for u in units if isinstance(u, dict) and u.get("id") == uid]
    if len(matches) != 1:
        raise WorkerError("approval_error", "unit %s not uniquely found in approved plan" % uid)
    u = matches[0]
    if u.get("kind") != "code":
        raise WorkerError("invalid_unit_kind", "unit %s is not a code unit" % uid)
    return u


def _resolve_profile_route(plan, uid):
    approved_unit = _approved_code_unit(plan, uid)
    if isinstance(plan, dict) and plan.get("routing_profile") is not None and plan.get("routing_profile") != PROFILE_NAME:
        raise WorkerError("profile_mismatch", "approved plan routing_profile does not match %s" % PROFILE_NAME)
    try:
        binding = profile.build_binding(plan["units"], name=PROFILE_NAME)
    except ValueError as e:
        raise WorkerError("profile_error", _sanitize_msg(str(e)))
    if binding.get("profile") != PROFILE_NAME:
        raise WorkerError("profile_mismatch", "unexpected profile binding")
    role_entry = (binding.get("units") or {}).get(uid)
    role = role_entry.get("author_role") if isinstance(role_entry, dict) else None
    if not isinstance(role, str) or not role or role != approved_unit.get("author_role"):
        raise WorkerError("role_mismatch", "missing or mismatched author_role for %s" % uid)
    try:
        route = routes.resolve(role)
    except ValueError as e:
        raise WorkerError("invalid_route", _sanitize_msg(str(e)))
    if route.harness != "agy":
        raise WorkerError("unsupported_harness", "profiled author/fixer requires agy harness, got %s" % route.harness)
    return approved_unit, binding, role, route


def build_author_task(unit):
    lines = ["# Task: %s" % unit["title"], "", unit["prompt"], "", "## Claims to satisfy"]
    lines += ["- %s" % c for c in unit["claims"]]
    lines += ["", "## Scope", "Change only files matching these repository-relative globs:"]
    lines += ["- %s" % g for g in unit["scope"]]
    lines += ["", "## Test command", "The supervisor will run this after applying your diff:", "```",
              unit["test_command"], "```", ""] + list(_DIFF_CONTRACT)
    text = "\n".join(lines)
    _check_prompt_bytes(text)
    return text


def build_fixer_task(unit, prompt):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > W.MAX_FIX_PROMPT:
        raise W.WorkspaceError("fixer prompt is empty or exceeds %d chars" % W.MAX_FIX_PROMPT)
    lines = ["# Fix: %s" % unit["title"], "", prompt.strip(), "", "## Scope",
             "Change only files matching these repository-relative globs:"]
    lines += ["- %s" % g for g in unit["scope"]]
    lines += ["", "## Test command", "The supervisor will run this after applying your diff:", "```",
              unit["test_command"], "```", ""] + list(_DIFF_CONTRACT)
    text = "\n".join(lines)
    _check_prompt_bytes(text)
    return text


def _launch_profiled(root, plan_id, uid, n, kind, binding, role, route, ws, wt, task_text, retry_of):
    entry = _entry_script()
    py_exe = os.path.abspath(sys.executable)
    task_hash = _sha256_text(task_text)
    extra_intent = {
        "profile": binding["profile"],
        "supervisor_commit": binding["supervisor_commit"],
        "profile_digest": binding["profile_digest"],
        "role": role,
        "harness": route.harness,
        "model": route.model,
        "effort": route.effort,
        "task_sha256": task_hash,
        "worker_request": "worker_request.json",
    }

    if retry_of:
        extra_intent["retry_of"] = retry_of

    def prepare(inv):
        task_path = os.path.join(inv, "task.md")
        req_path = os.path.join(inv, "worker_request.json")
        _write_text_atomic(task_path, task_text)
        req = {
            "version": 1,
            "root": os.path.realpath(root),
            "plan_id": plan_id,
            "unit_id": uid,
            "attempt": n,
            "kind": kind,
            "profile": binding["profile"],
            "supervisor_commit": binding["supervisor_commit"],
            "profile_digest": binding["profile_digest"],
            "role": role,
            "harness": route.harness,
            "model": route.model,
            "effort": route.effort,
            "branch": ws["branch"],
            "base": ws["base"],
            "worktree": os.path.realpath(wt),
            "inv_dir": os.path.realpath(inv),
            "task_file": os.path.realpath(task_path),
            "task_sha256": task_hash,
        }
        store.write_json_atomic(req_path, req)
        return [py_exe, "-ISB", entry, "--request", os.path.realpath(req_path)], None

    return X.launch_invocation(root, plan_id, uid, n, kind, None, wt, backend="local",
                               extra_intent=extra_intent, prepare=prepare)


def dispatch_code(root, plan_id, unit, after_quota=False):
    approval.require_approval(root, plan_id)
    plan = approval.effective_plan(root, plan_id)
    if not isinstance(unit, dict) or not isinstance(unit.get("id"), str) or not unit["id"]:
        raise W.WorkspaceError("invalid code unit")
    uid = unit["id"]
    try:
        approved_unit, binding, role, route = _resolve_profile_route(plan, uid)
    except WorkerError as e:
        raise W.WorkspaceError(e.message)
    task_text = build_author_task(approved_unit)
    chosen = dict(profile=binding["profile"], supervisor_commit=binding["supervisor_commit"],
                  profile_digest=binding["profile_digest"], role=role, harness=route.harness,
                  model=route.model, effort=route.effort)
    retry_of = profile_recovery.retry_token(root, plan_id, uid, "author", _sha256_text(task_text),
                                            chosen, after_quota, plan["caps"]["attempts"])
    X.check_slots(root, plan_id, W.caps_of(plan)["workers"])
    target = W.check_branch_name(plan["target_branch"])
    try:
        W.git(root, "fetch", "origin", "+refs/heads/%s:refs/remotes/origin/%s" % (target, target),
              timeout=W.FETCH_TIMEOUT)
    except W.GitError as e:
        raise W.WorkspaceError("git fetch origin %s failed; refusing to dispatch: %s" % (target, e))
    base = W.rev(root, "refs/remotes/origin/" + target)
    n, adir = X.acquire_attempt(root, plan_id, uid, after_quota)
    branch = "overseer/%s/%s/a%d" % (plan_id, uid, n)
    wt = os.path.join(adir, "worktree")
    ws = X._load(W.workspace_path(adir))
    if ws is X.BAD or (ws and (ws.get("branch") != branch or ws.get("worktree") != wt)):
        raise W.WorkspaceError("workspace.json of attempt a%d is unusable" % n)
    if ws is None:
        ws = {"base": base, "base_ref": "origin/" + target, "target": target, "branch": branch,
              "worktree": wt, "time": store.utc_now()}
        store.write_json_atomic(W.workspace_path(adir), ws)
    if os.path.lexists(wt):
        W._verify_existing(wt, ws)
    else:
        W.git(root, "worktree", "add", "-b", branch, wt, ws["base"])
    store.append_event(root, "worktree_ready", plan_id=plan_id, unit_id=uid, attempt=n, branch=branch, base=ws["base"])
    return _launch_profiled(root, plan_id, uid, n, "author", binding, role, route, ws, wt, task_text, retry_of)


def dispatch_fixer(root, plan_id, unit, prompt, after_quota=False):
    approval.require_approval(root, plan_id)
    plan = approval.effective_plan(root, plan_id)
    if not isinstance(unit, dict) or not isinstance(unit.get("id"), str) or not unit["id"]:
        raise W.WorkspaceError("invalid code unit")
    uid = unit["id"]
    try:
        approved_unit, binding, role, route = _resolve_profile_route(plan, uid)
    except WorkerError as e:
        raise W.WorkspaceError(e.message)
    task_text = build_fixer_task(approved_unit, prompt)
    chosen = dict(profile=binding["profile"], supervisor_commit=binding["supervisor_commit"],
                  profile_digest=binding["profile_digest"], role=role, harness=route.harness,
                  model=route.model, effort=route.effort)
    retry_of = profile_recovery.retry_token(root, plan_id, uid, "fixer", _sha256_text(task_text),
                                            chosen, after_quota, plan["caps"]["attempts"])
    st = approval.load_unit_state(root, plan_id, uid)
    n = st["counters"]["attempts"]
    if not X._int(n):
        raise W.WorkspaceError("unit %s has no attempt to fix" % uid)
    if st["closure"].get("state") in approval.CLOSED_STATES:
        raise W.WorkspaceError("unit %s is %s" % (uid, st["closure"]["state"]))
    adir = paths.attempt_dir(root, plan_id, uid, n)
    ws = W.load_workspace(adir)
    wt = ws["worktree"]
    if not os.path.isdir(wt):
        raise W.WorkspaceError("worktree %s is missing" % wt)
    busy = X.active_invocations(root, plan_id, uid, True)
    if busy:
        raise W.WorkspaceError("invocation %s of %s is %s" % (busy[0]["seq"], uid, busy[0]["status"]["state"]))
    X.check_slots(root, plan_id, W.caps_of(plan)["workers"])
    return _launch_profiled(root, plan_id, uid, n, "fixer", binding, role, route, ws, wt, task_text, retry_of)


def _extract_diff_lines(text):
    s = text.replace("\r\n", "\n")
    if "\r" in s or "\x00" in s:
        raise WorkerError("malformed_patch", "response contains NUL or stray CR")
    lines = s.split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise WorkerError("empty_response", "model response is empty")
    if lines[0].strip().startswith("```"):
        if lines[0].strip() not in ("```", "```diff", "```patch"):
            raise WorkerError("malformed_patch", "unsupported code fence")
        if len(lines) < 3 or lines[-1].strip() != "```":
            raise WorkerError("malformed_patch", "unclosed fence or trailing prose")
        lines = lines[1:-1]
        if any(ln.strip().startswith("```") for ln in lines):
            raise WorkerError("malformed_patch", "multiple code fences are not allowed")
        while lines and not lines[0].strip():
            lines.pop(0)
        while lines and lines[-1] == "":
            lines.pop()
        if not lines:
            raise WorkerError("empty_response", "empty diff fence")
    return lines


def _validate_rel_path(path, scope):
    if (not isinstance(path, str) or not path or path.startswith("/") or path.endswith("/")
            or "//" in path or "\\" in path or '"' in path or "\t" in path
            or any(ord(c) < 32 or ord(c) == 127 for c in path)):
        raise WorkerError("unsafe_path", "unsafe path syntax")
    segs = path.split("/")
    if any(s in ("", ".", "..") or s.lower() in (".git", ".gitmodules") for s in segs):
        raise WorkerError("unsafe_path", "unsafe path segment: %s" % _sanitize_msg(path))
    if posixpath.normpath(path) != path:
        raise WorkerError("unsafe_path", "non-canonical path: %s" % _sanitize_msg(path))
    if W.prohibited_name(path):
        raise WorkerError("prohibited_path", "prohibited path: %s" % path)
    if W.excluded(path):
        raise WorkerError("excluded_path", "excluded path: %s" % path)
    if not W.in_scope(path, scope):
        raise WorkerError("out_of_scope", "path outside unit scope: %s" % path)
    return path


def _parse_strict_diff(lines, scope):
    specs, seen, i, n = [], set(), 0, len(lines)
    while i < n:
        git_path = None
        if lines[i].startswith("diff "):
            if not lines[i].startswith("diff --git "):
                raise WorkerError("unsupported_header", "unsupported diff header")
            rest = lines[i][11:]
            if len(rest) < 7 or (len(rest) - 1) % 2 != 0:
                raise WorkerError("unsupported_rename", "mismatched or malformed diff --git header")
            half = (len(rest) - 1) // 2
            left, sep, right = rest[:half], rest[half], rest[half + 1:]
            if sep != " " or not left.startswith("a/") or not right.startswith("b/") or left[2:] != right[2:]:
                raise WorkerError("unsupported_rename", "renames or alternate paths are not allowed")
            git_path = left[2:]
            i += 1
        saw_new_mode = saw_index = index_old_zero = False
        while i < n and not lines[i].startswith("--- "):
            ln = lines[i]
            if ln.startswith("new file mode "):
                if saw_new_mode or ln != "new file mode 100644":
                    raise WorkerError("unsupported_mode", "only regular new file mode 100644 is allowed")
                saw_new_mode = True
            elif ln.startswith("index "):
                m = _INDEX_RE.match(ln)
                if saw_index or not m:
                    raise WorkerError("unsupported_header", "unsupported index header")
                saw_index = True
                index_old_zero = all(c == "0" for c in m.group(1))
                if saw_new_mode and (not index_old_zero or m.group(3) not in (None, "100644")):
                    raise WorkerError("unsupported_mode", "invalid index header for new regular file")
            elif ln.startswith(("rename ", "copy ", "similarity ", "dissimilarity ")):
                raise WorkerError("unsupported_rename", "renames and copies are not allowed")
            elif ln.startswith(("deleted file mode", "old mode", "new mode")):
                raise WorkerError("unsupported_mode", "deletions and mode changes are not allowed")
            elif ln.startswith(("GIT binary patch", "Binary files ")):
                raise WorkerError("unsupported_binary", "binary patches are not allowed")
            else:
                raise WorkerError("unsupported_header", "unsupported diff header")
            i += 1
        if i + 1 >= n or not lines[i].startswith("--- ") or not lines[i + 1].startswith("+++ "):
            raise WorkerError("malformed_patch", "missing --- / +++ file headers")
        old_hdr, new_hdr = lines[i][4:], lines[i + 1][4:]
        i += 2
        if new_hdr == "/dev/null":
            raise WorkerError("unsupported_deletion", "file deletions are not allowed")
        if not new_hdr.startswith("b/"):
            raise WorkerError("malformed_patch", "expected +++ b/<path>")
        path = new_hdr[2:]
        if old_hdr == "/dev/null":
            is_new = True
            if saw_index and not index_old_zero:
                raise WorkerError("malformed_patch", "new file index must start at zero hash")
        elif old_hdr.startswith("a/"):
            is_new = False
            if saw_new_mode:
                raise WorkerError("unsupported_mode", "new file mode requires --- /dev/null")
            if old_hdr[2:] != path:
                raise WorkerError("unsupported_rename", "renames are not allowed")
        else:
            raise WorkerError("malformed_patch", "expected --- a/<path> or --- /dev/null")
        if git_path is not None and git_path != path:
            raise WorkerError("unsupported_rename", "diff header path mismatch")
        _validate_rel_path(path, scope)
        if path in seen:
            raise WorkerError("malformed_patch", "duplicate file section: %s" % path)
        seen.add(path)
        hunks = changes = add_bytes = del_bytes = 0
        while i < n and lines[i].startswith("@@ "):
            hm = _HUNK_RE.match(lines[i])
            if not hm:
                raise WorkerError("malformed_hunk", "invalid hunk header")
            old_s, old_c = int(hm.group(1)), 1 if hm.group(2) is None else int(hm.group(2))
            new_s, new_c = int(hm.group(3)), 1 if hm.group(4) is None else int(hm.group(4))
            if old_c == 0 and new_c == 0:
                raise WorkerError("malformed_hunk", "empty hunk")
            if is_new and (hunks > 0 or old_s != 0 or old_c != 0 or new_s != 1):
                raise WorkerError("malformed_hunk", "invalid hunk for new file")
            i += 1
            hunks += 1
            seen_o = seen_n = 0
            last_op = None
            while seen_o < old_c or seen_n < new_c:
                if i >= n:
                    raise WorkerError("malformed_hunk", "truncated hunk")
                ln = lines[i]
                if ln == "\\ No newline at end of file":
                    if last_op not in (" ", "-", "+"):
                        raise WorkerError("malformed_hunk", "misplaced no-newline marker")
                    last_op = "\\"
                elif ln.startswith(" "):
                    if is_new:
                        raise WorkerError("malformed_hunk", "context line in new file")
                    seen_o += 1
                    seen_n += 1
                    last_op = " "
                elif ln.startswith("-"):
                    if is_new:
                        raise WorkerError("malformed_hunk", "deletion line in new file")
                    seen_o += 1
                    changes += 1
                    del_bytes += len(ln.encode("utf-8"))
                    last_op = "-"
                elif ln.startswith("+"):
                    seen_n += 1
                    changes += 1
                    add_bytes += len(ln.encode("utf-8"))
                    last_op = "+"
                else:
                    raise WorkerError("malformed_hunk", "invalid hunk body line")
                i += 1
            if seen_o != old_c or seen_n != new_c:
                raise WorkerError("malformed_hunk", "hunk line count mismatch")
            if i < n and lines[i] == "\\ No newline at end of file":
                if last_op not in (" ", "-", "+"):
                    raise WorkerError("malformed_hunk", "misplaced no-newline marker")
                i += 1
        if hunks == 0 or changes == 0:
            raise WorkerError("malformed_patch", "file section has no changes: %s" % path)
        specs.append({"path": path, "is_new": is_new, "add_bytes": add_bytes, "del_bytes": del_bytes})
    if not specs:
        raise WorkerError("malformed_patch", "no file diffs found")
    target_set = {s["path"] for s in specs}
    for s in specs:
        segs = s["path"].split("/")
        for k in range(1, len(segs)):
            pref = "/".join(segs[:k])
            if pref in target_set:
                raise WorkerError("unsafe_path", "conflicting file and directory paths: %s" % pref)
    return specs, "\n".join(lines) + "\n"


def _git_mode_map(wt, *args):
    out = {}
    for tok in W.zsplit(W.git(wt, *args, raw=True)["stdout"]):
        meta, path = tok.split("\t", 1)
        out[path] = meta.split(" ", 1)[0]
    return out


def _validate_worktree_targets(wt, specs, outputs):
    real_wt = os.path.realpath(wt)
    index_modes = _git_mode_map(wt, "ls-files", "--stage", "-z")
    head_modes = _git_mode_map(wt, "ls-tree", "-r", "-z", "HEAD")
    for spec in specs:
        p = spec["path"]
        segs = p.split("/")
        for m in (index_modes.get(p), head_modes.get(p)):
            if m is not None and m not in ("100644", "100755"):
                raise WorkerError("special_mode", "special git mode %s for %s" % (m, p))
        for k in range(1, len(segs)):
            pref = "/".join(segs[:k])
            if pref in index_modes or pref in head_modes:
                raise WorkerError("unsafe_path", "parent path is a tracked entry: %s" % pref)
            cur = os.path.join(wt, *segs[:k])
            if os.path.islink(cur):
                raise WorkerError("symlink_path", "parent directory is a symlink: %s" % pref)
            if os.path.lexists(cur):
                if not os.path.isdir(cur):
                    raise WorkerError("unsafe_path", "parent path is not a directory: %s" % pref)
                rcur = os.path.realpath(cur)
                if rcur != real_wt and not rcur.startswith(real_wt + os.sep):
                    raise WorkerError("unsafe_path", "parent escapes worktree: %s" % pref)
        full = os.path.join(wt, *segs)
        if os.path.islink(full):
            raise WorkerError("symlink_path", "target is a symlink: %s" % p)
        if spec["is_new"]:
            if os.path.lexists(full) or p in index_modes or p in head_modes:
                raise WorkerError("file_exists", "new file already exists: %s" % p)
            prefix = p + "/"
            if any(k.startswith(prefix) for k in index_modes) or any(k.startswith(prefix) for k in head_modes):
                raise WorkerError("unsafe_path", "target collides with tracked directory: %s" % p)
            est_size = spec["add_bytes"]
        else:
            if not os.path.lexists(full):
                raise WorkerError("missing_target", "target file does not exist: %s" % p)
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                raise WorkerError("special_mode", "target is not a regular file: %s" % p)
            if not os.path.realpath(full).startswith(real_wt + os.sep):
                raise WorkerError("unsafe_path", "target escapes worktree: %s" % p)
            est_size = max(0, st.st_size + spec["add_bytes"] - spec["del_bytes"])
        if est_size > W.MAX_BLOB and p not in outputs:
            raise WorkerError("oversize_file", "resulting file exceeds max blob size: %s" % p)


def _apply_validated_diff(wt, text, unit):
    lines = _extract_diff_lines(text)
    specs, patch = _parse_strict_diff(lines, unit["scope"])
    _validate_worktree_targets(wt, specs, W.declared_outputs(unit))
    try:
        W.git(wt, "apply", "--check", "-p1", "--whitespace=nowarn", stdin=patch)
    except W.GitError as e:
        raise WorkerError("patch_check_failed", "git apply --check failed: %s" % _sanitize_msg(str(e)))
    try:
        W.git(wt, "apply", "-p1", "--whitespace=nowarn", stdin=patch)
    except W.GitError as e:
        raise WorkerError("patch_apply_failed", "git apply failed: %s" % _sanitize_msg(str(e)))
    return [s["path"] for s in specs]


def _preflight_error_info(exc):
    msg = _sanitize_msg(str(exc))
    cat = getattr(exc, "category", None)
    if isinstance(cat, str) and _CODE_RE.match(cat):
        head, sep, tail = msg.partition(":")
        detail = tail.strip() if sep and head.strip() == cat and tail.strip() else msg
        return cat, detail
    if len(exc.args) >= 2 and isinstance(exc.args[0], str) and _CODE_RE.match(exc.args[0]):
        return exc.args[0], _sanitize_msg(str(exc.args[1]))
    head, sep, tail = msg.partition(":")
    if sep and _CODE_RE.match(head.strip()):
        return head.strip(), tail.strip() or msg
    low = msg.lower()
    if any(k in low for k in ("quota", "rate limit", "resource_exhausted", "429")):
        return "quota_exhausted", msg
    if any(k in low for k in ("auth", "login", "credential", "unauthorized", "401", "403")):
        return "auth_error", msg
    if "timed out" in low or "timeout" in low:
        return "timeout", msg
    return "preflight_error", msg


def _unit_timeout(unit):
    t = unit.get("timeout")
    if isinstance(t, (int, float)) and not isinstance(t, bool) and 1 <= t <= 3600:
        return float(t)
    return DEFAULT_INVOKE_TIMEOUT


def _verify_worktree_state(wt, ws):
    top = W.git(wt, "rev-parse", "--show-toplevel", ok=(0, 128))["stdout"].strip()
    if not top or os.path.realpath(top) != wt:
        raise WorkerError("worktree_error", "cwd is not the pinned worktree root")
    ref = W.git(wt, "symbolic-ref", "-q", "HEAD", ok=(0, 1))["stdout"].strip()
    if ref != "refs/heads/" + ws["branch"]:
        raise WorkerError("worktree_error", "worktree branch mismatch")
    if (W.git(wt, "cat-file", "-e", ws["base"] + "^{commit}", ok=(0, 128, 1))["rc"] != 0
            or W.git(wt, "merge-base", "--is-ancestor", ws["base"], "HEAD", ok=(0, 1))["rc"] != 0):
        raise WorkerError("worktree_error", "pinned base commit is not an ancestor of HEAD")


def _empty_state(started_at):
    return {
        "version": 1, "ok": False, "status": "running", "profile": PROFILE_NAME,
        "plan_id": None, "unit_id": None, "attempt": None, "kind": None,
        "role": None, "harness": None, "supervisor_commit": None, "profile_digest": None,
        "requested": {"role": None, "harness": None, "model": None, "effort": None},
        "selected": {"harness": None, "model": None, "model_label": None, "effort": None,
                     "executable": None, "version": None, "quota_group": None},
        "observed": {"init_model": None, "planner_model": None, "response_model": None,
                     "display_name": None, "agent": None, "permission_mode": None,
                     "num_turns": None, "tool_steps": None, "used_tools": None,
                     "used_subagents": None, "used_alternate": None},
        "session_id": None, "conversation_id": None, "elapsed_seconds": 0.0,
        "effective_timeout_seconds": None, "outcome": None, "category": None,
        "error": None, "files_applied": [], "checkpoint": None,
        "started_at": started_at, "finished_at": None,
    }


def main(argv):
    def fail_closed(category, message, rc=2):
        cat = _sanitize_code(category, "worker_error")
        msg = _sanitize_msg(message or cat)
        try:
            sys.stderr.write("profile_worker: %s: %s\n" % (cat, msg))
            sys.stderr.flush()
        except OSError:
            pass
        return rc

    if len(argv) != 2 or argv[0] != "--request" or not os.path.isabs(argv[1]):
        return fail_closed("invalid_arguments", "expected --request <abs_path>", rc=2)
    if os.path.islink(argv[1]):
        return fail_closed("invalid_request", "request path must not be a symlink", rc=2)
    req_path = os.path.realpath(argv[1])
    if not os.path.isfile(req_path) or os.path.basename(req_path) != "worker_request.json":
        return fail_closed("invalid_request", "request file missing or invalid", rc=2)
    inv_dir = os.path.dirname(req_path)
    t0 = time.monotonic()
    state = _empty_state(store.utc_now())

    try:
        req = store.read_json(req_path, None)
    except (ValueError, OSError):
        return fail_closed("invalid_request", "malformed worker_request.json", rc=2)
    if not isinstance(req, dict) or req.get("version") != 1:
        return fail_closed("invalid_request", "unsupported worker_request.json version", rc=2)
    str_keys = ("root", "plan_id", "unit_id", "kind", "profile", "supervisor_commit",
                "profile_digest", "role", "harness", "model", "effort", "branch",
                "base", "worktree", "inv_dir", "task_file", "task_sha256")
    for k in str_keys:
        if not isinstance(req.get(k), str) or not req[k]:
            return fail_closed("invalid_request", "missing or invalid request field: %s" % k, rc=2)
    attempt = req.get("attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        return fail_closed("invalid_request", "invalid attempt number", rc=2)
    if req["kind"] not in _ALLOWED_KINDS:
        return fail_closed("invalid_kind", "disallowed worker kind: %s" % _sanitize_msg(req["kind"]), rc=2)
    if req["profile"] != PROFILE_NAME:
        return fail_closed("profile_mismatch", "unexpected profile in request", rc=2)
    active_before = profile.active_profile()
    if active_before is not None and active_before != PROFILE_NAME:
        return fail_closed("profile_mismatch", "ambient profile conflicts with %s" % PROFILE_NAME, rc=2)

    with profile.use_profile(PROFILE_NAME):
        if profile.active_profile() != PROFILE_NAME:
            return fail_closed("profile_mismatch", "failed to activate profile %s" % PROFILE_NAME, rc=2)
        if not os.path.isabs(req["inv_dir"]) or os.path.realpath(req["inv_dir"]) != inv_dir:
            return fail_closed("containment_error", "request inv_dir does not match actual invocation directory", rc=2)
        if not os.path.isabs(req["root"]) or not os.path.isdir(req["root"]):
            return fail_closed("invalid_request", "invalid repository root", rc=2)
        real_root = os.path.realpath(req["root"])
        try:
            adir = paths.attempt_dir(real_root, req["plan_id"], req["unit_id"], attempt)
        except (paths.InvalidId, ValueError) as e:
            return fail_closed("invalid_request", str(e), rc=2)
        if (os.path.dirname(inv_dir) != os.path.realpath(os.path.join(adir, "inv"))
                or not os.path.basename(inv_dir).endswith("-" + req["kind"])):
            return fail_closed("containment_error", "invocation directory outside attempt inv root", rc=2)
        intent_path = os.path.join(inv_dir, "intent.json")
        if os.path.islink(intent_path) or not os.path.isfile(intent_path):
            return fail_closed("intent_mismatch", "missing or invalid intent.json", rc=2)

        def _build_checkpoint(ok_flag, cat_val, out_val, err_val, finished):
            return {
                "version": 1, "profile": PROFILE_NAME,
                "plan_id": state["plan_id"], "unit_id": state["unit_id"],
                "attempt": state["attempt"], "kind": state["kind"],
                "role": state["requested"]["role"], "harness": state["requested"]["harness"],
                "model": state["requested"]["model"], "effort": state["requested"]["effort"],
                "same_route_only": True, "fallback_allowed": False,
                "state": "completed" if ok_flag else "failed",
                "retry_same_route": (not ok_flag) and (cat_val in profile_recovery.RETRYABLE),
                "category": cat_val, "outcome": out_val, "reason": err_val,
                "session_id": state["session_id"], "elapsed_seconds": state["elapsed_seconds"],
                "time": finished,
            }

        def finalize(ok, category, outcome, message, files_applied=None):
            finished = store.utc_now()
            if not state["elapsed_seconds"]:
                state["elapsed_seconds"] = round(time.monotonic() - t0, 3)
            ok = bool(ok)
            cat_val = None if ok else _sanitize_code(category, "worker_error")
            out_val = "success" if ok else _sanitize_code(outcome, cat_val)
            err_val = None if ok else _sanitize_msg(message or cat_val)
            applied_list = list(files_applied or [])

            def _apply_state(ok_flag, c_val, o_val, e_val):
                state["ok"] = ok_flag
                state["status"] = "succeeded" if ok_flag else "failed"
                state["category"] = c_val
                state["outcome"] = o_val
                state["error"] = e_val
                state["files_applied"] = applied_list
                state["finished_at"] = finished
                chk = _build_checkpoint(ok_flag, c_val, o_val, e_val, finished)
                state["checkpoint"] = chk
                return chk

            chk = _apply_state(ok, cat_val, out_val, err_val)
            try:
                store.write_json_atomic(os.path.join(inv_dir, "profile_state.json"), state)
                store.write_json_atomic(os.path.join(inv_dir, "checkpoint.json"), chk)
            except Exception as persist_err:
                persist_msg = _sanitize_msg(str(persist_err)) or type(persist_err).__name__
                if ok:
                    ok = False
                    cat_val = "evidence_error"
                    out_val = "uncertain" if applied_list else "evidence_error"
                    err_val = _sanitize_msg(
                        "evidence persistence failed after atomic patch; worktree state uncertain: %s" % persist_msg
                        if applied_list else
                        "evidence persistence failed: %s" % persist_msg
                    )
                    chk = _apply_state(False, cat_val, out_val, err_val)
                    for fname, payload in (("profile_state.json", state), ("checkpoint.json", chk)):
                        try:
                            store.write_json_atomic(os.path.join(inv_dir, fname), payload)
                        except Exception:
                            pass
                else:
                    err_val = _sanitize_msg("%s (evidence persistence failed: %s)" % (err_val or cat_val, persist_msg))
                    chk = _apply_state(False, cat_val, out_val, err_val)

            term = {
                "type": "result", "subtype": "success" if ok else "error", "is_error": not ok,
                "profile": PROFILE_NAME, "role": state["role"], "harness": state["harness"],
                "requested_model": state["requested"]["model"], "requested_effort": state["requested"]["effort"],
                "selected_model": state["selected"]["model"], "selected_effort": state["selected"]["effort"],
                "model": state["observed"]["response_model"] or state["selected"]["model"] or state["requested"]["model"],
                "effort": state["selected"]["effort"] or state["requested"]["effort"],
                "observed_init_model": state["observed"]["init_model"],
                "observed_planner_model": state["observed"]["planner_model"],
                "observed_response_model": state["observed"]["response_model"],
                "observed_display_name": state["observed"]["display_name"],
                "session_id": state["session_id"], "conversation_id": state["session_id"],
                "elapsed_seconds": state["elapsed_seconds"], "category": state["category"],
                "outcome": state["outcome"], "files_applied": state["files_applied"],
                "checkpoint": chk,
            }
            try:
                sys.stdout.write(json.dumps(term, sort_keys=True) + "\n")
                sys.stdout.flush()
            except OSError:
                ok = False
            if not ok:
                try:
                    sys.stderr.write("profile_worker: %s: %s\n" % (state["category"] or "worker_error", state["error"] or "error"))
                    sys.stderr.flush()
                except OSError:
                    pass
            return 0 if ok else 1

        try:
            state.update({
                "plan_id": req["plan_id"], "unit_id": req["unit_id"], "attempt": attempt, "kind": req["kind"],
                "role": req["role"], "harness": req["harness"],
                "supervisor_commit": req["supervisor_commit"], "profile_digest": req["profile_digest"],
                "requested": {"role": req["role"], "harness": req["harness"],
                              "model": req["model"], "effort": req["effort"]},
            })
            store.write_json_atomic(os.path.join(inv_dir, "profile_state.json"), state)
            if (not os.path.isabs(req["task_file"]) or os.path.islink(req["task_file"])
                    or not os.path.isfile(req["task_file"])
                    or os.path.dirname(os.path.realpath(req["task_file"])) != inv_dir):
                raise WorkerError("containment_error", "task_file must be a regular file inside inv_dir")
            try:
                intent = store.read_json(intent_path, None)
            except ValueError:
                intent = None
            if not isinstance(intent, dict):
                raise WorkerError("intent_mismatch", "missing or malformed intent.json")
            real_wt = os.path.realpath(req["worktree"])
            for k in ("plan_id", "unit_id", "attempt", "kind", "profile", "supervisor_commit",
                      "profile_digest", "role", "harness", "model", "effort", "task_sha256"):
                if intent.get(k) != req[k]:
                    raise WorkerError("intent_mismatch", "intent mismatch on field: %s" % k)
            if not isinstance(intent.get("cwd"), str) or os.path.realpath(intent["cwd"]) != real_wt:
                raise WorkerError("intent_mismatch", "intent cwd does not match worktree")
            try:
                ap = approval.require_approval(real_root, req["plan_id"])
                plan = approval.effective_plan(real_root, req["plan_id"])
            except Exception as e:
                raise WorkerError("approval_error", _sanitize_msg(str(e)))
            approved_unit, binding, auth_role, route = _resolve_profile_route(plan, req["unit_id"])
            if isinstance(ap, dict):
                ap_profile = ap.get("profile") or ap.get("routing_profile")
                if ap_profile is not None and ap_profile != PROFILE_NAME:
                    raise WorkerError("profile_mismatch", "saved approval profile mismatch")
                ap_binding = ap.get("profile_binding")
                if isinstance(ap_binding, dict):
                    if (ap_binding.get("profile") != PROFILE_NAME
                            or ap_binding.get("supervisor_commit") != binding["supervisor_commit"]
                            or ap_binding.get("profile_digest") != binding["profile_digest"]):
                        raise WorkerError("binding_mismatch", "saved approval binding mismatch")
            if (binding["supervisor_commit"] != req["supervisor_commit"]
                    or binding["profile_digest"] != req["profile_digest"]
                    or auth_role != req["role"] or route.harness != req["harness"]
                    or route.model != req["model"] or route.effort != req["effort"]):
                raise WorkerError("binding_mismatch", "approved profile binding or route mismatch")
            st = approval.load_unit_state(real_root, req["plan_id"], req["unit_id"])
            if st["closure"].get("state") in approval.CLOSED_STATES or st["counters"]["attempts"] != attempt:
                raise WorkerError("state_mismatch", "unit is closed or attempt counter mismatch")
            ws = W.load_workspace(adir)
            expected_branch = "overseer/%s/%s/a%d" % (req["plan_id"], req["unit_id"], attempt)
            if (os.path.realpath(ws["worktree"]) != real_wt or os.path.realpath(os.getcwd()) != real_wt
                    or ws["branch"] != req["branch"] or ws["branch"] != expected_branch
                    or ws["base"] != req["base"]):
                raise WorkerError("worktree_error", "workspace metadata does not match pinned worktree")
            _verify_worktree_state(real_wt, ws)
            with open(req["task_file"], "r", encoding="utf-8", newline="") as f:
                prompt_text = f.read()
            if _sha256_text(prompt_text) != req["task_sha256"]:
                raise WorkerError("task_mismatch", "task file digest mismatch")
            if req["kind"] == "author" and prompt_text != build_author_task(approved_unit):
                raise WorkerError("task_mismatch", "author task does not match approved unit")
            _check_prompt_bytes(prompt_text)
            forbidden = (real_root, real_wt)
            with route_preflight.neutral_scratch_dir(prefix="zf1-agy-", forbidden=forbidden) as scratch_parent:
                preflight_cwd = route_preflight.make_neutral_child(scratch_parent, "preflight", forbidden=forbidden)
                model_cwd = route_preflight.make_neutral_child(scratch_parent, "model", forbidden=forbidden)
                try:
                    info = route_preflight.inspect_agy(
                        auth_role, base=None, timeout=PREFLIGHT_TIMEOUT,
                        cwd=preflight_cwd, forbidden=forbidden,
                    )
                except route_preflight.PreflightError as e:
                    cat, msg = _preflight_error_info(e)
                    raise WorkerError(cat, msg)
                if (not isinstance(info, dict) or info.get("role") != auth_role or info.get("harness") != route.harness
                        or info.get("model") != route.model or info.get("effort") != route.effort):
                    raise WorkerError("model_mismatch", "preflight route mismatch")
                state["selected"] = {
                    "harness": info.get("harness"), "model": info.get("model"),
                    "model_label": info.get("model_label"), "effort": info.get("effort"),
                    "executable": info.get("executable"), "version": info.get("version"),
                    "quota_group": info.get("selected_quota_group"),
                }
                route_preflight.verify_neutral_dir(model_cwd, forbidden=forbidden, require_empty=True)
                worker_env = route_preflight.sanitize_provider_env(E.worker_env(), forbidden=forbidden)
                try:
                    res = profile_transport.invoke_text(
                        info, prompt_text, cwd=model_cwd, env=worker_env, timeout=_unit_timeout(approved_unit)
                    )
                except route_preflight.PreflightError as e:
                    cat, msg = _preflight_error_info(e)
                    raise WorkerError(cat, msg)
                except (TimeoutError, subprocess.TimeoutExpired):
                    raise WorkerError("timeout", "provider invocation timed out")
                except Exception as e:
                    raise WorkerError("transport_error", "provider invocation failed: %s" % _sanitize_msg(str(e)))
            if isinstance(res, dict):
                sid = _sanitize_observed_str(res.get("session_id"))
                if sid:
                    state["session_id"] = sid
                    state["conversation_id"] = sid
                if _finite_number(res.get("elapsed_seconds")):
                    state["elapsed_seconds"] = res["elapsed_seconds"]
                if _finite_number(res.get("effective_timeout_seconds")):
                    state["effective_timeout_seconds"] = res["effective_timeout_seconds"]
                elif _finite_number(res.get("effective_timeout")):
                    state["effective_timeout_seconds"] = res["effective_timeout"]
                state["observed"] = {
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
            if not isinstance(res, dict) or res.get("ok") is not True:
                cat = _sanitize_code(res.get("category") if isinstance(res, dict) else None, "transport_error")
                out = _sanitize_code(res.get("outcome") if isinstance(res, dict) else None, cat)
                reason = res.get("finished_reason") if isinstance(res, dict) and isinstance(res.get("finished_reason"), str) else out
                raise WorkerError(cat, "transport failed (%s): %s" % (out, _sanitize_msg(reason)), outcome=out)
            if (res.get("outcome") != "success" or res.get("timed_out") is not False
                    or res.get("role") != auth_role or res.get("harness") != route.harness
                    or res.get("model") != route.model or res.get("effort") != route.effort
                    or res.get("used_tools") is not False or res.get("used_subagents") is not False
                    or res.get("used_alternate") is not False):
                raise WorkerError("policy_violation", "transport result failed identity or policy checks")
            for k, val in (
                ("session_id", state["session_id"]),
                ("observed_init_model", state["observed"]["init_model"]),
                ("observed_planner_model", state["observed"]["planner_model"]),
                ("observed_response_model", state["observed"]["response_model"]),
                ("observed_display_name", state["observed"]["display_name"]),
            ):
                if not isinstance(val, str) or not val.strip():
                    raise WorkerError("unverified_identity", "missing observed transport field: %s" % k)
            if not isinstance(res.get("text"), str) or not res["text"].strip():
                raise WorkerError("empty_response", "empty model response text")
            applied = _apply_validated_diff(real_wt, res["text"], approved_unit)
            return finalize(True, None, "success", None, files_applied=applied)
        except WorkerError as e:
            return finalize(False, e.category, e.outcome, e.message)
        except route_preflight.PreflightError as e:
            cat, msg = _preflight_error_info(e)
            return finalize(False, cat, cat, msg)
        except Exception as e:
            return finalize(False, "worker_error", "worker_error", _sanitize_msg(str(e)))
