"""Host survey (`survey`) and transport probes (`probe-transport`).

Each external query runs under a timeout. A timeout is recorded as
"unknown", never as absent. Without --probe-auth no model is called.
"""
import os
import platform
import sys
import tempfile

from . import adapters, env as E, models, paths, profile, profile_probes, store

QUERY_TIMEOUT = 20
PROBE_TIMEOUT = 180
TOOLS = ("claude", "agy", "gh", "git", "sbatch", "squeue", "scontrol", "sacct", "sinfo")
PROFILE_TOOLS = ("agy", "gh", "git", "sbatch", "squeue", "scontrol", "sacct", "sinfo")
SLURM_TOOLS = ("sbatch", "squeue", "scontrol", "sacct", "sinfo")
UNKNOWN = "unknown"
KEY_WARNING = ("LLM API-key variables are present; `claude` bills a present key instead of the "
               "subscription. Worker environments exclude them.")


def _query(argv, env, timeout):
    """Run a query; return (status, result) with status ok, failed or unknown (timeout)."""
    r = E.run_tool(argv, env, timeout)
    if r["timed_out"]:
        return UNKNOWN, r
    return ("ok" if r["rc"] == 0 else "failed"), r


def _version(path, env, timeout):
    st, r = _query([path, "--version"], env, timeout)
    if st == UNKNOWN:
        return UNKNOWN
    lines = r["stdout"].strip().splitlines() or r["stderr"].strip().splitlines()
    return lines[0][:200] if st == "ok" and lines else None


def parse_partitions(text):
    out = []
    for line in text.splitlines():
        f = line.strip().split("|")
        if len(f) == 3 and f[0]:
            out.append({"name": f[0].rstrip("*"), "time_limit": f[1], "availability": f[2]})
    return out


def _slurm(found, env, base, timeout):
    info = {"in_allocation": bool(base.get("SLURM_JOB_ID")), "partitions": None}
    if E.slurm_disabled(base):
        info.update(usable=False, reason="OVERSEER_DISABLE_SLURM is set")
        return info
    missing = [t for t in SLURM_TOOLS if t not in found]
    if missing:
        info.update(usable=False, reason="missing tools: " + ", ".join(missing))
        return info
    st, r = _query([found["sinfo"], "-h", "-o", "%P|%l|%a"], env, timeout)
    if st == UNKNOWN:
        info.update(usable=UNKNOWN, partitions=UNKNOWN, reason="sinfo timed out")
    elif st == "failed":
        info.update(usable=False, reason="sinfo failed (rc %s)" % r["rc"])
    else:
        info.update(usable=True, reason=None, partitions=parse_partitions(r["stdout"]))
    return info


def _run_auth(family, harness, model, base, timeout, effort=None):
    """One real call: the family's review model through the given harness."""
    with tempfile.TemporaryDirectory(prefix="ovr-probe-") as cwd, \
            tempfile.TemporaryDirectory(prefix="ovr-task-") as task_dir:
        inv = adapters.prepare(family, "author", model, "Reply with the single word ok.", cwd,
                               task_dir=task_dir, transport="file", harness=harness, effort=effort)
        r = E.run_tool(inv["argv"], E.worker_env(base), timeout, cwd=cwd)
    if r["timed_out"]:
        return {"status": UNKNOWN}
    res = adapters.parse_result(family, r["rc"], r["stdout"], r["stderr"], harness=harness)
    out = {"status": "ok" if res["ok"] else "failed", "classification": res["classification"]}
    if harness == "claude":
        out["api_key_source"] = res["api_key_source"]
    return out


def _auth_probe(family, found, base, timeout, record):
    if adapters.BINARY[family] not in found:
        return {"status": "skipped"}
    roles = models.roles_for(record, family) if record else (
        models.CLAUDE_ROLES if family == "claude" else None)
    if roles is None:
        return {"status": "skipped", "reason": "no review model for %s (run models first)" % family}
    on_agy = models.claude_via_agy(record)
    if family == "claude":
        model = models.claude_cli_model(roles)
    else:
        model = roles["review"]
    out = _run_auth(family, adapters.BINARY[family], model, base, timeout)
    if on_agy:
        out.update(harness=adapters.BINARY[family], model=model)
    return out


def _auth_via_agy(found, base, timeout, record):
    """The Claude reviewer served through agy (google host): family claude, harness agy."""
    if "agy" not in found:
        return {"status": "skipped", "reason": "agy not found", "harness": "agy"}
    model = models.roles_for(record, "claude")["review"]
    out = _run_auth("claude", "agy", model, base, timeout)
    out.update(harness="agy", model=model)
    return out


def _auth_probes(found, base, timeout, record):
    probes = {f: _auth_probe(f, found, base, timeout, record) for f in adapters.FAMILIES}
    if models.claude_via_agy(record):
        probes["claude_via_agy"] = _auth_via_agy(found, base, timeout, record)
    return probes


def _status_text(entry):
    st = entry.get("status")
    if st == "ok":
        return "ok"
    if st == UNKNOWN:
        return "UNKNOWN"
    if st == "failed":
        return "failed (%s)" % entry.get("classification")
    return "skipped (%s)" % entry.get("reason", "cli not found")


def auth_lines(probes):
    """The three labelled lines printed for a google-host project; nothing is printed otherwise."""
    out = []
    for label, key in (("claude via agy", "claude_via_agy"), ("claude via claude CLI", "claude"),
                       ("google via agy", "google")):
        e = probes[key]
        out.append("auth %s (%s): %s" % (label, e.get("model") or "none", _status_text(e)))
    return out


# ---- named routing profile: one cheap call per distinct (harness, model) ------------------------

CODEX_LOGIN_OK = "Logged in using ChatGPT"


def _selection(root):
    """The selected named routing profile, or None (the default path, and always under zf1-annot)."""
    return None if profile.active_profile() else models.selection(root)


def profile_rows(sel):
    """[(role label, row)] of every routed role: orchestrate, code, review, review-fallback-<n>."""
    t = sel["table"]
    rows = [(r, t["roles"][r]) for r in ("orchestrate", "code", "review")]
    return rows + [("review-fallback-%d" % n, row) for n, row in enumerate(t["review_fallback"], 1)]


def _codex_login(base, timeout):
    env = E.worker_env(base, extras={k: base[k] for k in ("CODEX_HOME",) if k in base})
    r = E.run_tool(["codex", "--no-daemon", "login", "status"], env, timeout)
    out = "%s\n%s" % (r["stdout"], r["stderr"])
    return r["rc"] == 0 and CODEX_LOGIN_OK in [l.strip() for l in out.splitlines()]


def _profile_call(row, base, timeout):
    """One cheap call through the row's harness; {"status", "classification"} (status ok, failed or unknown)."""
    from . import review as R
    h, model, effort = row["harness"], row["model"], row.get("effort")
    if h == "codex":
        with tempfile.TemporaryDirectory(prefix="ovr-probe-") as cwd, \
                tempfile.TemporaryDirectory(prefix="ovr-task-") as task_dir:
            inv = adapters.prepare_codex("reviewer", model, effort, "Reply with the single word ok.", cwd, None,
                                         task_dir=task_dir)
            r = E.run_tool(inv["argv"], E.worker_env(base, extras={k: base[k] for k in ("CODEX_HOME",) if k in base}),
                           timeout, cwd=cwd, stdin=inv["stdin"])
        if r["timed_out"]:
            return {"status": UNKNOWN, "classification": UNKNOWN}
        res = adapters.parse_result(adapters.CODEX_FAMILY, r["rc"], r["stdout"], r["stderr"], harness="codex")
        return {"status": "ok" if res["ok"] else "failed", "classification": res["classification"]}
    out = _run_auth(R._route_family(row), h, model, base, timeout, effort=effort if h == "claude" else None)
    return {"status": out["status"], "classification": out.get("classification")}


def profile_probe(sel, base, timeout=PROBE_TIMEOUT):
    """{role: {harness, model, status, class}} for the code, review and review-fallback roles.

    Each distinct (harness, model) is called once; codex first needs a ChatGPT login (else AUTH, no call)."""
    cache, login = {}, []
    out = {}
    for role, row in profile_rows(sel):
        if role == "orchestrate":
            continue  # the supervisor never launches it
        key = (row["harness"], row["model"], row.get("effort"))
        if key not in cache:
            if row["harness"] == "codex":
                if not login:
                    login.append(_codex_login(base, timeout))
                cache[key] = (_profile_call(row, base, timeout) if login[0]
                              else {"status": "failed", "classification": adapters.AUTH})
            else:
                cache[key] = _profile_call(row, base, timeout)
        res = cache[key]
        out[role] = {"harness": row["harness"], "model": row["model"], "status": res["status"],
                     "class": res["classification"]}
    return out


def profile_auth_lines(sel, probe):
    """The lines printed for `survey --probe-auth` under a profile: orchestrate recorded, then one per distinct probe."""
    lines, seen = [], set()
    for role, row in profile_rows(sel):
        if role == "orchestrate":
            lines.append("orchestrate %s via %s: recorded, not launched" % (row["model"], row["harness"]))
            continue
        key = (row["harness"], row["model"], row.get("effort"))
        if key in seen:
            continue
        seen.add(key)
        e = probe[role]
        lines.append("auth %s via %s (%s): %s" % (role, row["harness"], row["model"], "ok" if e["status"] == "ok"
                     else "failed (%s)" % (e["class"] if e["status"] != UNKNOWN else UNKNOWN)))
    return lines


def collect(root, base=None, probe_auth=False, timeout=QUERY_TIMEOUT):
    active = profile.active_profile()
    if active and probe_auth:
        raise ValueError("profile auth preflight requires an explicit agy role")
    sel = _selection(root)
    tool_names = PROFILE_TOOLS if active else TOOLS
    if sel is not None and any(r["harness"] == "codex" for _, r in profile_rows(sel)):
        tool_names = tool_names + ("codex",)  # only a profile that uses codex looks for it
    base = dict(os.environ if base is None else base)
    senv = E.supervisor_env(base)
    slurm_off = E.slurm_disabled(base)
    found = {}
    for t in tool_names:
        p = E.resolve_exe(t, base.get("PATH", ""))
        if p:
            found[t] = p
    tools = {}
    for t in tool_names:
        if t not in found:
            tools[t] = {"found": False, "path": None, "version": None}
        elif (slurm_off and t in SLURM_TOOLS) or (active and t == "agy"):
            tools[t] = {"found": True, "path": found[t], "version": None}
        else:
            tools[t] = {"found": True, "path": found[t], "version": _version(found[t], senv, timeout)}
    git = {"toplevel": None, "origin": None}
    if "git" in found:
        st, r = _query([found["git"], "-C", root, "rev-parse", "--show-toplevel"], senv, timeout)
        git["toplevel"] = r["stdout"].strip() if st == "ok" else (UNKNOWN if st == UNKNOWN else None)
        if st == "ok":
            st, r = _query([found["git"], "-C", root, "remote", "get-url", "origin"], senv, timeout)
            git["origin"] = r["stdout"].strip() if st == "ok" else (UNKNOWN if st == UNKNOWN else None)
        else:
            git["origin"] = git["toplevel"]
    if "gh" in found:
        st, _ = _query([found["gh"], "auth", "status"], senv, timeout)
        gh_auth = {"ok": "authenticated", "failed": "not authenticated", UNKNOWN: UNKNOWN}[st]
    else:
        gh_auth = "gh not found"
    keys = E.llm_key_names(base)
    survey = {
        "time": store.utc_now(),
        "os": {"system": platform.system(), "release": platform.release(), "machine": platform.machine()},
        "python": platform.python_version(),
        "git": git, "gh_auth": gh_auth, "tools": tools,
        "slurm": _slurm(found, senv, base, timeout),
        "llm_key_vars": keys,
        "warnings": [KEY_WARNING] if keys else [],
    }
    if active:
        survey["profile"] = active
    elif probe_auth and sel is not None:
        survey["auth_probe"] = {"profile": profile_probe(sel, base)}
    elif probe_auth:
        rm = models.load_valid(root)
        survey["auth_probe"] = _auth_probes(found, base, PROBE_TIMEOUT, rm)
    return survey


def _survey_path(root):
    return os.path.join(paths.state_dir(root), "survey.json")


def _write(root, survey, kind):
    """Write survey.json, then log the event: a crash between them converges on rerun."""
    paths.ensure_state_dir(root)
    store.write_json_atomic(_survey_path(root), survey)
    store.append_event(root, kind)


def _existing(root):
    try:
        cur = store.read_json(_survey_path(root), {})
    except ValueError:
        return {}
    return cur if isinstance(cur, dict) else {}


def configure_survey(p):
    p.add_argument("--probe-auth", action="store_true",
                   help="ask each CLI a one-line question to record how it authenticates")
    p.add_argument("--role", default=None,
                   help="routing role to preflight with --probe-auth (required with --routing-profile)")


def run_survey(args):
    root = paths.find_root(args.root)
    active = profile.active_profile()
    role = getattr(args, "role", None)
    if active:
        with store.ProjectLock(root, "survey"):
            rec = None
            if args.probe_auth:
                rc, rec = profile_probes.run_auth_probe(root, role)
                if rc != 0:
                    return rc
            elif role is not None:
                return profile_probes.record_invalid_arguments(root, "survey", role)
            s = collect(root, probe_auth=False)
            old = _existing(root)
            for k in ("transport", "auth_probe"):  # keep legacy probe state in its own namespace
                if k in old and k not in s:
                    s[k] = old[k]
            _write(root, s, "survey")
        for w in s["warnings"]:
            sys.stderr.write("warning: %s\n" % w)
        print("slurm usable: %s" % s["slurm"]["usable"])
        print("tools found: %s" % ", ".join(t for t in s["tools"] if s["tools"][t]["found"]))
        if rec is not None:
            print("auth preflight: verified (role=%s, model=%s, effort=%s, quota_group=%s)" % (
                profile_probes.clean_text(rec["role"]),
                profile_probes.clean_text(rec["model"]),
                profile_probes.clean_text(rec["effort"]),
                profile_probes.clean_text(rec["selected_quota_group"]),
            ))
        print("wrote %s" % _survey_path(root))
        return 0
    if role is not None:
        raise ValueError("--role is only supported when a routing profile is active")
    with store.ProjectLock(root, "survey"):
        s = collect(root, probe_auth=args.probe_auth)
        old = _existing(root)
        for k in ("transport", "auth_probe"):  # keep earlier probe results a plain survey does not redo
            if k in old and k not in s:
                s[k] = old[k]
        _write(root, s, "survey")
    for w in s["warnings"]:
        sys.stderr.write("warning: %s\n" % w)
    print("slurm usable: %s" % s["slurm"]["usable"])
    print("tools found: %s" % ", ".join(t for t in TOOLS + (("codex",) if "codex" in s["tools"] else ())
                                         if s["tools"][t]["found"]))
    print("wrote %s" % _survey_path(root))
    if args.probe_auth and "profile" in s.get("auth_probe", {}):
        for line in profile_auth_lines(_selection(root), s["auth_probe"]["profile"]):
            print(line)
    if "claude_via_agy" in s.get("auth_probe", {}) and args.probe_auth:
        for line in auth_lines(s["auth_probe"]):
            print(line)
    return 0


def _codex_transport(path, env):
    """codex's transport without a model call, from `codex exec --help`: the prompt is read from stdin when
    `-` is given; `schema` is True only if the help names a `--json-schema` flag (codex has `--output-schema`)."""
    r = E.run_tool([path, "exec", "--help"], env, QUERY_TIMEOUT)
    text = r["stdout"] if r["rc"] == 0 else ""
    return {"stdin": "stdin" in text, "schema": "--json-schema" in text}


def _probe_transport_named(root, sel, base):
    """probe-transport under a named routing profile: one entry per harness the profile routes to."""
    survey = _existing(root)
    tools = survey["tools"] if isinstance(survey.get("tools"), dict) else {}
    transport = survey["transport"] if isinstance(survey.get("transport"), dict) else {}
    rows = [r for role, r in profile_rows(sel) if role != "orchestrate"]
    senv, wenv = E.supervisor_env(base), E.worker_env(base)
    done = []
    for h in ("codex", "agy", "claude"):
        mine = [r for r in rows if r["harness"] == h]
        if not mine:
            continue
        path = E.resolve_exe(h, base.get("PATH", ""))
        key = {"codex": "codex", "agy": "google", "claude": "claude"}[h]
        if not path:
            transport[key] = {"stdin": None, "schema": None, "note": "cli not found"}
            done.append(key)
            continue
        ver = _version(path, senv, QUERY_TIMEOUT)
        tools[h] = {"found": True, "path": path, "version": ver}
        if h == "codex":
            res = _codex_transport(path, wenv)
        else:
            row = next((r for r in mine if r["model"].startswith("gemini-")), mine[0]) if h == "agy" else mine[0]
            with tempfile.TemporaryDirectory(prefix="ovr-probe-") as cwd:
                res = adapters.probe_transport("google" if h == "agy" and row["model"].startswith("gemini-")
                                               else "claude", cwd, wenv, row["model"], PROBE_TIMEOUT, harness=h)
        transport[key] = dict(res, path=path, version=ver)
        done.append(key)
    survey["tools"], survey["transport"] = tools, transport
    _write(root, survey, "probe-transport")
    for key in done:
        print("%s: stdin=%s schema=%s" % (key, transport[key]["stdin"], transport[key]["schema"]))
    return 0


def configure_probe_transport(p):
    p.add_argument("--role", default=None,
                   help="routing role to probe (required with --routing-profile)")


def run_probe_transport(args):
    root = paths.find_root(args.root)
    role = getattr(args, "role", None)
    if profile.active_profile():
        with store.ProjectLock(root, "probe-transport"):
            return profile_probes.run_probe_transport(root, role)
    if role is not None:
        raise ValueError("--role is only supported when a routing profile is active")
    base = dict(os.environ)
    sel = _selection(root)
    if sel is not None:
        with store.ProjectLock(root, "probe-transport"):
            return _probe_transport_named(root, sel, base)
    with store.ProjectLock(root, "probe-transport"):
        survey = _existing(root)
        rm = models.load_valid(root)
        if rm is None:
            raise ValueError("no usable models.json: run `overseer.py models --host claude|google` first")
        transport = {}
        tools = survey["tools"] if isinstance(survey.get("tools"), dict) else {}
        for family in adapters.FAMILIES:
            roles = models.roles_for(rm, family)
            name = adapters.BINARY[family]
            path = E.resolve_exe(name, base.get("PATH", ""))
            if not path:
                transport[family] = {"stdin": None, "schema": None, "note": "cli not found"}
                continue
            # Bind the result to the CLI that was probed; `prepare` ignores it if the CLI changes.
            ver = _version(path, E.supervisor_env(base), QUERY_TIMEOUT)
            tools[name] = {"found": True, "path": path, "version": ver}
            if roles is None:
                res = {"stdin": "unavailable", "schema": "unavailable"}
            else:
                with tempfile.TemporaryDirectory(prefix="ovr-probe-") as cwd:
                    model = models.claude_cli_model(roles) if family == "claude" else roles["review"]
                    res = adapters.probe_transport(family, cwd, E.worker_env(base), model, PROBE_TIMEOUT)
            transport[family] = dict(res, path=path, version=ver)
        survey["tools"] = tools
        survey["transport"] = transport
        _write(root, survey, "probe-transport")
    for family, t in transport.items():
        print("%s: stdin=%s schema=%s" % (family, t["stdin"], t["schema"]))
    return 0
