import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "skills", "glab-overseer", "scripts"))
from overseer import models, profile, routing_profiles as RP  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures" / "named_profiles"
SHIPPED = RP.SHIPPED_DIR
ZF1_DIGEST = "65478fcfef501980cb3d6ca7e68a4a11a3106f6a49a15a026a17c1341b441bab"

BASE = {
    "format": 1, "name": "t1", "description": "d",
    "roles": {
        "orchestrate": {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"},
        "code": {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high"},
        "review": {"harness": "agy", "model": "gemini-4-neon-high"},
    },
    "review_fallback": [
        {"harness": "agy", "model": "claude-sonnet-5-5-high"},
        {"harness": "claude", "model": "claude-sonnet-5-5", "effort": "high"},
    ],
    "allow_same_family_review": False,
}


def lists():
    return {"codex": RP._codex_listing((FIX / "codex_models.json").read_text()),
            "agy": [i for i, _ in models.parse_listing((FIX / "agy_models.txt").read_text())],
            "claude": None}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, obj, name="t1", text=None):
        d = self.root / ".overseer" / "profiles"
        d.mkdir(parents=True, exist_ok=True)
        p = d / (name + ".json")
        p.write_text(text if text is not None else json.dumps(obj, indent=2) + "\n")
        return p

    def mutated(self, fn, name="t1"):
        o = copy.deepcopy(BASE)
        o["name"] = name
        fn(o)
        return self.write(o, name)

    def load_errors(self, fn):
        p = self.mutated(fn)
        with self.assertRaises(RP.ProfileError) as cm:
            RP.load(p)
        return p, cm.exception.errors

    def line_of(self, p, needle, nth=1):
        n = 0
        for i, line in enumerate(p.read_text().splitlines(), 1):
            if needle in line:
                n += 1
                if n == nth:
                    return i
        raise AssertionError(needle)

    def validate(self, fn):
        p = self.mutated(fn)
        return p, RP.validate(RP.load(p), lists())


class Shipped(Base):
    def test_astra_sol_neon_ships_and_validates(self):
        path, source = RP.find("astra-sol-neon", self.root)
        self.assertEqual(source, "shipped")
        prof = RP.load(path)
        self.assertEqual(RP.validate(prof, lists()), [])
        t = RP.resolved_table(prof)
        self.assertEqual(t["roles"]["orchestrate"], {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high", "family": "openai"})
        self.assertEqual(t["roles"]["code"]["model"], "gpt-6.2-sol")
        self.assertEqual(t["roles"]["review"], {"harness": "agy", "model": "gemini-4-neon-high", "effort": None, "family": "google"})
        self.assertEqual([(r["harness"], r["model"], r["effort"]) for r in t["review_fallback"]],
                         [("agy", "claude-sonnet-5-5-high", None), ("claude", "claude-sonnet-5-5", "high")])
        self.assertEqual(prof.data["description"], "Astra orchestrates, Sol writes, Neon reviews")
        self.assertEqual(RP.listing_notes(prof), ["claude: no live listing; alias/pattern check"])
        self.assertEqual(len(RP.file_sha256(path)), 64)

    def test_format_table(self):
        t = RP.resolved_table(RP.load(SHIPPED / "astra-sol-neon.json"))
        self.assertEqual(RP.format_table(t), [
            "routing profile: astra-sol-neon (shipped)",
            "orchestrate -> gpt-6.2-astra [high] via codex (recorded; the supervisor does not launch it)",
            "code -> gpt-6.2-sol [high] via codex",
            "review -> gemini-4-neon-high via agy",
            "review fallback 1 -> claude-sonnet-5-5-high via agy",
            "review fallback 2 -> claude-sonnet-5-5 [high] via claude",
        ])

    def test_zf1_annot_untouched(self):
        self.assertEqual(profile.profile_digest("zf1-annot"), ZF1_DIGEST)


class Refusals(Base):
    def test_unknown_key_line(self):
        p, errs = self.load_errors(lambda o: o["roles"]["code"].update(bogus=1))
        self.assertIn("%s:%d: unknown key 'bogus'" % (p, self.line_of(p, '"bogus"')), errs[0])

    def test_unknown_top_key(self):
        p, errs = self.load_errors(lambda o: o.update(extra=1))
        self.assertTrue(any("%s:%d: unknown key 'extra'" % (p, self.line_of(p, '"extra"')) in e for e in errs))

    def test_missing_role_names_roles_line(self):
        p, errs = self.load_errors(lambda o: o["roles"].pop("review"))
        self.assertEqual(errs, ["%s:%d: missing role 'review'" % (p, self.line_of(p, '"roles"'))])

    def test_unknown_harness(self):
        p, errs = self.load_errors(lambda o: o["roles"]["code"].update(harness="gemini-cli"))
        self.assertIn("%s:%d: unknown harness" % (p, self.line_of(p, '"gemini-cli"')), errs[0])

    def test_unknown_model(self):
        p, errs = self.validate(lambda o: o["roles"]["code"].update(model="gpt-9-nope"))
        self.assertEqual(len(errs), 1)
        self.assertIn("%s:%d: role 'code': unknown model 'gpt-9-nope'" % (p, self.line_of(p, "gpt-9-nope")), errs[0])

    def test_model_not_listed_by_harness(self):
        p, errs = self.validate(lambda o: o["roles"]["review"].update(model="gemini-4-carbon-high"))
        self.assertIn("%s:%d: role 'review': unknown model" % (p, self.line_of(p, "gemini-4-carbon-high")), errs[0])

    def test_hidden_codex_model_is_not_listed(self):
        _, errs = self.validate(lambda o: o["roles"]["code"].update(model="gpt-6.2-hidden"))
        self.assertIn("unknown model", errs[0])

    def test_gemini_id_under_codex(self):
        p, errs = self.validate(lambda o: o["roles"]["orchestrate"].update(model="gemini-4-neon-high"))
        self.assertIn("%s:%d: role 'orchestrate': model 'gemini-4-neon-high' does not match harness codex"
                      % (p, self.line_of(p, "gemini-4-neon-high")), errs[0])

    def test_bad_effort(self):
        p, errs = self.validate(lambda o: o["roles"]["code"].update(effort="xhigh"))
        self.assertIn("%s:%d: role 'code': effort 'xhigh' unsupported" % (p, self.line_of(p, '"xhigh"')), errs[0])

    def test_codex_requires_effort(self):
        _, errs = self.load_errors(lambda o: o["roles"]["code"].pop("effort"))
        self.assertIn("codex requires an 'effort'", errs[0])

    def test_agy_effort_must_match_suffix(self):
        _, errs = self.load_errors(lambda o: o["roles"]["review"].update(effort="low"))
        self.assertIn("agy encodes effort in the model id", errs[0])
        p = self.mutated(lambda o: o["roles"]["review"].update(effort="high"))
        RP.load(p)

    def test_bad_review_fallback_entry(self):
        def fn(o):
            o["review_fallback"][1] = {"harness": "claude", "model": "claude-sonnet-5-5", "effort": "ultra"}
        p, errs = self.load_errors(fn)
        self.assertIn("%s:%d: review_fallback[1]: effort 'ultra'" % (p, self.line_of(p, '"ultra"')), errs[0])

    def test_unlisted_fallback_entry(self):
        p, errs = self.validate(lambda o: o["review_fallback"][0].update(model="claude-haiku-9-high"))
        self.assertIn("%s:%d: review_fallback[0]: unknown model" % (p, self.line_of(p, "claude-haiku-9-high")), errs[0])

    def test_claude_harness_with_agy_suffix(self):
        def fn(o):
            o["review_fallback"][1] = {"harness": "claude", "model": "claude-sonnet-5-5-high"}
        p, errs = self.load_errors(fn)
        self.assertIn("%s:%d: review_fallback[1]: claude-harness model 'claude-sonnet-5-5-high'" % (p, self.line_of(p, "claude-sonnet-5-5-high", 2)), errs[0])
        self.assertIn("'effort' field", errs[0])

    def test_fallback_same_family_as_code(self):
        def fn(o):
            o["review_fallback"].append({"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"})
        p, errs = self.validate(fn)
        self.assertEqual(len(errs), 1)
        self.assertIn("%s:%d: review_fallback[2]: same-family review (openai)" % (p, self.line_of(p, "gpt-6.2-astra", 2)), errs[0])

    def test_all_errors_collected(self):
        def fn(o):
            o["roles"]["code"].update(bogus=1)
            o["roles"].pop("review")
            o.update(extra=2)
        _, errs = self.load_errors(fn)
        self.assertGreaterEqual(len(errs), 3)

    def test_invalid_json_line(self):
        p = self.write(None, text='{\n  "format": 1,\n  "name": "t1",,\n}\n')
        with self.assertRaises(RP.ProfileError) as cm:
            RP.load(p)
        self.assertIn("%s:3: invalid JSON" % p, cm.exception.errors[0])

    def test_malformed_key_is_profile_error_with_line(self):
        p = self.write(None, text='{\n  "format": 1,\n  "bad\\q": 1\n}\n')
        with self.assertRaises(RP.ProfileError) as cm:
            RP.load(p)
        self.assertIn("%s:3: invalid JSON" % p, cm.exception.errors[0])

    def test_trailing_newline_name_refused(self):
        with self.assertRaises(RP.ProfileError):
            RP.check_name("t1\n")
        self.assertEqual(RP.check_name("t1"), "t1")

    def test_trailing_newline_claude_model_refused(self):
        def f(o):
            o["review_fallback"][1]["model"] = "claude-sonnet-5-5\n"
        p, errs = self.validate(f)
        self.assertTrue(any("unknown model" in e for e in errs), errs)

    def test_name_must_match_file(self):
        o = copy.deepcopy(BASE)
        o["name"] = "other"
        p = self.write(o, "t1")
        with self.assertRaises(RP.ProfileError) as cm:
            RP.load(p)
        self.assertIn("must equal the file name", cm.exception.errors[0])


class SameFamily(Base):
    def both_gemini(self, o, allow):
        o["roles"]["code"] = {"harness": "agy", "model": "gemini-4-hydrogen-high"}
        o["allow_same_family_review"] = allow

    def test_refused_without_opt_in(self):
        p, errs = self.validate(lambda o: self.both_gemini(o, False))
        self.assertTrue(any("same-family review (google)" in e and "%s:%d:" % (p, self.line_of(p, "gemini-4-neon-high")) in e for e in errs))

    def test_accepted_with_opt_in_and_warning(self):
        p, errs = self.validate(lambda o: self.both_gemini(o, True))
        self.assertEqual(errs, [])
        lines = RP.format_table(RP.resolved_table(RP.load(p)))
        self.assertIn("WARNING: same-family review (google) allowed by profile t1", lines)

    def test_no_warning_when_cross_family(self):
        lines = RP.format_table(RP.resolved_table(RP.load(SHIPPED / "astra-sol-neon.json")))
        self.assertFalse(any(l.startswith("WARNING") for l in lines))


class Finding(Base):
    def test_collision_refused_naming_both_paths(self):
        shipped = self.root / "shipped"
        shipped.mkdir()
        (shipped / "t1.json").write_text("{}")
        proj = self.write(BASE)
        with self.assertRaises(RP.ProfileError) as cm:
            RP.find("t1", self.root, shipped_dir=shipped)
        msg = cm.exception.errors[0]
        self.assertIn(str(shipped / "t1.json"), msg)
        self.assertIn(str(proj), msg)

    def test_project_profile_found(self):
        p = self.write(BASE)
        self.assertEqual(RP.find("t1", self.root), (p, "project"))
        self.assertEqual(RP.load(p).source, "project")

    def test_shipped_name_in_project_is_refused_for_real(self):
        o = copy.deepcopy(BASE)
        o["name"] = "astra-sol-neon"
        self.write(o, "astra-sol-neon")
        with self.assertRaises(RP.ProfileError):
            RP.find("astra-sol-neon", self.root)

    def test_reserved_names_refused(self):
        for n in ("zf1-annot", "default"):
            with self.assertRaises(RP.ProfileError):
                RP.find(n, self.root)
            o = copy.deepcopy(BASE)
            o["name"] = n
            with self.assertRaises(RP.ProfileError) as cm:
                RP.load(self.write(o, n))
            self.assertIn("reserved", cm.exception.errors[0])

    def test_bad_names_refused(self):
        for n in ("../x", "A", "", "-a"):
            with self.assertRaises(RP.ProfileError):
                RP.find(n, self.root)

    def test_unknown_lists_available(self):
        with self.assertRaises(RP.ProfileError) as cm:
            RP.find("nope", self.root)
        self.assertIn("astra-sol-neon", cm.exception.errors[0])


class Digest(Base):
    def digest(self, fn):
        o = copy.deepcopy(BASE)
        fn(o)
        return RP.table_digest(RP.resolved_table(RP.load(self.write(o))))

    def test_digest_changes_on_every_field(self):
        base = self.digest(lambda o: None)
        self.assertEqual(base, self.digest(lambda o: None))
        changes = [
            lambda o: o["roles"]["orchestrate"].update(model="gpt-6.2-sol"),
            lambda o: o["roles"]["orchestrate"].update(effort="low"),
            lambda o: o["roles"]["code"].update(model="gpt-6.2-astra"),
            lambda o: o["roles"]["code"].update(effort="low"),
            lambda o: o["roles"]["review"].update(model="gemini-4-neon-low"),
            lambda o: o["roles"]["review"].update(harness="claude", model="claude-sonnet-5-5", effort="high"),
            lambda o: o["review_fallback"][0].update(model="claude-opus-5-5-high"),
            lambda o: o["review_fallback"][1].update(effort="low"),
            lambda o: o["review_fallback"][1].update(model="opus"),
            lambda o: o["review_fallback"].reverse(),
            lambda o: o["review_fallback"].pop(),
            lambda o: o.update(allow_same_family_review=True),
        ]
        seen = {base}
        for fn in changes:
            d = self.digest(fn)
            self.assertNotIn(d, seen)
            seen.add(d)

    def test_file_sha256_is_bytes(self):
        import hashlib
        p = self.write(BASE)
        self.assertEqual(RP.file_sha256(p), hashlib.sha256(p.read_bytes()).hexdigest())


class Listings(Base):
    def fake(self, codex=None, agy=None):
        calls = []

        def run(argv, env, timeout):
            calls.append((argv, dict(env), timeout))
            out = codex if argv[0] == "codex" else agy
            if isinstance(out, list):
                out = out.pop(0)
            return out
        return run, calls

    def ok(self, name):
        return {"rc": 0, "timed_out": False, "stdout": (FIX / name).read_text(), "stderr": ""}

    def test_listings_use_the_fixtures(self):
        run, calls = self.fake(self.ok("codex_models.json"), self.ok("agy_models.txt"))
        got = RP.listings({"PATH": "/usr/bin", "OPENAI_API_KEY": "x", "CODEX_HOME": "/c"}, ["codex", "agy", "claude"], run)
        self.assertEqual(got, lists())
        argvs = [c[0] for c in calls]
        self.assertIn(["codex", "--no-daemon", "debug", "models", "--bundled"], argvs)
        self.assertIn(["agy", "models"], argvs)
        self.assertEqual(len(argvs), 2)
        for _, env, timeout in calls:
            self.assertNotIn("OPENAI_API_KEY", env)
            self.assertEqual(env["CODEX_HOME"], "/c")
            self.assertGreater(timeout, 0)

    def test_agy_listing_retried(self):
        bad = {"rc": 1, "timed_out": False, "stdout": "", "stderr": "Error: timed out waiting for available models"}
        run, calls = self.fake(agy=[bad, self.ok("agy_models.txt")])
        self.assertIn("gemini-4-neon-high", RP.listings({}, ["agy"], run)["agy"])
        self.assertEqual(len(calls), 2)

    def test_failed_listing_names_harness(self):
        bad = {"rc": 3, "timed_out": False, "stdout": "", "stderr": "boom"}
        run, _ = self.fake(codex=bad)
        with self.assertRaisesRegex(RP.ListingError, "codex"):
            RP.listings({}, ["codex"], run)
        run, _ = self.fake(agy=[bad, bad])
        with self.assertRaisesRegex(RP.ListingError, "agy"):
            RP.listings({}, ["agy"], run)
        run, _ = self.fake(codex={"rc": None, "timed_out": True, "stdout": "", "stderr": ""})
        with self.assertRaisesRegex(RP.ListingError, "codex.*timed out"):
            RP.listings({}, ["codex"], run)


if __name__ == "__main__":
    unittest.main()
