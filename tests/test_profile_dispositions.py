"""Verify disposition replay via the normal synthetic supervisor CLI."""

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from profile_cli_fixture import Fixture, patch


class ProfileDispositionTests(unittest.TestCase):
    def test_persisted_dispositions(self):
        with TemporaryDirectory(prefix="disposition-record-") as td:
            d = Path(td)
            f = Fixture(d)
            answer = f.bin / "answer"
            answer.write_text(patch("hello.txt", "before", "after"))
            f.cli("dispatch", "--unit", "feature")
            f.wait_exit()
            f.cli("judge", "feature")

            def finding(fid, severity):
                return dict(
                    id=fid,
                    severity=severity,
                    claim="Synthetic check",
                    file="hello.txt",
                    line=1,
                    description="Synthetic finding",
                    reproduction="Run the check",
                )

            answer.write_text(
                json.dumps(
                    dict(
                        verdict="FAIL",
                        findings=[
                            finding("F1", "blocking"),
                            finding("F2", "nonblocking"),
                        ],
                    )
                )
            )
            f.cli("review", "feature", ok=None)
            local = d / "rulings.json"
            local.write_text(
                json.dumps(
                    {
                        "F1": {"ruling": "dismissed", "evidence": ["judgment.json"]},
                        "F2": {"ruling": "nonblocking", "note": "synthetic"},
                    }
                )
            )
            f.cli("dispositions", "feature", str(local))
            path = f.state / "attempts/a1/reviews/r1/dispositions.json"
            orig = json.loads(path.read_text())
            before = len(f.events())

            def probe(name, expected, change=None):
                obj = copy.deepcopy(orig)
                if change:
                    change(obj)
                path.write_text(json.dumps(obj))
                p = f.cli("dispositions", "feature", "--state", ok=None)
                try:
                    state = json.loads(p.stdout)["state"]
                except (ValueError, KeyError, TypeError):
                    state = "invalid response"
                ok = (
                    state == expected
                    and p.returncode == int(expected != "ELIGIBLE")
                    and "Traceback" not in p.stderr
                    and len(f.events()) == before
                    and not (f.bin / "traps").exists()
                )
                with self.subTest(case=name):
                    self.assertTrue(
                        ok, (p.returncode, p.stdout, p.stderr, len(f.events()) - before)
                    )

            cases = {
                "missing map": lambda x: x.pop("dispositions"),
                "wrong map type": lambda x: x.update(dispositions=[]),
                "missing ruling": lambda x: x["dispositions"]["F1"].pop("ruling"),
                "unknown ruling": lambda x: x["dispositions"]["F1"].update(
                    ruling="unrecognized"
                ),
                "malformed nonblocking row": lambda x: x["dispositions"].update(F2=42),
                "malformed note": lambda x: x["dispositions"]["F2"].update(note=0),
                "malformed evidence": lambda x: x["dispositions"]["F1"].update(
                    evidence=[42]
                ),
                "unhashable candidate": lambda x: x.update(candidate=[]),
                "wrong round": lambda x: x.update(round=77),
                "boolean round": lambda x: x.update(round=True),
                "missing evidence path": lambda x: x["dispositions"]["F1"].update(
                    evidence=["absent.txt"]
                ),
                "absolute evidence path": lambda x: x["dispositions"]["F1"].update(
                    evidence=[str(path)]
                ),
                "parent traversal evidence": lambda x: x["dispositions"]["F1"].update(
                    evidence=["../other/evidence"]
                ),
                "unexpected finding": lambda x: x["dispositions"].update(
                    F3={"ruling": "dismissed", "evidence": [], "note": ""}
                ),
                "missing finding": lambda x: x["dispositions"].pop("F2"),
                "no evidence for dismissal": lambda x: x["dispositions"]["F1"].update(
                    evidence=[]
                ),
                "blocking ruling": lambda x: x["dispositions"]["F1"].update(
                    ruling="blocked"
                ),
            }
            for name, change in cases.items():
                probe(name, "NOT_ELIGIBLE", change)
            probe("valid restored", "ELIGIBLE")
