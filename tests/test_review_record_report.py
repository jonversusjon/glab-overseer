"""Fallback rounds record the family that ran; non-google-host report rows stay as before the harness labels."""
import json
import os
import re
import time

import test_u6 as U6
from test_u5 import jload
from test_u6 import PASS, agy_out, claude_out

from overseer import models, store

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = os.path.join(HERE, "fixtures", "review_record_report", "claude_host_report.md")
FROZEN_JSON = os.path.join(HERE, "fixtures", "review_record_report", "claude_host_reviews.json")
QUOTA = "usage limit reached"


def listing():
    with open(os.path.join(HERE, "fixtures", "agy_models_gemini4.txt"), encoding="utf-8") as f:
        return f.read()


class Case(U6.Case):
    """Fake agy and claude binaries are shell shims written into the sandboxed PATH by the test itself."""

    def google_models(self, host):
        parsed = models.parse_listing(listing())
        google = dict(models.resolve_google(parsed, "hydrogen"), available=True, google_code="hydrogen")
        store.write_json_atomic(os.path.join(self.root, ".overseer", "models.json"), {
            "date": time.strftime("%Y-%m-%d", time.gmtime()), "host": host, "raw": listing(),
            "choices": {"claude": models.resolve_claude_via_agy(parsed), "google": google}})
        return google["review"]

    def fake(self, name, replies):
        """Binary `name`; `replies` maps an argv substring to a payload (first match wins, last is the default)."""
        body = 'echo "%s|$PWD|$*|0" >> %s; case "$*" in ' % (name, self.log)
        for i, (needle, payload) in enumerate(replies):
            f = os.path.join(self.tmp, "%s-%d.out" % (name, i))
            with open(f, "w") as fh:
                json.dump(payload, fh)
            body += '*%s*) cat %s;; ' % (needle, f) if needle else '*) cat %s;; ' % f
        self.author(body + "esac", name)

    def round_json(self, r=1):
        return jload(os.path.join(self.rdir(r), "round.json"))

    def public(self):
        out = os.path.join(self.tmp, "rep")
        rc, _, err = self.cli("report", "--public", "--out", out)
        self.assertEqual(rc, 0, err)
        with open(os.path.join(out, "report.md"), "rb") as f:
            md = f.read().decode()
        return md, jload(os.path.join(out, "report.json"))


class GoogleHost(Case):
    def test_cli_fallback_gives_verdict(self):
        self.done("google")
        self.google_models("google")
        self.fake("agy", [("", agy_out(PASS, error=QUOTA))])
        self.fake("claude", [("", claude_out(PASS))])
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"]), (0, "complete"), err)
        rd = self.round_json()
        for d in (rd, res):
            self.assertEqual((d["reviewer_family"], d["harness"], d["model"], d["cli_fallback"], d["same_family_fallback"]),
                             ("claude", "claude", "haiku", True, False))
        md, rep = self.public()
        self.assertIn("review r1 by claude via claude CLI haiku: PASS (claude CLI retry)", md)

    def test_same_family_fallback_gives_verdict(self):
        self.done("google")
        gem = self.google_models("google")
        self.fake("agy", [("claude-", agy_out(PASS, error=QUOTA)), ("", agy_out(PASS, "rev-g"))])
        self.fake("claude", [("", claude_out(PASS, error=QUOTA))])
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"]), (0, "complete"), err)
        self.assertEqual([c[0] for c in self.calls()], ["agy", "claude", "agy"])
        rd = self.round_json()
        for d in (rd, res):
            self.assertEqual((d["reviewer_family"], d["harness"], d["model"], d["cli_fallback"], d["same_family_fallback"]),
                             ("google", "agy", gem, True, True))
        md, rep = self.public()
        self.assertIn("review r1 by google via agy %s: PASS (claude CLI retry) (same-family fallback)" % gem, md)
        row = rep["plans"][0]["units"][0]["attempts"][0]["reviews"][0]
        self.assertEqual((row["reviewer_family"], row["reviewer_harness"], row["reviewer_model"]), ("google", "agy", gem))

    def test_google_host_round_still_renders_via_agy(self):
        self.done("google")
        self.google_models("google")
        self.fake("agy", [("", agy_out(PASS, "rev-conv"))])
        self.review()
        md, _ = self.public()
        self.assertRegex(md, r"review r1 by claude via agy claude-opus-\S+: PASS, 0 findings")


class ClaudeHost(Case):
    def test_same_family_fallback_records_host_family(self):
        self.done("claude")
        self.google_models("claude")
        self.fake("agy", [("", agy_out(PASS, error=QUOTA))])
        self.fake("claude", [("", claude_out(PASS))])
        rc, res, err = self.review()
        self.assertEqual((rc, res["state"]), (0, "complete"), err)
        self.assertEqual([c[0] for c in self.calls()], ["agy", "claude"])
        rd = self.round_json()
        for d in (rd, res):
            self.assertEqual((d["reviewer_family"], d["harness"], d["same_family_fallback"], d["cli_fallback"]),
                             ("claude", "claude", True, False))
        self.assertEqual(rd["model"], rd["calls"][-1]["model"])
        md, rep = self.public()
        row = rep["plans"][0]["units"][0]["attempts"][0]["reviews"][0]
        self.assertEqual(row["reviewer_family"], "claude")
        self.assertNotIn("reviewer_harness", row)
        self.assertNotIn("cli_fallback", row)
        self.assertNotIn(" via ", md)


def build_claude_host_fixture(case):
    """r1: a normal google review through agy; r2: a same-family fallback round (claude ran). Host is claude."""
    case.done("claude")
    case.write_models("claude")
    case.reviewer("agy", agy_out(PASS, "rev-1"))
    rc, res, err = case.review()
    case.assertEqual((rc, res["state"]), (0, "complete"), err)
    src = case.rdir(1)
    dst = case.rdir(2)
    os.makedirs(dst)
    for name in ("input.md", "review.json"):
        with open(os.path.join(src, name), "rb") as f, open(os.path.join(dst, name), "wb") as g:
            g.write(f.read())
    rd = jload(os.path.join(src, "round.json"))
    rd.update(round=2, same_family_fallback=True, fallback_reason="QUOTA from google gemini-9-hydrogen-high via agy",
              reviewer_family="claude", model="sonnet", harness="claude")
    rd["calls"] = [
        dict(rd["calls"][0], seq=1, purpose="primary", dir="c1", state="failed", classification="QUOTA"),
        dict(rd["calls"][0], seq=2, purpose="fallback", dir="c2", family="claude", model="sonnet", harness="claude")]
    store.write_json_atomic(os.path.join(dst, "round.json"), rd)


def normalize(md, root):
    md = md.replace(root, "<ROOT>")
    return re.sub(r"\b[0-9a-f]{12,64}\b", "<SHA>", md)


class FrozenClaudeHost(Case):
    def test_public_report_equals_3ef813e_bytes(self):
        build_claude_host_fixture(self)
        md, rep = self.public()
        with open(FROZEN, "rb") as f:
            frozen = f.read().decode()
        self.assertEqual(normalize(md, self.root), frozen)
        self.assertIn("(same-family fallback)", frozen)
        reviews = rep["plans"][0]["units"][0]["attempts"][0]["reviews"]
        self.assertEqual(len(reviews), 2)
        with open(FROZEN_JSON, encoding="utf-8") as f:
            self.assertEqual([dict(r, candidate="<SHA>") for r in reviews], json.load(f))
