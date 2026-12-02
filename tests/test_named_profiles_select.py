"""`models --profile` / `--clear-profile`, approval coverage and display of a selected routing profile."""
import json
import os
import shutil

import test_named_profiles_default as D
from helpers import install_fake_codex, set_fake_codex_mode

from overseer import approval, models, plan as P, profile, routing_profiles as RP

SHIPPED = str(RP.SHIPPED_DIR / "astra-sol-neon.json")
SAME_FAMILY = {
    "format": 1, "name": "fam", "description": "same family on purpose",
    "roles": {
        "orchestrate": {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"},
        "code": {"harness": "claude", "model": "claude-sonnet-5-5", "effort": "high"},
        "review": {"harness": "agy", "model": "claude-sonnet-5-5-high"},
    },
    "allow_same_family_review": True,
}


class Case(D.DefaultCase):
    def setUp(self):
        super().setUp()
        self.codex_state = os.path.join(self.tmp, "codex-state")
        install_fake_codex(self.shims, self.codex_state)

    def models_path(self):
        return os.path.join(self.root, ".overseer", "models.json")

    def models_obj(self):
        with open(self.models_path()) as f:
            return json.load(f)

    def project_profile(self, name, obj=None, text=None):
        d = os.path.join(self.root, ".overseer", "profiles")
        os.makedirs(d, exist_ok=True)
        if obj is None:
            with open(SHIPPED) as f:
                obj = json.load(f)
        obj = dict(obj, name=name)
        path = os.path.join(d, name + ".json")
        with open(path, "w") as f:
            f.write(text if text is not None else json.dumps(obj, indent=2) + "\n")
        return path

    def select(self, name="astra-sol-neon"):
        rc, out, err = self.cli("models", "--profile", name)
        self.assertEqual(rc, 0, err)
        return out

    def approve(self, *extra):
        return self.cli("plan", "approve", self.plan_file(), "--approver", "me", *extra)

    def approval_obj(self):
        with open(os.path.join(self.root, ".overseer", "plans", "demo", "approval.json")) as f:
            return json.load(f)


class Select(Case):
    def test_select_writes_the_key_and_prints_the_table(self):
        os.unlink(self.models_path())
        out = self.select()
        self.assertEqual(out.splitlines(), [
            "routing profile: astra-sol-neon (shipped)",
            "orchestrate -> gpt-6.2-astra [high] via codex (recorded; the supervisor does not launch it)",
            "code -> gpt-6.2-sol [high] via codex",
            "review -> gemini-4-neon-high via agy",
            "review fallback 1 -> claude-sonnet-5-5-high via agy",
            "review fallback 2 -> claude-sonnet-5-5 [high] via claude",
            "claude: no live listing; alias/pattern check"])
        sel = self.models_obj()["routing_profile"]
        self.assertEqual(sorted(self.models_obj()), ["routing_profile"])  # a host is not required
        self.assertEqual((sel["name"], sel["source"], sel["path"]),
                         ("astra-sol-neon", "shipped", "skills/glab-overseer/profiles/astra-sol-neon.json"))
        self.assertEqual(sel["file_sha256"], RP.file_sha256(SHIPPED))
        self.assertEqual(sel["table_digest"], RP.table_digest(sel["table"]))
        self.assertEqual(sel["table"]["roles"]["code"]["model"], "gpt-6.2-sol")
        self.assertIs(sel["allow_same_family_review"], False)
        self.assertRegex(sel["validated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(sorted(sel["listings"]), ["agy", "claude", "codex"])
        self.assertEqual(sel["listings"]["codex"]["version"], "codex-cli 0.172.0")
        self.assertEqual(sel["listings"]["agy"]["version"], "agy 0.0")
        with open(os.path.join(D.FIX, "agy_models_gemini4.txt"), "rb") as f:
            self.assertEqual(sel["listings"]["agy"]["sha256"], D.sha(f.read()))
        self.assertEqual(sel["listings"]["claude"], {"version": None, "sha256": None})
        self.assertNotIn("OPENAI_API_KEY", json.dumps(self.models_obj()))

    def test_select_keeps_the_host_record_and_models_host_keeps_the_selection(self):
        self.normalised("models", "--host", "google")
        self.select()
        rec = self.models_obj()
        self.assertEqual(rec["host"], "google")
        self.assertIn("routing_profile", rec)
        out = self.normalised("models", "--host", "google", "--refresh")
        self.assertEqual(out["rc"], 0)
        self.assertEqual(self.models_obj()["routing_profile"], rec["routing_profile"])
        self.normalised("models", "--host", "claude")
        self.assertEqual(self.models_obj()["host"], "claude")
        self.assertEqual(self.models_obj()["routing_profile"], rec["routing_profile"])
        self.assertIsNotNone(models.load_valid(self.root))

    def test_selection_only_file_lets_host_resolution_run_without_a_warning(self):
        os.unlink(self.models_path())
        self.select()
        rc, out, err = self.cli("models", "--host", "google")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("routing_profile", self.models_obj())
        self.assertEqual(self.models_obj()["host"], "google")

    def test_models_without_host_prints_the_table_and_host_lines_only_if_recorded(self):
        os.unlink(self.models_path())
        self.select()
        rc, out, err = self.cli("models")
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith("routing profile: astra-sol-neon (shipped)\n"))
        self.assertNotIn("host:", out)
        self.normalised("models", "--host", "google")
        rc, out, err = self.cli("models")
        self.assertIn("host: google", out)
        self.assertIn("routing profile: astra-sol-neon", out)

    def test_invalid_profile_writes_nothing_and_exits_2_with_path_line(self):
        before = open(self.models_path(), "rb").read()
        path = self.project_profile("bad", text=json.dumps(
            dict(json.load(open(SHIPPED)), name="bad", roles={
                "orchestrate": {"harness": "codex", "model": "gpt-6.2-astra", "effort": "high"},
                "code": {"harness": "codex", "model": "gpt-6.2-nope", "effort": "high"},
                "review": {"harness": "agy", "model": "gemini-4-neon-high"}}), indent=2) + "\n")
        rc, out, err = self.cli("models", "--profile", "bad")
        self.assertEqual((rc, out), (2, ""))
        self.assertRegex(err, r"bad\.json:\d+: role 'code': unknown model 'gpt-6\.2-nope'")
        line = [i for i, l in enumerate(open(path).read().splitlines(), 1) if "gpt-6.2-nope" in l][0]
        self.assertIn("%s:%d:" % (path, line), err)
        self.assertEqual(open(self.models_path(), "rb").read(), before)
        events = open(os.path.join(self.root, ".overseer", "events.jsonl")).read() \
            if os.path.exists(os.path.join(self.root, ".overseer", "events.jsonl")) else ""
        self.assertNotIn("routing-profile-selected", events)

    def test_unknown_reserved_and_colliding_names_exit_2(self):
        for name in ("nope", "default", "zf1-annot"):
            rc, out, err = self.cli("models", "--profile", name)
            self.assertEqual(rc, 2, name)
        self.project_profile("astra-sol-neon")
        rc, out, err = self.cli("models", "--profile", "astra-sol-neon")
        self.assertEqual(rc, 2)
        self.assertIn(SHIPPED, err)
        self.assertIn(os.path.join(self.root, ".overseer", "profiles", "astra-sol-neon.json"), err)
        self.assertNotIn("routing_profile", self.models_obj())

    def test_codex_listing_failure_exits_2_without_writing(self):
        before = open(self.models_path(), "rb").read()
        os.unlink(os.path.join(self.codex_state, "catalog.json"))
        rc, out, err = self.cli("models", "--profile", "astra-sol-neon")
        self.assertEqual(rc, 2)
        self.assertEqual(open(self.models_path(), "rb").read(), before)

    def test_clear_restores_default_resolution(self):
        before = open(self.models_path(), "rb").read()
        self.select()
        self.assertNotEqual(open(self.models_path(), "rb").read(), before)
        rc, out, err = self.cli("models", "--clear-profile")
        self.assertEqual((rc, out.strip()), (0, "routing profile: default"))
        self.assertEqual(open(self.models_path(), "rb").read(), before)
        self.assertIsNone(models.selection(self.root))
        self.assertIsNotNone(models.load_valid(self.root))
        os.unlink(self.models_path())
        self.select()
        self.cli("models", "--clear-profile")
        self.assertFalse(os.path.exists(self.models_path()))  # nothing left but the selection: removed
        rc, out, err = self.cli("models", "--clear-profile")  # idempotent
        self.assertEqual((rc, out.strip()), (0, "routing profile: default"))

    def test_models_without_host_or_selection_still_requires_host(self):
        os.unlink(self.models_path())
        with self.assertRaises(SystemExit):
            self.cli("models")

    def test_profile_and_clear_together_and_zf1_are_refused(self):
        rc, out, err = self.cli("models", "--profile", "astra-sol-neon", "--clear-profile")
        self.assertEqual(rc, 1)
        self.assertNotIn("routing_profile", self.models_obj())
        rc, out, err = self.cli("--routing-profile", "zf1-annot", "models", "--profile", "astra-sol-neon")
        self.assertNotEqual(rc, 0)


class Approve(Case):
    def test_approve_with_a_profile_stores_the_routing_block_and_covers_it(self):
        self.select()
        rc, out, err = self.approve()
        self.assertEqual(rc, 0, err)
        appr, sel = self.approval_obj(), self.models_obj()["routing_profile"]
        self.assertEqual(appr["routing"], {"profile": "astra-sol-neon", "file_sha256": sel["file_sha256"],
                                           "table_digest": sel["table_digest"], "allow_same_family_review": False})
        lines = out.splitlines()
        table = lines[lines.index("routing profile: astra-sol-neon (shipped)"):]
        self.assertLess(lines.index("routing profile: astra-sol-neon (shipped)"),
                        [i for i, l in enumerate(lines) if l.startswith("digest:")][0])
        self.assertIn("code -> gpt-6.2-sol [high] via codex", table)
        plan = approval.effective_plan(self.root, "demo")
        drafts = json.load(open(os.path.join(self.root, ".overseer", "plans", "demo", "issues.json")))["drafts"]
        self.assertEqual(appr["digest"], P.approval_digest(plan, drafts, appr["routing"]))
        self.assertNotEqual(appr["digest"], P.approval_digest(plan, drafts))
        changed = dict(appr["routing"], table_digest="0" * 64)
        self.assertNotEqual(appr["digest"], P.approval_digest(plan, drafts, changed))
        self.assertEqual(approval.require_approval(self.root, "demo")["digest"], appr["digest"])

    def test_approve_refuses_when_live_validation_fails(self):
        self.select()
        with open(os.path.join(self.codex_state, "catalog.json"), "w") as f:
            json.dump({"models": [{"slug": "gpt-6.2-astra", "visibility": "list",
                                   "supported_reasoning_levels": [{"effort": "high"}]}]}, f)
        rc, out, err = self.approve()
        self.assertEqual(rc, 1)
        self.assertIn("no longer validates", err)
        self.assertIn("gpt-6.2-sol", err)
        self.assertFalse(os.path.exists(os.path.join(self.root, ".overseer", "plans", "demo", "approval.json")))

    def test_approve_refuses_a_profile_file_edited_after_selection(self):
        self.project_profile("mine")
        self.select("mine")
        path = self.project_profile("mine", text=open(self.project_profile("mine")).read() + "\n")
        rc, out, err = self.approve()
        self.assertEqual(rc, 1)
        self.assertIn("changed since it was selected", err)

    def assert_stop(self, needle):
        with self.assertRaises(approval.ApprovalError) as cm:
            approval.require_approval(self.root, "demo")
        self.assertIn(needle, str(cm.exception))
        with self.assertRaises(approval.ApprovalError):
            approval.effective_plan(self.root, "demo")
        rc, out, err = self.cli("next")
        self.assertEqual(rc, 0)
        self.assertIn("stop plan:demo", out)
        self.assertIn(needle, out)

    def test_editing_the_profile_file_after_approval_stops(self):
        path = self.project_profile("mine")
        self.select("mine")
        self.assertEqual(self.approve()[0], 0)
        self.assertEqual(self.cli("next")[1], "dispatch alpha\n")
        with open(path, "a") as f:
            f.write("\n")
        self.assert_stop("file .overseer/profiles/mine.json changed since approval")

    def test_switching_the_profile_after_approval_stops(self):
        self.select()
        self.assertEqual(self.approve()[0], 0)
        self.project_profile("other")
        self.select("other")
        self.assert_stop("routing profile changed from astra-sol-neon to other since approval")

    def test_clearing_the_profile_after_approval_stops(self):
        self.select()
        self.assertEqual(self.approve()[0], 0)
        self.cli("models", "--clear-profile")
        self.assert_stop("astra-sol-neon was selected when this plan was approved and is now cleared")

    def test_selecting_a_profile_after_a_default_approval_stops(self):
        self.assertEqual(self.approve()[0], 0)
        self.assertEqual(self.cli("next")[1], "dispatch alpha\n")
        self.select()
        self.assert_stop("astra-sol-neon was selected after this plan was approved")
        self.cli("models", "--clear-profile")
        self.assertEqual(self.cli("next")[1], "dispatch alpha\n")

    def test_default_approval_digest_is_what_it_always_was(self):
        rc, out, err = self.approve()
        self.assertEqual(rc, 0, err)
        self.assertIn("digest: 0718b6d345d37206f111ae0036e5724558da696041c4d3d4a71e10b8d60e581e", out)
        self.assertNotIn("routing", self.approval_obj())
        self.assertNotIn("routing profile", out)

    def test_reapproval_under_a_new_profile_updates_the_digest(self):
        self.assertEqual(self.approve()[0], 0)
        first = self.approval_obj()["digest"]
        self.select()
        rc, out, err = self.approve()
        self.assertEqual(rc, 0, err)
        self.assertIn("status: updated", out)
        self.assertNotEqual(self.approval_obj()["digest"], first)
        self.assertEqual(self.cli("next")[1], "dispatch alpha\n")

    def test_zf1_annot_digest_unchanged(self):
        self.assertEqual(profile.profile_digest("zf1-annot"), D.ZF1_DIGEST)


class Display(Case):
    def test_status_prints_the_table_after_the_plan_lines(self):
        self.select()
        self.approve()
        rc, out, err = self.cli("status")
        lines = out.splitlines()
        self.assertEqual(lines[0], "plan demo: slots 0/3 (project 0/12)")
        self.assertEqual(lines[2], "routing profile: astra-sol-neon (shipped)")
        self.assertIn("review fallback 2 -> claude-sonnet-5-5 [high] via claude", lines)
        rc, out, err = self.cli("status", "--json")
        self.assertEqual(json.loads(out)["routing_profile"]["name"], "astra-sol-neon")

    def test_public_report_has_a_routing_section_only_with_a_profile(self):
        self.approve()
        out = os.path.join(self.tmp, "r0")
        self.cli("report", "--public", "--out", out)
        self.assertNotIn("Routing", open(os.path.join(out, "report.md")).read())
        self.assertNotIn("routing", json.load(open(os.path.join(out, "report.json"))))
        self.cli("models", "--profile", "astra-sol-neon")
        self.approve()
        out = os.path.join(self.tmp, "r1")
        self.assertEqual(self.cli("report", "--public", "--out", out)[0], 0)
        md = open(os.path.join(out, "report.md")).read()
        self.assertIn("## Routing\n\n    routing profile: astra-sol-neon (shipped)\n", md)
        self.assertIn("    code -> gpt-6.2-sol [high] via codex\n", md)
        self.assertEqual(json.load(open(os.path.join(out, "report.json")))["routing"]["profile"], "astra-sol-neon")

    def test_same_family_warning_in_status_approve_and_report(self):
        self.project_profile("fam", SAME_FAMILY)
        self.select("fam")
        warn = "WARNING: same-family review (anthropic) allowed by profile fam"
        rc, out, err = self.approve()
        self.assertEqual(rc, 0, err)
        self.assertIn(warn, out.splitlines())
        self.assertIn(warn, self.cli("status")[1].splitlines())
        rep = os.path.join(self.tmp, "r")
        self.cli("report", "--public", "--out", rep)
        self.assertIn(warn, open(os.path.join(rep, "report.md")).read())

    def test_same_family_without_opt_in_is_refused_at_selection(self):
        self.project_profile("fam", dict(SAME_FAMILY, allow_same_family_review=False))
        rc, out, err = self.cli("models", "--profile", "fam")
        self.assertEqual(rc, 2)
        self.assertIn("same-family review (anthropic)", err)
        self.assertNotIn("routing_profile", self.models_obj())

    def test_no_warning_without_the_opt_in(self):
        self.select()
        self.assertNotIn("WARNING", self.cli("status")[1])
