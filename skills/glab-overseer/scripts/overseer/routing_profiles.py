"""Named routing profiles: a data file mapping each role to a model, a harness and an effort.

Pure library. A profile is never the default for anything; it applies only when selected.
This is a separate mechanism from the zf1-annot code profile (`profile.py`) and touches none of it.
"""
import hashlib
import json
import os
import re
from pathlib import Path

from . import env as E, models

ROLES = ("orchestrate", "code", "review")
HARNESSES = ("codex", "agy", "claude")
RESERVED = ("default", "zf1-annot")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
TOP_KEYS = ("format", "name", "description", "roles", "review_fallback", "allow_same_family_review")
ENTRY_KEYS = ("harness", "model", "effort")
CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
CLAUDE_ALIASES = ("fable", "opus", "sonnet", "haiku")
AGY_SUFFIX = re.compile(r"-(low|medium|high|xhigh)$")
CLAUDE_ID = re.compile(r"^claude-[a-z0-9][a-z0-9.-]*$")
LIST_TIMEOUT = 60
CLAUDE_NOTE = "claude: no live listing; alias/pattern check"
SHIPPED_DIR = Path(__file__).resolve().parents[2] / "profiles"


class ProfileError(ValueError):
    """`errors` holds every '<path>:<line>: <message>' found."""

    def __init__(self, errors):
        self.errors = list(errors)
        ValueError.__init__(self, "\n".join(self.errors))


# ---- line-tracking JSON reader -------------------------------------------------------------

class _Syntax(Exception):
    def __init__(self, pos, msg):
        Exception.__init__(self, msg)
        self.pos, self.msg = pos, msg


class _Reader:
    def __init__(self, text):
        self.t, self.i, self.dec = text, 0, json.JSONDecoder()
        self.locs = {}  # path tuple -> (key line, value line)

    def line(self, pos):
        return self.t.count("\n", 0, pos) + 1

    def ws(self):
        while self.i < len(self.t) and self.t[self.i] in " \t\r\n":
            self.i += 1

    def value(self, path):
        self.ws()
        if self.i >= len(self.t):
            raise _Syntax(self.i, "unexpected end of file")
        c = self.t[self.i]
        if c == "{":
            return self.obj(path)
        if c == "[":
            return self.arr(path)
        try:
            v, self.i = self.dec.raw_decode(self.t, self.i)
        except ValueError:
            raise _Syntax(self.i, "invalid JSON value")
        return v

    def obj(self, path):
        self.i += 1
        out = {}
        self.ws()
        if self.t[self.i:self.i + 1] == "}":
            self.i += 1
            return out
        while True:
            self.ws()
            kpos = self.i
            if self.t[kpos:kpos + 1] != '"':
                raise _Syntax(kpos, "expected a string key")
            try:
                key, self.i = self.dec.raw_decode(self.t, kpos)
            except ValueError:
                raise _Syntax(kpos, "invalid JSON string key")
            if key in out:
                raise _Syntax(kpos, "duplicate key %r" % key)
            self.ws()
            if self.t[self.i:self.i + 1] != ":":
                raise _Syntax(self.i, "expected ':'")
            self.i += 1
            self.ws()
            self.locs[path + (key,)] = (self.line(kpos), self.line(self.i))
            out[key] = self.value(path + (key,))
            self.ws()
            c = self.t[self.i:self.i + 1]
            self.i += 1
            if c == "}":
                return out
            if c != ",":
                raise _Syntax(self.i - 1, "expected ',' or '}'")

    def arr(self, path):
        self.i += 1
        out = []
        self.ws()
        if self.t[self.i:self.i + 1] == "]":
            self.i += 1
            return out
        while True:
            self.ws()
            self.locs[path + (len(out),)] = (self.line(self.i), self.line(self.i))
            out.append(self.value(path + (len(out),)))
            self.ws()
            c = self.t[self.i:self.i + 1]
            self.i += 1
            if c == "]":
                return out
            if c != ",":
                raise _Syntax(self.i - 1, "expected ',' or ']'")


class Profile:
    def __init__(self, path, source, text, data, locs):
        self.path, self.source, self.text, self.data, self.locs = str(path), source, text, data, locs

    @property
    def name(self):
        return self.data["name"]

    def line(self, *path, key=False):
        """Line of the key (or value) at `path`; falls back to the nearest enclosing path, then 1."""
        path = tuple(path)
        while path:
            if path in self.locs:
                return self.locs[path][0 if key else 1]
            path = path[:-1]
        return 1

    def err(self, msg, *path):
        return "%s:%d: %s" % (self.path, self.line(*path, key=True), msg)


# ---- helpers --------------------------------------------------------------------------------

def family(model):
    """openai | google | anthropic from the model id, else None."""
    if not isinstance(model, str):
        return None
    if model.startswith("gpt-"):
        return "openai"
    if model.startswith("gemini-"):
        return "google"
    if model.startswith("claude-") or model in CLAUDE_ALIASES:
        return "anthropic"
    return None


def check_name(name):
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        raise ProfileError(["profile name %r must match %s" % (name, NAME_RE.pattern)])
    if name in RESERVED:
        raise ProfileError(["profile name %r is reserved and cannot name a routing profile" % name])
    return name


def _dirs(root, shipped_dir):
    return Path(shipped_dir) if shipped_dir else SHIPPED_DIR, Path(root) / ".overseer" / "profiles"


def available(root, shipped_dir=None):
    shipped, project = _dirs(root, shipped_dir)
    names = {}
    for d in (shipped, project):
        if d.is_dir():
            for p in sorted(d.glob("*.json")):
                names.setdefault(p.stem, []).append(str(p))
    return names


def find(name, root, shipped_dir=None):
    """The one profile file for `name`; (path, source). Collisions and unknown names are refused."""
    check_name(name)
    shipped, project = _dirs(root, shipped_dir)
    s, p = shipped / (name + ".json"), project / (name + ".json")
    if s.is_file() and p.is_file():
        raise ProfileError(["profile %r exists in both %s and %s; a project profile may not share a "
                            "shipped profile's name" % (name, s, p)])
    if s.is_file():
        return s, "shipped"
    if p.is_file():
        return p, "project"
    have = sorted(n for n in available(root, shipped_dir) if n not in RESERVED)
    raise ProfileError(["unknown routing profile %r; available: %s" % (name, ", ".join(have) or "(none)")])


# ---- load -----------------------------------------------------------------------------------

def load(path, source=None):
    """Parse and structurally validate a profile file; raises ProfileError with every error."""
    path = Path(path)
    if source is None:
        source = "shipped" if path.resolve().parent == SHIPPED_DIR.resolve() else "project"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        raise ProfileError(["%s:1: cannot read profile: %s" % (path, e)])
    rd = _Reader(text)
    try:
        data = rd.value(())
        rd.ws()
        if rd.i != len(text):
            raise _Syntax(rd.i, "unexpected trailing text")
    except _Syntax as e:
        raise ProfileError(["%s:%d: invalid JSON: %s" % (path, rd.line(e.pos), e.msg)])
    prof = Profile(path, source, text, data, rd.locs)
    errors = _structure(prof)
    if errors:
        raise ProfileError(errors)
    return prof


def _entry_errors(prof, entry, path, label):
    errs = []
    if not isinstance(entry, dict):
        return [prof.err("%s must be an object" % label, *path)]
    for k in entry:
        if k not in ENTRY_KEYS:
            errs.append(prof.err("unknown key %r in %s" % (k, label), *path, k))
    for k in ("harness", "model"):
        if k not in entry:
            errs.append(prof.err("%s is missing %r" % (label, k), *path))
        elif not isinstance(entry[k], str) or not entry[k]:
            errs.append(prof.err("%s %r must be a non-empty string" % (label, k), *path, k))
    if "effort" in entry and not isinstance(entry["effort"], str):
        errs.append(prof.err("%s 'effort' must be a string" % label, *path, "effort"))
    h, m, ef = entry.get("harness"), entry.get("model"), entry.get("effort")
    if isinstance(h, str) and h not in HARNESSES:
        errs.append(prof.err("unknown harness %r in %s (expected one of %s)" % (h, label, ", ".join(HARNESSES)),
                             *path, "harness"))
    if h == "claude" and isinstance(m, str) and AGY_SUFFIX.search(m):
        errs.append(prof.err("%s: claude-harness model %r carries an agy-style effort suffix; the claude CLI "
                             "takes the plain name (e.g. claude-sonnet-5-5) with the 'effort' field" % (label, m),
                             *path, "model"))
    if h == "claude" and isinstance(ef, str) and ef not in CLAUDE_EFFORTS:
        errs.append(prof.err("%s: effort %r is not one of %s" % (label, ef, ", ".join(CLAUDE_EFFORTS)),
                             *path, "effort"))
    if h == "codex" and "effort" not in entry and isinstance(m, str):
        errs.append(prof.err("%s: codex requires an 'effort' (one of the model's supported reasoning levels)"
                             % label, *path))
    if h == "agy" and isinstance(m, str) and isinstance(ef, str):
        suf = AGY_SUFFIX.search(m)
        if not suf or suf.group(1) != ef:
            errs.append(prof.err("%s: agy encodes effort in the model id; effort %r must be absent or equal "
                                 "the id's -low|-medium|-high|-xhigh suffix" % (label, ef), *path, "effort"))
    return errs


def _structure(prof):
    d, errs = prof.data, []
    if not isinstance(d, dict):
        return [prof.err("profile must be a JSON object")]
    for k in d:
        if k not in TOP_KEYS:
            errs.append(prof.err("unknown key %r" % k, k))
    f = d.get("format")
    if isinstance(f, bool) or not isinstance(f, int) or f != 1:
        errs.append(prof.err("'format' must be the integer 1", "format"))
    name = d.get("name")
    try:
        check_name(name)
        if name != Path(prof.path).stem:
            errs.append(prof.err("name %r must equal the file name %s.json" % (name, Path(prof.path).stem), "name"))
    except ProfileError as e:
        errs.append(prof.err(e.errors[0], "name"))
    if "description" in d and not isinstance(d["description"], str):
        errs.append(prof.err("'description' must be a string", "description"))
    if "allow_same_family_review" in d and not isinstance(d["allow_same_family_review"], bool):
        errs.append(prof.err("'allow_same_family_review' must be true or false", "allow_same_family_review"))
    roles = d.get("roles")
    if "roles" not in d:
        errs.append(prof.err("missing 'roles'"))
    elif not isinstance(roles, dict):
        errs.append(prof.err("'roles' must be an object", "roles"))
    else:
        for r in roles:
            if r not in ROLES:
                errs.append(prof.err("unknown role %r (roles are %s)" % (r, ", ".join(ROLES)), "roles", r))
        for r in ROLES:
            if r not in roles:
                errs.append(prof.err("missing role %r" % r, "roles"))
            else:
                errs.extend(_entry_errors(prof, roles[r], ("roles", r), "role %r" % r))
    fb = d.get("review_fallback", [])
    if not isinstance(fb, list):
        errs.append(prof.err("'review_fallback' must be a list", "review_fallback"))
    else:
        for i, entry in enumerate(fb):
            errs.extend(_entry_errors(prof, entry, ("review_fallback", i), "review_fallback[%d]" % i))
    return errs


# ---- live listings --------------------------------------------------------------------------

class ListingError(ValueError):
    pass


def _codex_listing(text):
    cat = json.loads(text)
    items = cat["models"] if isinstance(cat, dict) else cat
    if not isinstance(items, list):
        raise ValueError("unexpected catalog shape")
    out = {}
    for m in items:
        if isinstance(m, dict) and m.get("visibility") == "list" and isinstance(m.get("slug"), str):
            out[m["slug"]] = [e.get("effort") for e in m.get("supported_reasoning_levels", [])
                              if isinstance(e, dict)]
    return out


def _version(argv, wenv, runner):
    """First line of `<harness> --version`, or None when it cannot be read."""
    r = runner(argv, wenv, LIST_TIMEOUT)
    if r["timed_out"] or r["rc"] != 0:
        return None
    lines = (r["stdout"].strip() or r["stderr"].strip()).splitlines()
    return lines[0][:200] if lines else None


def listings(env, harnesses, runner=None, meta=None):
    """Live listings for `harnesses`: {'codex': {slug: [efforts]}, 'agy': [ids], 'claude': None}.

    `runner(argv, env, timeout)` returns run_tool's dict; inject a fake in tests. When `meta` is a dict it
    receives {harness: {'version', 'sha256'}} (sha256 of the raw listing; both None for claude)."""
    runner = runner or (lambda argv, e, t: E.run_tool(argv, e, t))
    wenv = E.worker_env(env, extras={k: env[k] for k in ("CODEX_HOME",) if k in env})
    out = {}
    want_meta = meta is not None  # versions cost extra tool calls: only when the caller asked
    meta = {} if meta is None else meta
    for h in sorted(set(harnesses)):
        if h == "claude":
            out[h] = None
            meta[h] = {"version": None, "sha256": None}
        elif h == "codex":
            r = runner(["codex", "--no-daemon", "debug", "models", "--bundled"], wenv, LIST_TIMEOUT)
            if r["timed_out"]:
                raise ListingError("codex listing timed out")
            if r["rc"] != 0:
                raise ListingError("codex listing failed (rc %s): %s" % (r["rc"], r["stderr"].strip()[:200]))
            try:
                out[h] = _codex_listing(r["stdout"])
            except (ValueError, KeyError, TypeError) as e:
                raise ListingError("codex listing unparseable: %s" % e)
            meta[h] = {"version": _version(["codex", "--no-daemon", "--version"], wenv, runner)
                       if want_meta else None,
                       "sha256": hashlib.sha256(r["stdout"].encode("utf-8")).hexdigest()}
        elif h == "agy":
            err = None
            for _ in range(models.LIST_ATTEMPTS):
                r = runner(["agy", "models"], wenv, LIST_TIMEOUT)
                if r["timed_out"]:
                    err = "agy listing timed out"
                elif r["rc"] != 0:
                    err = "agy listing failed (rc %s): %s" % (r["rc"], r["stderr"].strip()[:200])
                else:
                    try:
                        out[h] = [i for i, _ in models.parse_listing(r["stdout"])]
                        meta[h] = {"version": _version(["agy", "--version"], wenv, runner) if want_meta else None,
                                   "sha256": hashlib.sha256(r["stdout"].encode("utf-8")).hexdigest()}
                        err = None
                        break
                    except models.ModelError as e:
                        err = "agy listing unparseable: %s" % e
            if err:
                raise ListingError(err)
        else:
            raise ListingError("unknown harness %r" % h)
    return out


def harnesses_used(prof):
    return sorted({e["harness"] for _, _, e in _entries(prof.data) if isinstance(e.get("harness"), str)})


def _entries(d):
    """(label, path, entry) for each role then each fallback entry."""
    for r in ROLES:
        yield "role %r" % r, ("roles", r), d["roles"][r]
    for i, e in enumerate(d.get("review_fallback", [])):
        yield "review_fallback[%d]" % i, ("review_fallback", i), e


# ---- validate -------------------------------------------------------------------------------

def validate(prof, lists):
    """Errors (each '<path>:<line>: ...') against live `listings`; empty when the profile is usable."""
    errs = []
    d = prof.data
    for label, path, e in _entries(d):
        h, m, ef = e["harness"], e["model"], e.get("effort")
        fam = family(m)
        if h == "codex":
            if fam != "openai":
                errs.append(prof.err("%s: model %r does not match harness codex (codex runs gpt-* models)"
                                     % (label, m), *path, "model"))
                continue
            listing = (lists or {}).get("codex") or {}
            if m not in listing:
                errs.append(prof.err("%s: unknown model %r: not listed (visibility 'list') by codex" % (label, m),
                                     *path, "model"))
            elif ef is not None and ef not in listing[m]:
                errs.append(prof.err("%s: effort %r unsupported by %s (supported: %s)"
                                     % (label, ef, m, ", ".join(listing[m])), *path, "effort"))
        elif h == "agy":
            if fam not in ("google", "anthropic") or m in CLAUDE_ALIASES:
                errs.append(prof.err("%s: model %r does not match harness agy (agy runs gemini-* and claude-* ids)"
                                     % (label, m), *path, "model"))
            elif m not in ((lists or {}).get("agy") or []):
                errs.append(prof.err("%s: unknown model %r: not printed by `agy models`" % (label, m),
                                     *path, "model"))
        elif h == "claude":
            if fam != "anthropic":
                errs.append(prof.err("%s: model %r does not match harness claude (aliases %s or claude-* ids)"
                                     % (label, m, ", ".join(CLAUDE_ALIASES)), *path, "model"))
            elif m not in CLAUDE_ALIASES and not CLAUDE_ID.fullmatch(m):
                errs.append(prof.err("%s: unknown model %r (claude alias/pattern check)" % (label, m),
                                     *path, "model"))
    errs.extend(same_family_errors(prof))
    return errs


def same_family_errors(prof):
    d = prof.data
    if d.get("allow_same_family_review") is True:
        return []
    code = family(d["roles"]["code"]["model"])
    errs = []
    chain = [("role 'review'", ("roles", "review"), d["roles"]["review"])]
    chain += [(l, p, e) for l, p, e in _entries(d) if l.startswith("review_fallback")]
    for label, path, e in chain:
        if code is not None and family(e["model"]) == code:
            errs.append(prof.err("%s: same-family review (%s) equals the code role's family; set "
                                 "allow_same_family_review to true to opt in" % (label, code), *path, "model"))
    return errs


def listing_notes(prof):
    """Notes a display must carry about how validation was done."""
    return [CLAUDE_NOTE] if "claude" in harnesses_used(prof) else []


# ---- resolved table -------------------------------------------------------------------------

def _row(e):
    return {"harness": e["harness"], "model": e["model"], "effort": e.get("effort"), "family": family(e["model"])}


def resolved_table(prof):
    d = prof.data
    return {
        "name": d["name"],
        "source": prof.source,
        "roles": {r: _row(d["roles"][r]) for r in ROLES},
        "review_fallback": [_row(e) for e in d.get("review_fallback", [])],
        "allow_same_family_review": bool(d.get("allow_same_family_review", False)),
    }


def _canonical(resolved):
    """The digested content: everything that routes, not where the file lives."""
    keys = ("name", "roles", "review_fallback", "allow_same_family_review")
    return json.dumps({k: resolved[k] for k in keys}, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def table_digest(resolved):
    return hashlib.sha256(_canonical(resolved).encode("utf-8")).hexdigest()


def file_sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _line(prefix, row):
    eff = " [%s]" % row["effort"] if row["effort"] else ""
    return "%s -> %s%s via %s" % (prefix, row["model"], eff, row["harness"])


def format_table(resolved):
    lines = ["routing profile: %s (%s)" % (resolved["name"], resolved["source"])]
    for r in ROLES:
        line = _line(r, resolved["roles"][r])
        if r == "orchestrate":
            line += " (recorded; the supervisor does not launch it)"
        lines.append(line)
    for n, row in enumerate(resolved["review_fallback"], 1):
        lines.append(_line("review fallback %d" % n, row))
    if resolved["allow_same_family_review"]:
        code = resolved["roles"]["code"]["family"]
        review = [resolved["roles"]["review"]] + resolved["review_fallback"]
        for row in review:
            if row["family"] == code:
                lines.append("WARNING: same-family review (%s) allowed by profile %s" % (code, resolved["name"]))
                break
    return lines


# ---- selection ------------------------------------------------------------------------------

def relative_path(prof):
    """The path recorded in models.json: repository-relative for a shipped file, project-relative otherwise."""
    name = Path(prof.path).name
    return ("skills/glab-overseer/profiles/" if prof.source == "shipped" else ".overseer/profiles/") + name


def load_validated(root, name, env=None, runner=None, shipped_dir=None):
    """Find, load and live-validate profile `name`. Returns (profile, lists, meta).

    Raises ProfileError (every '<path>:<line>: <message>') or ListingError; nothing is written."""
    path, source = find(name, root, shipped_dir)
    prof = load(path, source)
    meta = {}
    lists = listings(os.environ if env is None else env, harnesses_used(prof), runner, meta)
    errs = validate(prof, lists)
    if errs:
        raise ProfileError(errs)
    return prof, lists, meta


def selection_record(prof, meta, now):
    resolved = resolved_table(prof)
    return {"name": prof.name, "source": prof.source, "path": relative_path(prof),
            "file_sha256": file_sha256(prof.path), "table": resolved,
            "table_digest": table_digest(resolved),
            "allow_same_family_review": resolved["allow_same_family_review"],
            "validated_at": now, "listings": {h: dict(m) for h, m in sorted(meta.items())}}


def selection_file(root, sel):
    """The profile file a stored selection names: the shipped directory or the project's own."""
    base = SHIPPED_DIR if sel["source"] == "shipped" else Path(root) / ".overseer" / "profiles"
    return base / (sel["name"] + ".json")


def selection_lines(sel):
    """The display block of a stored selection: the table, then how validation was done."""
    lines = format_table(sel["table"])
    if any(r["harness"] == "claude" for r in list(sel["table"]["roles"].values()) + sel["table"]["review_fallback"]):
        lines.append(CLAUDE_NOTE)
    return lines
