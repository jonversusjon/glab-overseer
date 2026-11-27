"""Profiled zf1-annot author/fixer dispatch, strict text worker, and atomic Git diff application."""
import hashlib
import json
import os
import posixpath
import re
import stat
import sys
import time

from . import approval, env as E, execution as X, paths, profile, profile_transport, route_preflight, routes, store, workspace as W

PROFILE_NAME = "zf1-annot"
DEFAULT_INVOKE_TIMEOUT = 600
PREFLIGHT_TIMEOUT = 30
MAX_PROMPT_BYTES = 120000
_ALLOWED_KINDS = ("author", "fixer")
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?: .*)?$")
_INDEX_RE = re.compile(r"^index ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})(?: (100644|100755))?$")
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_RETRYABLE_CATEGORIES = frozenset((
    "quota_exhausted", "rate_limited", "auth_error", "timeout", "watchdog_error",
    "cli_error", "cli_error_unattributed", "transport_error", "network_error",
    "transient_error", "preflight_error",
))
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
    cleaned = " ".join("".join(c if 32 <= ord(c) < 127 else " " for c in msg).split())
    return cleaned[:300]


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
    with open(tmp, "w", encoding="utf-8") as f:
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


def _launch_profiled(root, plan_id, uid, n, kind, binding, role, route, ws, wt, task_text):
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
        return [py_exe, "-I", entry, "--request", os.path.realpath(req_path)], None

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
    return _launch_profiled(root, plan_id, uid, n, "author", binding, role, route, ws, wt, task_text)


def dispatch_fixer(root, plan_id, unit, prompt):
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
    return _launch_profiled(root, plan_id, uid, n, "fixer", binding, role, route, ws, wt, task_text)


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
    ordered = sorted(s["path"] for s in specs)
    for a, b in zip(ordered, ordered[1:]):
        if b.startswith(a + "/"):
            raise WorkerError("unsafe_path", "conflicting file and directory paths: %s" % a)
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
    if len(exc.args) >= 2 and isinstance(exc.args[0], str) and _CODE_RE.match(exc.args[0]):
        return exc.args[0], _sanitize_msg(str(exc.args[1]))
    msg = _sanitize_msg(str(exc))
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
    if len(argv) != 2 or argv[0] != "--request" or not os.path.isabs(argv[1]):
        sys.stderr.write("profile_worker: invalid_arguments: expected --request <abs_path>\n")
        return 2
    req_path = os.path.realpath(argv[1])
    if not os.path.isfile(req_path) or os.path.basename(req_path) != "worker_request.json":
        sys.stderr.write("profile_worker: invalid_request: request file missing or invalid\n")
        return 2
    inv_dir = os.path.dirname(req_path)
    t0 = time.monotonic()
    state = _empty_state(store.utc_now())

    def finalize(ok, category, outcome, message, files_applied=None):
        finished = store.utc_now()
        if not state["elapsed_seconds"]:
            state["elapsed_seconds"] = round(time.monotonic() - t0, 3)
        state["ok"] = bool(ok)
        state["status"] = "succeeded" if ok else "failed"
        state["category"] = None if ok else category
        state["outcome"] = "success" if ok else (outcome or category)
        state["error"] = None if ok else _sanitize_msg(message or category)
        state["files_applied"] = list(files_applied or [])
        state["finished_at"] = finished
        chk = {
            "version": 1, "profile": PROFILE_NAME,
            "plan_id": state["plan_id"], "unit_id": state["unit_id"],
            "attempt": state["attempt"], "kind": state["kind"],
            "role": state["requested"]["role"], "harness": state["requested"]["harness"],
            "model": state["requested"]["model"], "effort": state["requested"]["effort"],
            "same_route_only": True, "fallback_allowed": False,
            "state": "completed" if ok else "failed",
            "retry_same_route": (not ok) and (state["category"] in _RETRYABLE_CATEGORIES),
            "category": state["category"], "outcome": state["outcome"], "reason": state["error"],
            "session_id": state["session_id"], "elapsed_seconds": state["elapsed_seconds"],
            "time": finished,
        }
        state["checkpoint"] = chk
        store.write_json_atomic(os.path.join(inv_dir, "checkpoint.json"), chk)
        store.write_json_atomic(os.path.join(inv_dir, "profile_state.json"), state)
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
        sys.stdout.write(json.dumps(term, sort_keys=True) + "\n")
        sys.stdout.flush()
        if not ok:
            sys.stderr.write("profile_worker: %s: %s\n" % (state["category"], state["error"]))
            sys.stderr.flush()
        return 0 if ok else 1

    try:
        try:
            req = store.read_json(req_path, None)
        except ValueError:
            raise WorkerError("invalid_request", "malformed worker_request.json")
        if not isinstance(req, dict) or req.get("version") != 1:
            raise WorkerError("invalid_request", "unsupported worker_request.json version")
        str_keys = ("root", "plan_id", "unit_id", "kind", "profile", "supervisor_commit",
                    "profile_digest", "role", "harness", "model", "effort", "branch",
                    "base", "worktree", "inv_dir", "task_file", "task_sha256")
        for k in str_keys:
            if not isinstance(req.get(k), str) or not req[k]:
                raise WorkerError("invalid_request", "missing or invalid request field: %s" % k)
        attempt = req.get("attempt")
        if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
            raise WorkerError("invalid_request", "invalid attempt number")
        if req["kind"] not in _ALLOWED_KINDS:
            raise WorkerError("invalid_kind", "disallowed worker kind: %s" % _sanitize_msg(req["kind"]))
        if req["profile"] != PROFILE_NAME:
            raise WorkerError("profile_mismatch", "unexpected profile in request")
        state.update({
            "plan_id": req["plan_id"], "unit_id": req["unit_id"], "attempt": attempt, "kind": req["kind"],
            "role": req["role"], "harness": req["harness"],
            "supervisor_commit": req["supervisor_commit"], "profile_digest": req["profile_digest"],
            "requested": {"role": req["role"], "harness": req["harness"],
                          "model": req["model"], "effort": req["effort"]},
        })
        store.write_json_atomic(os.path.join(inv_dir, "profile_state.json"), state)
        if not os.path.isabs(req["inv_dir"]) or os.path.realpath(req["inv_dir"]) != inv_dir:
            raise WorkerError("containment_error", "request inv_dir does not match actual invocation directory")
        if not os.path.isabs(req["root"]) or not os.path.isdir(req["root"]):
            raise WorkerError("invalid_request", "invalid repository root")
        real_root = os.path.realpath(req["root"])
        adir = paths.attempt_dir(real_root, req["plan_id"], req["unit_id"], attempt)
        if (os.path.dirname(inv_dir) != os.path.realpath(os.path.join(adir, "inv"))
                or not os.path.basename(inv_dir).endswith("-" + req["kind"])):
            raise WorkerError("containment_error", "invocation directory outside attempt inv root")
        if (not os.path.isabs(req["task_file"]) or os.path.islink(req["task_file"])
                or not os.path.isfile(req["task_file"])
                or os.path.dirname(os.path.realpath(req["task_file"])) != inv_dir):
            raise WorkerError("containment_error", "task_file must be a regular file inside inv_dir")
        intent_path = os.path.join(inv_dir, "intent.json")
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
        active = profile.active_profile()
        if active not in (None, PROFILE_NAME):
            raise WorkerError("profile_mismatch", "ambient profile conflicts with %s" % PROFILE_NAME)
        try:
            approval.require_approval(real_root, req["plan_id"])
            plan = approval.effective_plan(real_root, req["plan_id"])
        except Exception as e:
            raise WorkerError("approval_error", _sanitize_msg(str(e)))
        approved_unit, binding, auth_role, route = _resolve_profile_route(plan, req["unit_id"])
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
        with open(req["task_file"], "r", encoding="utf-8") as f:
            prompt_text = f.read()
        if _sha256_text(prompt_text) != req["task_sha256"]:
            raise WorkerError("task_mismatch", "task file digest mismatch")
        if req["kind"] == "author" and prompt_text != build_author_task(approved_unit):
            raise WorkerError("task_mismatch", "author task does not match approved unit")
        _check_prompt_bytes(prompt_text)
        try:
            info = route_preflight.inspect_agy(auth_role, base=None, timeout=PREFLIGHT_TIMEOUT)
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
        model_cwd = os.path.join(inv_dir, "model_cwd")
        if os.path.lexists(model_cwd):
            raise WorkerError("containment_error", "isolated model_cwd already exists")
        os.mkdir(model_cwd, 0o700)
        res = profile_transport.invoke_text(
            info, prompt_text, cwd=model_cwd, env=E.worker_env(), timeout=_unit_timeout(approved_unit)
        )
        if isinstance(res, dict):
            if isinstance(res.get("session_id"), str) and res["session_id"]:
                state["session_id"] = res["session_id"]
                state["conversation_id"] = res["session_id"]
            if isinstance(res.get("elapsed_seconds"), (int, float)):
                state["elapsed_seconds"] = res["elapsed_seconds"]
            if isinstance(res.get("effective_timeout_seconds"), (int, float)):
                state["effective_timeout_seconds"] = res["effective_timeout_seconds"]
            elif isinstance(res.get("effective_timeout"), (int, float)):
                state["effective_timeout_seconds"] = res["effective_timeout"]
            state["observed"] = {
                "init_model": res.get("observed_init_model"),
                "planner_model": res.get("observed_planner_model"),
                "response_model": res.get("observed_response_model"),
                "display_name": res.get("observed_display_name"),
                "agent": res.get("agent"), "permission_mode": res.get("permission_mode"),
                "num_turns": res.get("num_turns"), "tool_steps": res.get("tool_steps"),
                "used_tools": res.get("used_tools"), "used_subagents": res.get("used_subagents"),
                "used_alternate": res.get("used_alternate"),
            }
        if not isinstance(res, dict) or res.get("ok") is not True:
            cat = res.get("category") if isinstance(res, dict) and isinstance(res.get("category"), str) and res["category"] else "transport_error"
            out = res.get("outcome") if isinstance(res, dict) and isinstance(res.get("outcome"), str) and res["outcome"] else cat
            reason = res.get("finished_reason") if isinstance(res, dict) and isinstance(res.get("finished_reason"), str) else out
            raise WorkerError(cat, "transport failed (%s): %s" % (out, _sanitize_msg(reason)), outcome=out)
        if (res.get("outcome") != "success" or res.get("timed_out") is not False
                or res.get("role") != auth_role or res.get("harness") != route.harness
                or res.get("model") != route.model or res.get("effort") != route.effort
                or res.get("used_tools") is not False or res.get("used_subagents") is not False
                or res.get("used_alternate") is not False):
            raise WorkerError("policy_violation", "transport result failed identity or policy checks")
        for k in ("session_id", "observed_init_model", "observed_planner_model",
                  "observed_response_model", "observed_display_name"):
            if not isinstance(res.get(k), str) or not res[k].strip():
                raise WorkerError("unverified_identity", "missing observed transport field: %s" % k)
        if not isinstance(res.get("text"), str) or not res["text"].strip():
            raise WorkerError("empty_response", "empty model response text")
        applied = _apply_validated_diff(real_wt, res["text"], approved_unit)
        return finalize(True, None, "success", None, files_applied=applied)
    except WorkerError as e:
        return finalize(False, e.category, e.outcome, e.message)
    except Exception as e:
        return finalize(False, "worker_error", "worker_error", _sanitize_msg(str(e)))
