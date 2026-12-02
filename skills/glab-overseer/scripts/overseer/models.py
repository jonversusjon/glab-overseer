"""Model roles for both families, resolved from one host, in `.overseer/models.json`."""
import datetime
import os
import re
import sys

from . import env as E, paths, profile, profile_probes, store

CLAUDE_ROLES = {"plan": "opus", "code": "sonnet", "review": "haiku"}
FAMILIES = ("claude", "google")
MAX_AGE_DAYS = 30
LIST_TIMEOUT = 60
_PRO = re.compile(r"^gemini-(\d+(?:\.\d+)*)-(argon|carbon|pro)-high$")
_RANK = {"argon": 3, "carbon": 2, "pro": 1, "hydrogen": 0}
# Gemini 4 families. Neon is recognised but never chosen by default.
_GEMINI = re.compile(r"^gemini-(\d+(?:\.\d+)*)-(neon|carbon|hydrogen|argon)-(xhigh|high|medium|low)$")
_CARBON = re.compile(r"^gemini-(\d+(?:\.\d+)*)-(carbon)-high$")
_HYDROGEN = re.compile(r"^gemini-(\d+(?:\.\d+)*)-(hydrogen)-high$")
_CLAUDE = re.compile(r"^claude-(opus|sonnet)-(\d+(?:-\d+)*)-high$")
GOOGLE_CODE_CHOICES = ("hydrogen", "carbon", "orchestrator")
ORCHESTRATOR_LABEL = "Orchestrator (Carbon)"
ORCHESTRATOR_ID = "gemini-pro-orchestrator"
REVIEW_HARNESSES = ("agy", "claude")


class ModelError(ValueError):
    pass


def parse_listing(text):
    """Parse `<id><TAB><label>` lines; lines without a tab (progress text) are skipped."""
    entries = []
    for line in (text or "").splitlines():
        if "\t" in line:
            mid, label = line.split("\t", 1)
            if mid.strip():
                entries.append((mid.strip(), label.strip()))
    if not entries:
        raise ModelError("agy model listing is empty or unparseable")
    return entries


def _vkey(version):
    parts = [int(x) for x in version.split(".")]  # exact tuples: (3,) sorts below (3, 0)
    return tuple(parts)


def _best(ids, rx):
    best = None
    for mid in ids:
        m = rx.match(mid)
        if m:
            key = (_vkey(m.group(1)), _RANK[m.group(2)])
            if best is None or key > best[0]:
                best = (key, mid)
    return best[1] if best else None


def parse_gemini_id(mid):
    """(version tuple, family, effort) for a Gemini 4 style ID (neon/carbon/hydrogen/argon), else None."""
    m = _GEMINI.match(mid)
    return (_vkey(m.group(1)), m.group(2), m.group(3)) if m else None


def resolve_google(entries, google_code=None):
    """Plan/code/review for the google family.

    With `google_code` None this is the legacy resolution (plan = code = newest argon/carbon/pro).
    With a value (hydrogen|carbon|orchestrator) plan prefers the newest carbon, and code follows it."""
    ids = [i for i, _ in entries if i.startswith("gemini-")]
    top = _best(ids, _PRO)
    review = _best(ids, _HYDROGEN)
    if top is None:
        raise ModelError("no eligible plan/code model (gemini-<v>-(argon|carbon|pro)-high) in listing")
    if review is None:
        raise ModelError("no eligible review model (gemini-<v>-hydrogen-high) in listing")
    if google_code is None:
        return {"plan": top, "code": top, "review": review}
    if google_code not in GOOGLE_CODE_CHOICES:
        raise ModelError("google code must be one of %s" % ", ".join(GOOGLE_CODE_CHOICES))
    plan = _best(ids, _CARBON) or top
    if google_code == "hydrogen":
        code = _best(ids, _HYDROGEN) or plan
    elif google_code == "carbon":
        code = plan
    else:
        code = next((i for i, label in entries if label == ORCHESTRATOR_LABEL), None)
        if code is None and any(i == ORCHESTRATOR_ID for i, _ in entries):
            code = ORCHESTRATOR_ID
        if code is None:
            raise ModelError("no %r entry (or %s) in the agy model listing" % (ORCHESTRATOR_LABEL, ORCHESTRATOR_ID))
    return {"plan": plan, "code": code, "review": review}


def resolve_claude_via_agy(entries):
    """Claude roles with the reviewer served through agy, or None when agy lists no Claude model."""
    best = {}
    for mid, _ in entries:
        m = _CLAUDE.match(mid)
        if m:
            key = tuple(int(x) for x in m.group(2).split("-"))
            if m.group(1) not in best or key > best[m.group(1)][0]:
                best[m.group(1)] = (key, mid)
    pick = best.get("opus") or best.get("sonnet")
    if pick is None:
        return None
    return dict(CLAUDE_ROLES, review=pick[1],
                review_harness="agy", review_cli=CLAUDE_ROLES["review"])


def _roles_ok(d):
    return isinstance(d, dict) and all(isinstance(d.get(r), str) and d[r] for r in CLAUDE_ROLES)


def _valid_cache(c):
    """Shape: {date, host, raw, choices: {claude: roles, google: roles+available or unavailable}}."""
    if not (isinstance(c, dict) and isinstance(c.get("date"), str) and c.get("host") in FAMILIES
            and isinstance(c.get("choices"), dict) and isinstance(c.get("raw"), str)):
        return False
    try:
        datetime.date.fromisoformat(c["date"])
    except ValueError:
        return False
    g = c["choices"].get("google")
    google_ok = isinstance(g, dict) and ((g.get("available") is True and _roles_ok(g))
                                         or (g.get("available") is False and isinstance(g.get("reason"), str)))
    if google_ok and "google_code" in g and g["google_code"] not in GOOGLE_CODE_CHOICES:
        return False
    cl = c["choices"].get("claude")
    if not _roles_ok(cl):
        return False
    if "review_harness" in cl and cl["review_harness"] not in REVIEW_HARNESSES:
        return False
    if "review_cli" in cl and not (isinstance(cl["review_cli"], str) and cl["review_cli"]):
        return False
    return google_ok


def cache_age_days(cache, today=None):
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    return (today - datetime.date.fromisoformat(cache["date"])).days


def read_cache(root):
    try:
        return store.read_json(os.path.join(paths.state_dir(root), "models.json"), None)
    except ValueError:
        return "unparseable"


def load_valid(root):
    """The cached record when it is well formed, else None."""
    c = read_cache(root)
    return c if _valid_cache(c) else None


def roles_for(record, family):
    """Role map for a family, or None when the family is unavailable on this host."""
    c = record["choices"][family]
    return None if c.get("available") is False else c


def claude_via_agy(record):
    """True when the Claude reviewer on this google-host record is served through agy."""
    if not record or record.get("host") != "google":
        return False
    roles = roles_for(record, "claude")
    return bool(roles and roles.get("review_harness") == "agy")


def claude_cli_model(roles):
    """Model to give the `claude` binary for the review role. The `claude` CLI does not know
    agy-only IDs, so with an agy-served reviewer this is `review_cli`, never `review`."""
    if roles.get("review_harness") == "agy":
        cli = roles.get("review_cli")
        return cli if isinstance(cli, str) and cli else CLAUDE_ROLES["review"]
    return roles["review"]


LIST_ATTEMPTS = 2  # measured 2026-11-01: agy 1.4.12 intermittently prints
# "Error: timed out waiting for available models" and lists fine seconds later.


def _list_once(env):
    r = E.run_tool(["agy", "models"], env, LIST_TIMEOUT)
    if r["timed_out"]:
        raise ModelError("`agy models` timed out")
    if r["rc"] != 0:
        raise ModelError("`agy models` failed (rc %s): %s" % (r["rc"], r["stderr"].strip()[:200]))
    return r["stdout"]


def _resolve_google(base, strict, google_code=None):
    """Return (roles-or-unavailable dict, raw). Errors raise only when `strict`.

    The raw listing is kept even when it yields no eligible role."""
    env = E.worker_env(base)
    raw, err = "", None
    for _ in range(LIST_ATTEMPTS):
        try:
            raw = _list_once(env)
            roles = dict(resolve_google(parse_listing(raw), google_code), available=True)
            if google_code is not None:
                roles["google_code"] = google_code
            return roles, raw
        except ModelError as e:
            err = e
    if strict:
        raise err
    return {"available": False, "reason": str(err)}, raw


def resolve(root, host, refresh=False, base=None, today=None, google_code=None):
    """Return (record, warnings). Resolves both families; writes models.json only when it resolves anew.

    On host google, `google_code` (default hydrogen) picks the code model and the Claude reviewer is
    served through agy when it lists one. Host claude resolves exactly as it always has."""
    if host not in FAMILIES:
        raise ModelError("host must be claude or google")
    if google_code is not None and host != "google":
        raise ModelError("--google-code is only valid with --host google")
    if google_code is not None and google_code not in GOOGLE_CODE_CHOICES:
        raise ModelError("--google-code must be one of %s" % ", ".join(GOOGLE_CODE_CHOICES))
    warnings = []
    cache = read_cache(root)
    selected = None
    if isinstance(cache, dict) and "routing_profile" in cache:  # a routing-profile selection is kept, never judged here
        cache = dict(cache)
        selected = cache.pop("routing_profile")
        cache = cache or None
    if cache is not None and not _valid_cache(cache):
        warnings.append("ignoring malformed models.json")
        cache = None
    changed = (google_code is not None and cache and cache["host"] == "google"
               and cache["choices"]["google"].get("google_code") != google_code)
    if cache and cache["host"] == host and not refresh and not changed:
        age = cache_age_days(cache, today)
        if age > MAX_AGE_DAYS:
            warnings.append("models.json is %d days old; run `models --host %s --refresh`" % (age, host))
        return cache, warnings
    on_google = host == "google"
    code_choice = (google_code or "hydrogen") if on_google else None
    google, raw = _resolve_google(base, strict=on_google, google_code=code_choice)
    claude = dict(CLAUDE_ROLES)
    if on_google:
        claude = resolve_claude_via_agy(parse_listing(raw))
        if claude is None:
            claude = dict(CLAUDE_ROLES)
            warnings.append("agy lists no Claude model; the claude reviewer stays on the claude CLI")
    choices = {"claude": claude, "google": google}
    day = (today or datetime.datetime.now(datetime.timezone.utc).date()).isoformat()
    record = {"date": day, "host": host, "raw": raw, "choices": choices}
    if selected is not None:
        record["routing_profile"] = selected
    # Event first: the record is the cache, so a crash between the two writes must leave
    # the record missing (retry rewrites it) rather than the event missing (retry would hit the cache).
    store.append_event(root, "models-resolved", host=host, choices=choices)
    store.write_json_atomic(os.path.join(paths.state_dir(root), "models.json"), record)
    return record, warnings


# ---- named routing profile selection (the `routing_profile` key of models.json) ----------------

SELECTION_KEYS = ("name", "source", "path", "file_sha256", "table", "table_digest",
                  "allow_same_family_review", "validated_at", "listings")


def selection(root):
    """The stored routing-profile selection, or None when the project uses the default path.

    A models.json without the key is not read any further than before; a malformed selection raises."""
    rec = read_cache(root)
    if not isinstance(rec, dict) or "routing_profile" not in rec:
        return None
    sel = rec["routing_profile"]
    if not (isinstance(sel, dict) and all(k in sel for k in SELECTION_KEYS)
            and sel["source"] in ("shipped", "project") and isinstance(sel["name"], str)
            and isinstance(sel["table"], dict) and isinstance(sel["file_sha256"], str)
            and isinstance(sel["table_digest"], str)):
        raise ModelError("models.json has a malformed routing_profile; run `models --clear-profile`")
    return sel


def _write_record(root, rec):
    path = os.path.join(paths.state_dir(root), "models.json")
    if rec:
        store.write_json_atomic(path, rec)
    elif os.path.exists(path):
        os.unlink(path)


def select_profile(root, name, base=None, runner=None):
    """Validate profile `name` live and store it in models.json. Returns (selection, display lines).

    Raises routing_profiles.ProfileError / ListingError; on any error nothing is written."""
    from . import routing_profiles as RP
    prof, _, meta = RP.load_validated(root, name, base, runner)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sel = RP.selection_record(prof, meta, now)
    cur = read_cache(root)
    rec = dict(cur) if isinstance(cur, dict) else {}
    rec["routing_profile"] = sel
    paths.ensure_state_dir(root)
    store.append_event(root, "routing-profile-selected", profile=sel["name"], source=sel["source"],
                       file_sha256=sel["file_sha256"], table_digest=sel["table_digest"])
    _write_record(root, rec)
    return sel, RP.selection_lines(sel)


def clear_profile(root):
    """Remove the selection; resolution is the default path again. A file left with nothing else is removed."""
    cur = read_cache(root)
    if isinstance(cur, dict) and "routing_profile" in cur:
        rec = dict(cur)
        gone = rec.pop("routing_profile")
        store.append_event(root, "routing-profile-cleared",
                           profile=gone.get("name") if isinstance(gone, dict) else None)
        _write_record(root, rec)


def configure(p):
    p.add_argument("--host", default=None, choices=list(FAMILIES),
                   help="host family (required outside a routing profile)")
    p.add_argument("--refresh", action="store_true", help="re-resolve even if models.json is current")
    p.add_argument("--role", default=None,
                   help="routing role to inspect (required with --routing-profile)")
    p.add_argument("--google-code", default=None, choices=list(GOOGLE_CODE_CHOICES),
                   help="google code model: hydrogen (default), carbon (the plan model) or orchestrator; "
                        "only with --host google")
    p.add_argument("--profile", default=None, metavar="NAME",
                   help="select the named routing profile (validated live; recorded in models.json)")
    p.add_argument("--clear-profile", action="store_true", help="remove the routing profile selection")


def _run_named(root, args):
    """`--profile NAME` / `--clear-profile`, then `--host` when also given."""
    from . import routing_profiles as RP
    pname, clear = getattr(args, "profile", None), getattr(args, "clear_profile", False)
    if pname and clear:
        raise ModelError("--profile and --clear-profile cannot be used together")
    if getattr(args, "role", None) is not None or getattr(args, "google_code", None) is not None:
        raise ModelError("--role and --google-code do not apply to named routing profiles")
    with store.ProjectLock(root, "models"):
        if clear:
            clear_profile(root)
            print("routing profile: default")
            return 0
        try:
            _, lines = select_profile(root, pname)
        except (RP.ProfileError, RP.ListingError) as e:
            for line in (e.errors if isinstance(e, RP.ProfileError) else ["error: %s" % e]):
                sys.stderr.write(line + "\n")
            return 2
    if args.host:
        rc = _run_default(root, args)
        if rc:
            return rc
    print("\n".join(lines))
    return 0


def _show_selection(root, args):
    """`models` with a selection and no --host: the table, and the host lines only if a host is recorded."""
    from . import routing_profiles as RP
    print("\n".join(RP.selection_lines(selection(root))))
    rec = load_valid(root)
    if rec is not None:
        _print_record(rec)
    return 0


def run(args):
    root = paths.find_root(args.root)
    role = getattr(args, "role", None)
    gcode = getattr(args, "google_code", None)
    if not profile.active_profile():
        if getattr(args, "profile", None) or getattr(args, "clear_profile", False):
            return _run_named(root, args)
        if not args.host and selection(root) is not None:
            return _show_selection(root, args)
    elif getattr(args, "profile", None) or getattr(args, "clear_profile", False):
        raise ModelError("named routing profiles are separate from the zf1-annot profile; "
                         "drop --routing-profile to use them")
    if profile.active_profile():
        if gcode is not None:
            raise ModelError("--google-code is not supported with a routing profile")
        with store.ProjectLock(root, "models"):
            return profile_probes.run_models(root, role, host=args.host)
    return _run_default(root, args)


def _run_default(root, args):
    role = getattr(args, "role", None)
    gcode = getattr(args, "google_code", None)
    if role is not None:
        raise ModelError("--role is only supported when a routing profile is active")
    if not args.host:
        raise ModelError("--host is required (claude or google)")
    if gcode is not None and args.host != "google":
        raise ModelError("--google-code is only valid with --host google")
    with store.ProjectLock(root, "models"):
        rec, warnings = resolve(root, args.host, args.refresh, google_code=gcode)
    for w in warnings:
        sys.stderr.write("warning: %s\n" % w)
    _print_record(rec)
    return 0


def _print_record(rec):
    print("host: %s (resolved %s)" % (rec["host"], rec["date"]))
    for fam in FAMILIES:
        roles = roles_for(rec, fam)
        if roles is None:
            print("%s: unavailable (%s)" % (fam, rec["choices"][fam]["reason"]))
        else:
            line = "%s: %s" % (fam, ", ".join("%s=%s" % (r, roles[r]) for r in CLAUDE_ROLES))
            if rec["host"] == "google":
                if fam == "google" and "google_code" in roles:
                    line += " (code: %s)" % roles["google_code"]
                elif fam == "claude" and roles.get("review_harness") == "agy":
                    line += " (review via agy; claude CLI retry: %s)" % roles["review_cli"]
            print(line)
