"""CLI adapters: argv builders, prompt transport, result parsers, failure classifier.

Supported envelope: the output shapes measured for `claude -p --output-format
json` (event array) and `agy -p --output-format json` (one object). Anything
else parses as not ok. Quota and auth signatures are provisional until a real
sanitized failure confirms them.
"""
import json
import os
import re
import tempfile

from . import env as E

FAMILIES = ("claude", "google")
BINARY = {"claude": "claude", "google": "agy"}
# A harness is the CLI that runs a model; it defaults to the family's own binary. Family claude
# with harness agy is a Claude model served through agy.
HARNESSES = ("claude", "agy", "codex")
HARNESS_FAMILY = {"claude": "claude", "agy": "google", "codex": "openai"}
# codex serves the OpenAI family and runs only under a named routing profile; it is not a host family.
CODEX_FAMILY = "openai"
CODEX_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")


def _harness(family, harness):
    h = BINARY[family] if harness is None else harness
    if h not in HARNESSES:
        raise ValueError("unknown harness %r" % (harness,))
    return h

QUOTA, AUTH, TRANSIENT, CONFIG, UNKNOWN = "QUOTA", "AUTH", "TRANSIENT", "CONFIG", "UNKNOWN"

# (class, name, regex, provisional). Checked in this order; first match wins,
# so a specific QUOTA or AUTH phrase beats a bare 429 in the same text.
SIGNATURES = [
    (CONFIG, "binary-missing", r"command not found|not executable", False),
    (CONFIG, "invalid-model", r"(invalid|unknown|unsupported|unrecognized) model|model\b[^\n]{0,60}\b(is invalid|invalid|not found|does not exist|not supported|unsupported|unknown)\b", False),
    (QUOTA, "usage-limit", r"usage limit (reached|exceeded)|(5-hour|weekly|daily|monthly) limit reached|you(?:'ve| have) hit your (usage )?limit", True),
    (QUOTA, "quota-exhausted", r"quota (exceeded|exhausted)|exceeded your (current )?quota|out of (credits|usage)", True),
    (AUTH, "login-required", r"please (run )?/?login|please log in|not logged in|login required|run [`']?(claude|agy) (auth )?login", True),
    (AUTH, "invalid-credentials", r"invalid (authentication )?credentials|authentication[_ ]error|oauth token (has )?expired", True),
    (TRANSIENT, "http-429", r"\b429\b", False),
    (TRANSIENT, "http-529", r"\b529\b", False),
    (TRANSIENT, "overloaded", r"overloaded", False),
    (TRANSIENT, "rate-limit", r"rate[ _-]?limit", False),
    (TRANSIENT, "service-unavailable", r"\b50[234]\b|service unavailable|temporarily unavailable|econnreset|connection reset", False),
]
_COMPILED = [(c, n, re.compile(p, re.I), prov) for c, n, p, prov in SIGNATURES]
# Checked before SIGNATURES for the codex harness only: a 401 or an account that is not signed in is AUTH,
# which the shared list would otherwise leave to a bare status code.
CODEX_SIGNATURES = [
    (AUTH, "codex-login-required", r"run [`']?codex login|codex login (is )?required|sign in with chatgpt", True),
    (AUTH, "http-401", r"\b401\b|unauthori[sz]ed", True),
]
_CODEX_COMPILED = [(c, n, re.compile(p, re.I), prov) for c, n, p, prov in CODEX_SIGNATURES]


def classify_failure(family, rc, stdout, stderr, harness=None):
    """Return (class, signature) where signature is {"name", "provisional"} or None.

    The signatures are shared by every harness; `harness` is only validated. The codex harness (family
    "openai") also matches the extra signatures in CODEX_SIGNATURES."""
    codex = harness == "codex" or family == CODEX_FAMILY
    if family not in FAMILIES and not (codex and family in (CODEX_FAMILY, None, "claude", "google")):
        raise ValueError("unknown family %r" % (family,))
    if not codex:
        _harness(family, harness)
    if rc is None:
        return UNKNOWN, {"name": "timeout", "provisional": False}
    text = "%s\n%s" % (stdout or "", stderr or "")
    if rc == 127:
        text += "\ncommand not found"
    for cls, name, rx, prov in (_CODEX_COMPILED if codex else ()):
        if rx.search(text):
            return cls, {"name": name, "provisional": prov}
    for cls, name, rx, prov in _COMPILED:
        if rx.search(text):
            return cls, {"name": name, "provisional": prov}
    return UNKNOWN, None


def extract_json(text):
    """Return a JSON object from raw or fenced text, else None."""
    if not isinstance(text, str):
        return None
    candidates = [text.strip()]
    candidates += [m.group(1) for m in re.finditer(r"```(?:json)?[ \t]*\n(.*?)```", text, re.S | re.I)]
    for c in candidates:
        try:
            v = json.loads(c)
        except ValueError:
            continue
        if isinstance(v, dict):
            return v
    return None


def _result(ok, family, rc, **kw):
    r = {"ok": ok, "family": family, "rc": rc, "text": None, "session_id": None, "num_turns": None,
         "usage": None, "api_key_source": None, "structured": None, "structured_native": False,
         "classification": None,
         "signature": None, "reason": None}
    r.update(kw)
    return r


def _fail(family, rc, stdout, stderr, reason, **kw):
    cls, sig = classify_failure(family, rc, kw.pop("classify_text", stdout), stderr)
    return _result(False, family, rc, classification=cls, signature=sig, reason=reason, **kw)


def _str_or_none(v):
    return v if isinstance(v, str) else None


def _int_or_none(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def parse_claude(rc, stdout, stderr):
    try:
        data = json.loads(stdout)
    except (TypeError, ValueError):
        return _fail("claude", rc, stdout or "", stderr, "stdout is not JSON")
    events = [data] if isinstance(data, dict) else data
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        return _fail("claude", rc, "", stderr, "output is not an event array or object")
    inits = [e for e in events if e.get("type") == "system" and e.get("subtype") == "init"]
    results = [e for e in events if e.get("type") == "result"]
    declared = [e["apiKeySource"] for e in inits if "apiKeySource" in e]
    bad = [v for v in declared if v != "none"]
    source = bad[0] if bad else (declared[0] if declared else None)
    extra = {"api_key_source": source if isinstance(source, str) else None}
    if bad:
        return _result(False, "claude", rc, classification=CONFIG, reason="apiKeySource is not 'none'",
                       signature={"name": "api-key-billing", "provisional": False}, **extra)
    if not results:
        return _fail("claude", rc, "", stderr, "no result event", **extra)
    res = results[-1]
    text = res.get("result")
    status = res.get("api_error_status")
    if res.get("is_error") is not False or res.get("subtype") != "success" or rc != 0 or not isinstance(text, str):
        ctext = "%s %s" % (text if isinstance(text, str) else "", status if status is not None else "")
        return _fail("claude", rc, "", stderr, "result event is not a success", classify_text=ctext,
                     text=_str_or_none(text), session_id=_str_or_none(res.get("session_id")), **extra)
    structured = None
    native = isinstance(res.get("structured_output"), dict)
    if "structured_output" in res:
        structured = res["structured_output"] if native else None
    else:
        structured = extract_json(text)
    init_sid = inits[0].get("session_id") if inits else None
    return _result(True, "claude", rc, text=text, structured=structured, structured_native=native,
                   session_id=_str_or_none(res.get("session_id")) or _str_or_none(init_sid),
                   num_turns=_int_or_none(res.get("num_turns")),
                   usage=res["usage"] if isinstance(res.get("usage"), dict) else None, **extra)


def parse_agy(rc, stdout, stderr, family="google"):
    try:
        data = json.loads(stdout)
    except (TypeError, ValueError):
        return _fail(family, rc, stdout or "", stderr, "stdout is not JSON")
    if not isinstance(data, dict):
        return _fail(family, rc, "", stderr, "output is not one object")
    text = data.get("response")
    if data.get("status") != "SUCCESS" or rc != 0 or not isinstance(text, str):
        return _fail(family, rc, "", stderr, "status is not SUCCESS",
                     classify_text="%s %s" % (data.get("status"), text if isinstance(text, str) else ""),
                     text=_str_or_none(text), session_id=_str_or_none(data.get("conversation_id")))
    native = isinstance(data.get("structured_output"), dict)
    if "structured_output" in data:
        structured = data["structured_output"] if native else None
    else:
        structured = extract_json(text)
    return _result(True, family, rc, text=text, structured=structured, structured_native=native,
                   session_id=_str_or_none(data.get("conversation_id")),
                   num_turns=_int_or_none(data.get("num_turns")),
                   usage=data["usage"] if isinstance(data.get("usage"), dict) else None)


def parse_codex(rc, stdout, stderr):
    """Parse `codex exec --json` output (one JSON event per line).

    ok needs rc 0, a thread.started, a turn.completed, no error / turn.failed event and an agent_message.
    `text` is the last agent message, `session_id` the thread id, `usage` the turn.completed usage."""
    events, bad = [], 0
    for line in (stdout or "").splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if isinstance(e, dict):
            events.append(e)
        else:
            bad += 1
    sid = next((e.get("thread_id") for e in events if e.get("type") == "thread.started"
                and isinstance(e.get("thread_id"), str)), None)
    messages = [e["item"]["text"] for e in events if e.get("type") == "item.completed"
                and isinstance(e.get("item"), dict) and e["item"].get("type") == "agent_message"
                and isinstance(e["item"].get("text"), str)]
    done = [e for e in events if e.get("type") == "turn.completed"]
    problems = []
    for e in events:
        if e.get("type") == "error" and isinstance(e.get("message"), str):
            problems.append(e["message"])
        elif e.get("type") == "turn.failed":
            err = e.get("error")
            problems.append(err.get("message") if isinstance(err, dict) and isinstance(err.get("message"), str)
                            else "turn failed")
    usage = done[-1].get("usage") if done and isinstance(done[-1].get("usage"), dict) else None
    extra = {"session_id": sid, "text": messages[-1] if messages else None, "usage": usage}
    if problems or rc != 0 or not done or not messages or not sid:
        if problems:
            reason = "codex reported a failure"
        elif rc != 0:
            reason = "codex exited %s" % rc
        else:
            reason = "no completed turn with an agent message" if events else "stdout is not a JSONL event stream"
        cls, sig = classify_failure(CODEX_FAMILY, rc, "\n".join(problems), stderr, harness="codex")
        return _result(False, CODEX_FAMILY, rc, classification=cls, signature=sig, reason=reason, **extra)
    return _result(True, CODEX_FAMILY, rc, **extra)


def parse_result(family, rc, stdout, stderr, harness=None):
    if harness == "codex":
        return parse_codex(rc, stdout, stderr)
    if _harness(family, harness) == "agy":
        return parse_agy(rc, stdout, stderr, family)
    return parse_claude(rc, stdout, stderr)


# ---- argv and prompt transport --------------------------------------------

def schema_arg(schema):
    return json.dumps(schema, separators=(",", ":"))


def build_argv(family, model, prompt=None, schema=None, harness=None, effort=None):
    """Full argv. `prompt` None means the prompt arrives on stdin (claude only).

    agy's `-p` consumes the next argument as the prompt, so the prompt must come
    right after it and no flag may follow `-p` directly. `--json-schema` takes
    inline compact JSON for both families. `effort` (claude harness only, from a named routing profile)
    adds `--effort`; agy carries its effort in the model id and codex has its own builder.
    """
    if not isinstance(model, str) or not model:
        raise ValueError("a model is required for %s invocations" % (family,))
    h = _harness(family, harness) if family in BINARY else None
    if family == "claude" and h == "claude":
        argv = ["claude", "-p", "--permission-mode", "auto", "--model", model]
        argv += ["--effort", effort] if effort is not None else []
        argv += ["--output-format", "json"]
        argv += ["--json-schema", schema_arg(schema)] if schema is not None else []
        return argv + ([prompt] if prompt is not None else [])
    if family in BINARY and h == "agy":
        if not isinstance(prompt, str) or not prompt:
            raise ValueError("agy needs the prompt as the value of -p")
        argv = ["agy", "-p", prompt, "--model", model]
        argv += ["--dangerously-skip-permissions", "--sandbox", "--output-format", "json"]
        return argv + (["--json-schema", schema_arg(schema)] if schema is not None else [])
    raise ValueError("unknown family %r" % (family,))


def build_codex_argv(model, effort, worktree, git_common_dir, sandbox="workspace-write"):
    """`codex exec` for an author or fixer; the prompt arrives on stdin (the trailing `-`).

    `-a never` is a top-level codex flag and goes before `exec`. The author sandbox is workspace-write on
    the worktree; its git metadata lives in the project's .git, outside the worktree, so that directory is
    added as writable (a commit needs it). A reviewer runs `read-only` in an empty scratch directory and
    needs no extra directory. Flags verified against `codex exec --help` of codex-cli 0.172.0
    (tests/fixtures/named_profiles/codex_exec_help.txt)."""
    if sandbox not in ("workspace-write", "read-only"):
        raise ValueError("codex sandbox must be workspace-write or read-only")
    for what, v in (("model", model), ("effort", effort), ("worktree", worktree)):
        if not isinstance(v, str) or not v:
            raise ValueError("a %s is required for a codex invocation" % what)
    if sandbox == "workspace-write" and not (isinstance(git_common_dir, str) and git_common_dir):
        raise ValueError("a git common dir is required for a codex author invocation")
    if effort not in CODEX_EFFORTS:
        raise ValueError("unknown codex effort %r" % (effort,))
    argv = ["codex", "-a", "never", "exec", "--json", "--skip-git-repo-check", "--model", model,
            "-c", 'model_reasoning_effort="%s"' % effort, "--sandbox", sandbox]
    if sandbox == "workspace-write":
        argv += ["--add-dir", git_common_dir]
    return argv + ["-C", worktree, "-"]


def prepare_codex(role, model, effort, task_text, cwd, git_common_dir, task_dir=None, schema=None):
    """Write `<task_dir>/task.md` and return the codex invocation (prompt pointer on stdin).

    role `author` (workspace-write, git dir added) or `reviewer` (read-only; `schema` goes in the prompt,
    since `codex exec` has no inline schema flag)."""
    if role not in ("author", "reviewer"):
        raise ValueError("role must be author or reviewer")
    if not os.path.isdir(cwd):
        raise ValueError("working directory %r does not exist" % (cwd,))
    text = task_text
    if role == "reviewer" and schema is not None:
        text += "\n\nReply with one JSON object matching this JSON schema:\n" + schema_arg(schema)
    prompt_file = _task_path(cwd, task_dir)
    argv = build_codex_argv(model, effort, cwd, git_common_dir,
                            sandbox="workspace-write" if role == "author" else "read-only")
    os.makedirs(os.path.dirname(prompt_file), exist_ok=True)
    with open(prompt_file, "x", encoding="utf-8") as f:
        f.write(text)
    return {"argv": argv, "stdin": pointer(prompt_file), "transport": "stdin", "prompt_file": prompt_file,
            "schema_flag": False, "cwd": cwd}


# Profile-only: a reviewer whose model is not offered to the account. The shared signatures call some of
# these CONFIG and others UNKNOWN; under a routing profile every one of them advances the review chain.
MODEL_UNAVAILABLE = re.compile(
    r"may not exist or you may not have access|"
    r"model\b[^\n]{0,80}\b(not (found|offered|available|accessible|supported)|unavailable|does not exist|"
    r"is invalid|invalid|unsupported|unknown|no access)\b|"
    r"\b(unknown|invalid|unsupported|unrecognized|unavailable) model\b|"
    r"\bno access to (the )?model\b", re.I)


def model_unavailable(stdout, stderr):
    """True when the output says the requested model is not offered, not found or not accessible."""
    return MODEL_UNAVAILABLE.search("%s\n%s" % (stdout or "", stderr or "")) is not None


def _probe_flag(survey, family, key, harness=None):
    """True only for a recorded True probe made with the CLI path and version the survey sees now.

    A non-default harness reads the probe recorded for the family that harness belongs to."""
    if not isinstance(survey, dict):
        return False
    family = HARNESS_FAMILY[_harness(family, harness)]
    if family not in BINARY:  # codex is not a host family and has no recorded transport probe
        return False
    t = survey.get("transport")
    entry = t.get(family) if isinstance(t, dict) else None
    tools = survey.get("tools")
    cur = tools.get(BINARY[family]) if isinstance(tools, dict) else None
    if not (isinstance(entry, dict) and entry.get(key) is True and isinstance(cur, dict)):
        return False
    return all(isinstance(entry.get(k), str) and entry.get(k) == cur.get(k) for k in ("path", "version"))


def pointer(task_path):
    return "Read the file %s and follow it exactly." % task_path


def _task_path(cwd, task_dir):
    """`<task_dir>/task.md`, absolute. The directory must be outside cwd and hold no task yet."""
    if not task_dir:
        raise ValueError("file transport needs task_dir (a fresh directory outside the working directory)")
    td, wd = os.path.realpath(task_dir), os.path.realpath(cwd)
    if os.path.commonpath([td, wd]) == wd:
        raise ValueError("task_dir %r is inside the working directory" % (task_dir,))
    path = os.path.join(td, "task.md")
    if os.path.lexists(path):
        raise ValueError("%s already exists; each invocation owns a fresh task_dir" % path)
    return path


def prepare(family, role, model, task_text, cwd, task_dir=None, survey=None, schema=None,
            transport=None, schema_flag=None, harness=None, effort=None):
    """Write `<task_dir>/task.md` (file transport) and return the invocation.

    Nothing is written into `cwd`. The prompt pointer names the task file's absolute path.

    `transport` and `schema_flag` override what the survey's probes allow
    (the probes themselves use the overrides). agy always uses the file
    transport. The schema goes in the prompt unless the survey recorded a
    passing `--json-schema` probe.
    """
    if role not in ("author", "reviewer"):
        raise ValueError("role must be author or reviewer")
    if not os.path.isdir(cwd):
        raise ValueError("working directory %r does not exist" % (cwd,))
    h = _harness(family, harness)
    if transport is None:
        transport = "stdin" if h == "claude" and _probe_flag(survey, family, "stdin", h) else "file"
    if transport not in ("file", "stdin") or (transport == "stdin" and h != "claude"):
        raise ValueError("transport %r is not supported for %s" % (transport, family))
    use_flag = False
    text = task_text
    if role == "reviewer" and schema is not None:
        use_flag = _probe_flag(survey, family, "schema", h) if schema_flag is None else schema_flag
        if not use_flag:
            text += "\n\nReply with one JSON object matching this JSON schema:\n" + schema_arg(schema)
    prompt_file = _task_path(cwd, task_dir) if transport == "file" else None
    argv = build_argv(family, model, pointer(prompt_file) if prompt_file else None,
                      schema if use_flag else None, harness=h, effort=effort)
    if prompt_file:
        os.makedirs(os.path.dirname(prompt_file), exist_ok=True)
        with open(prompt_file, "x", encoding="utf-8") as f:
            f.write(text)
    return {"argv": argv, "stdin": text if transport == "stdin" else None, "transport": transport,
            "prompt_file": prompt_file, "schema_flag": use_flag, "cwd": cwd}


# ---- transport probes -------------------------------------------------------

PROBE_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


def _call(family, inv, env, timeout, harness=None):
    r = E.run_tool(inv["argv"], env, timeout, cwd=inv["cwd"], stdin=inv["stdin"])
    if r["timed_out"]:
        return "unknown", None
    return None, parse_result(family, r["rc"], r["stdout"], r["stderr"], harness=harness)


def probe_transport(family, cwd, env, model=None, timeout=180, harness=None):
    """One real call for stdin and one for --json-schema. Values: True, False, "unknown",
    or "unsupported" (agy has no stdin transport, so that call is not made). `harness` (named routing
    profiles only) names the CLI when it is not the family's own, e.g. a Claude model served through agy."""
    out = {}
    if family == "claude" and harness in (None, "claude"):
        inv = prepare(family, "author", model, "Reply with exactly the text PROBE-OK and nothing else.",
                      cwd, transport="stdin")
        state, res = _call(family, inv, env, timeout)
        out["stdin"] = state or bool(res["ok"] and "PROBE-OK" in res["text"])
    else:
        out["stdin"] = "unsupported"
    with tempfile.TemporaryDirectory(prefix="ovr-task-") as task_dir:
        inv = prepare(family, "reviewer", model, 'Set the field "answer" to the word ok.', cwd,
                      task_dir=task_dir, schema=PROBE_SCHEMA, transport="file", schema_flag=True, harness=harness)
        state, res = _call(family, inv, env, timeout, harness)
    # The flag works when the CLI itself returns a schema-valid structured_output.
    # The value is not judged: measured models sometimes nest JSON text in it.
    out["schema"] = state or bool(res["ok"] and res["structured_native"]
                                  and isinstance(res["structured"].get("answer"), str))
    return out
