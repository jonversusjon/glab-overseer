"""End-to-end CLI evidence validation tests for profiled model probes."""
import contextlib
import copy
import importlib
import io
import os
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO, "skills", "glab-overseer", "scripts")

PROFILE_NAME = "zf1-annot"
ROLE_NAME = "feature"


def _load_overseer_modules():
    if SCRIPTS not in sys.path:
        sys.path.insert(0, SCRIPTS)
    for name in sorted(os.listdir(SCRIPTS)):
        if not name.isidentifier():
            continue
        pkg_dir = os.path.join(SCRIPTS, name)
        if (os.path.isdir(pkg_dir)
                and os.path.isfile(os.path.join(pkg_dir, "profile_probes.py"))
                and os.path.isfile(os.path.join(pkg_dir, "cli.py"))):
            return (
                importlib.import_module("%s.cli" % name),
                importlib.import_module("%s.profile" % name),
                importlib.import_module("%s.profile_probes" % name),
                importlib.import_module("%s.route_preflight" % name),
            )
    if (os.path.isfile(os.path.join(SCRIPTS, "profile_probes.py"))
            and os.path.isfile(os.path.join(SCRIPTS, "cli.py"))):
        parent = os.path.dirname(SCRIPTS)
        pkg_name = os.path.basename(SCRIPTS)
        if parent not in sys.path:
            sys.path.insert(0, parent)
        return (
            importlib.import_module("%s.cli" % pkg_name),
            importlib.import_module("%s.profile" % pkg_name),
            importlib.import_module("%s.profile_probes" % pkg_name),
            importlib.import_module("%s.route_preflight" % pkg_name),
        )
    raise ImportError("could not locate overseer package under %s" % SCRIPTS)


cli, profile, profile_probes, route_preflight = _load_overseer_modules()


def _complete_info():
    return {
        "role": ROLE_NAME,
        "harness": "agy",
        "model": "synthetic-model-v1",
        "model_label": "Synthetic Model V1",
        "effort": "high",
        "executable": "agy",
        "version": "0.1.0-synthetic",
        "selected_quota_group": "primary-group",
        "quota_groups": [
            {
                "name": "primary-group",
                "buckets": {
                    "weekly": {
                        "remaining_fraction": 0.75,
                        "reset_time": "2026-12-01T00:00:00Z",
                    },
                    "5h": {
                        "remaining_fraction": 0.5,
                        "reset_time": "2026-11-27T05:00:00Z",
                    },
                },
            }
        ],
    }


def _mutated(mutator):
    info = copy.deepcopy(_complete_info())
    mutator(info)
    return info


def _buckets(info):
    return info["quota_groups"][0]["buckets"]


class ProfileProbeEvidenceTests(unittest.TestCase):
    def _run_models(self, root, info):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(route_preflight, "inspect_agy", return_value=info) as mocked:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                rc = cli.main([
                    "--root",
                    root,
                    "--routing-profile",
                    PROFILE_NAME,
                    "models",
                    "--role",
                    ROLE_NAME,
                ])
        mocked.assert_called_once()
        return rc, stdout.getvalue(), stderr.getvalue()

    def _read_models_state(self, root):
        with profile.use_profile(PROFILE_NAME):
            return profile_probes.read_state(root, PROFILE_NAME, ROLE_NAME, "models")

    def _assert_overwrites_verified_with_failure(self, invalid_info, expected_category):
        with tempfile.TemporaryDirectory(prefix="ovr-evidence-") as raw_tmp:
            tmp = os.path.realpath(raw_tmp)
            ok_rc, _, _ = self._run_models(tmp, _complete_info())
            self.assertEqual(ok_rc, 0)
            ok_rec = self._read_models_state(tmp)
            self.assertIsNotNone(ok_rec)
            self.assertEqual(ok_rec["status"], "ok")
            self.assertIs(ok_rec["verified"], True)
            self.assertIsNone(ok_rec["category"])

            fail_rc, _, stderr = self._run_models(tmp, invalid_info)
            self.assertEqual(fail_rc, 1)
            self.assertIn(expected_category, stderr)
            fail_rec = self._read_models_state(tmp)
            self.assertIsNotNone(fail_rec)
            self.assertEqual(fail_rec["profile"], PROFILE_NAME)
            self.assertEqual(fail_rec["command"], "models")
            self.assertEqual(fail_rec["role"], ROLE_NAME)
            self.assertEqual(fail_rec["status"], "failed")
            self.assertIs(fail_rec["verified"], False)
            self.assertEqual(fail_rec["category"], expected_category)
            self.assertEqual(
                fail_rec["message"],
                profile_probes.FAILURE_MESSAGES[expected_category],
            )
            self.assertNotIn("allowance", fail_rec)

    def test_complete_evidence_succeeds_and_persists_verified_record(self):
        with tempfile.TemporaryDirectory(prefix="ovr-evidence-") as raw_tmp:
            tmp = os.path.realpath(raw_tmp)
            rc, stdout, stderr = self._run_models(tmp, _complete_info())
            self.assertEqual(rc, 0)
            self.assertEqual(stderr, "")
            self.assertIn("weekly=75.0%", stdout)
            self.assertIn("5h=50.0%", stdout)
            rec = self._read_models_state(tmp)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["profile"], PROFILE_NAME)
            self.assertEqual(rec["command"], "models")
            self.assertEqual(rec["role"], ROLE_NAME)
            self.assertEqual(rec["status"], "ok")
            self.assertIs(rec["verified"], True)
            self.assertIsNone(rec["category"])
            self.assertEqual(rec["harness"], "agy")
            self.assertEqual(rec["model"], "synthetic-model-v1")
            self.assertEqual(rec["model_label"], "Synthetic Model V1")
            self.assertEqual(rec["effort"], "high")
            self.assertEqual(rec["executable"], "agy")
            self.assertEqual(rec["version"], "0.1.0-synthetic")
            self.assertEqual(rec["selected_quota_group"], "primary-group")
            self.assertEqual(
                rec["allowance"],
                {
                    "weekly": {
                        "remaining_fraction": 0.75,
                        "remaining_percent": 75.0,
                        "reset_time": "2026-12-01T00:00:00Z",
                    },
                    "5h": {
                        "remaining_fraction": 0.5,
                        "remaining_percent": 50.0,
                        "reset_time": "2026-11-27T05:00:00Z",
                    },
                },
            )

    def test_integer_one_fraction_succeeds_as_full_allowance(self):
        info = _mutated(
            lambda d: (
                _buckets(d)["weekly"].__setitem__("remaining_fraction", 1),
                _buckets(d)["5h"].__setitem__("remaining_fraction", 1),
            )
        )
        with tempfile.TemporaryDirectory(prefix="ovr-evidence-") as raw_tmp:
            tmp = os.path.realpath(raw_tmp)
            rc, _, _ = self._run_models(tmp, info)
            self.assertEqual(rc, 0)
            rec = self._read_models_state(tmp)
            self.assertIsNotNone(rec)
            self.assertEqual(rec["status"], "ok")
            self.assertIs(rec["verified"], True)
            self.assertEqual(rec["allowance"]["weekly"]["remaining_fraction"], 1.0)
            self.assertEqual(rec["allowance"]["weekly"]["remaining_percent"], 100.0)
            self.assertEqual(rec["allowance"]["5h"]["remaining_fraction"], 1.0)
            self.assertEqual(rec["allowance"]["5h"]["remaining_percent"], 100.0)

    def test_missing_null_or_invalid_version_overwrites_verified_state(self):
        cases = [
            ("version_missing", _mutated(lambda d: d.pop("version"))),
            ("version_none", _mutated(lambda d: d.__setitem__("version", None))),
            ("version_empty", _mutated(lambda d: d.__setitem__("version", ""))),
            ("version_blank", _mutated(lambda d: d.__setitem__("version", "   "))),
            ("version_int", _mutated(lambda d: d.__setitem__("version", 123))),
        ]
        for label, fixture in cases:
            with self.subTest(case=label):
                self._assert_overwrites_verified_with_failure(fixture, "malformed_output")

    def test_missing_or_invalid_each_window_overwrites_verified_state(self):
        cases = [
            ("missing_weekly", _mutated(lambda d: _buckets(d).pop("weekly")), "quota_missing"),
            ("null_weekly", _mutated(lambda d: _buckets(d).__setitem__("weekly", None)), "quota_missing"),
            ("missing_5h", _mutated(lambda d: _buckets(d).pop("5h")), "quota_missing"),
            ("null_5h", _mutated(lambda d: _buckets(d).__setitem__("5h", None)), "quota_missing"),
            ("non_dict_weekly", _mutated(lambda d: _buckets(d).__setitem__("weekly", [])), "malformed_output"),
            ("non_dict_5h", _mutated(lambda d: _buckets(d).__setitem__("5h", "bad")), "malformed_output"),
        ]
        for label, fixture, expected_cat in cases:
            with self.subTest(case=label):
                self._assert_overwrites_verified_with_failure(fixture, expected_cat)

    def test_missing_or_null_remaining_fraction_overwrites_verified_state(self):
        cases = [
            ("weekly_missing_frac", _mutated(lambda d: _buckets(d)["weekly"].pop("remaining_fraction"))),
            ("weekly_null_frac", _mutated(lambda d: _buckets(d)["weekly"].__setitem__("remaining_fraction", None))),
            ("5h_missing_frac", _mutated(lambda d: _buckets(d)["5h"].pop("remaining_fraction"))),
            ("5h_null_frac", _mutated(lambda d: _buckets(d)["5h"].__setitem__("remaining_fraction", None))),
        ]
        for label, fixture in cases:
            with self.subTest(case=label):
                self._assert_overwrites_verified_with_failure(fixture, "quota_missing")

    def test_invalid_remaining_fraction_values_fail_without_traceback(self):
        cases = [
            ("bool_true_weekly", "weekly", True),
            ("bool_false_5h", "5h", False),
            ("string_fraction", "weekly", "0.5"),
            ("nan_weekly", "weekly", float("nan")),
            ("pos_inf_5h", "5h", float("inf")),
            ("neg_inf_weekly", "weekly", float("-inf")),
            ("neg_float_weekly", "weekly", -0.01),
            ("neg_int_5h", "5h", -1),
            ("above_one_float", "weekly", 1.01),
            ("above_one_int", "5h", 2),
            ("huge_int_weekly", "weekly", 10 ** 450),
            ("huge_int_5h", "5h", 10 ** 450),
            ("huge_neg_int_weekly", "weekly", -(10 ** 450)),
        ]
        for label, win, bad_value in cases:
            with self.subTest(case=label):
                fixture = _mutated(
                    lambda d, w=win, v=bad_value: _buckets(d)[w].__setitem__("remaining_fraction", v)
                )
                self._assert_overwrites_verified_with_failure(fixture, "malformed_output")

        with self.subTest(case="exhausted_weekly_with_huge_int_5h"):
            fixture = _mutated(
                lambda d: (
                    _buckets(d)["weekly"].__setitem__("remaining_fraction", 0.0),
                    _buckets(d)["5h"].__setitem__("remaining_fraction", 10 ** 450),
                )
            )
            self._assert_overwrites_verified_with_failure(fixture, "malformed_output")

    def test_zero_remaining_fraction_yields_quota_exhausted(self):
        cases = [
            ("zero_int_weekly", "weekly", 0),
            ("zero_float_5h", "5h", 0.0),
            ("neg_zero_weekly", "weekly", -0.0),
        ]
        for label, win, zero_val in cases:
            with self.subTest(case=label):
                fixture = _mutated(
                    lambda d, w=win, v=zero_val: _buckets(d)[w].__setitem__("remaining_fraction", v)
                )
                self._assert_overwrites_verified_with_failure(fixture, "quota_exhausted")

    def test_missing_or_invalid_reset_time_overwrites_verified_state(self):
        cases = [
            ("weekly_missing_reset", _mutated(lambda d: _buckets(d)["weekly"].pop("reset_time"))),
            ("5h_missing_reset", _mutated(lambda d: _buckets(d)["5h"].pop("reset_time"))),
            ("weekly_null_reset", _mutated(lambda d: _buckets(d)["weekly"].__setitem__("reset_time", None))),
            ("5h_null_reset", _mutated(lambda d: _buckets(d)["5h"].__setitem__("reset_time", None))),
            ("weekly_int_reset", _mutated(lambda d: _buckets(d)["weekly"].__setitem__("reset_time", 12345))),
            ("5h_bool_reset", _mutated(lambda d: _buckets(d)["5h"].__setitem__("reset_time", True))),
            ("weekly_empty_reset", _mutated(lambda d: _buckets(d)["weekly"].__setitem__("reset_time", ""))),
            ("5h_blank_reset", _mutated(lambda d: _buckets(d)["5h"].__setitem__("reset_time", "   "))),
        ]
        for label, fixture in cases:
            with self.subTest(case=label):
                self._assert_overwrites_verified_with_failure(fixture, "malformed_output")

    def test_role_harness_and_group_validation_preserved(self):
        cases = [
            ("role_mismatch", _mutated(lambda d: d.__setitem__("role", "other-role")), "malformed_output"),
            ("unsupported_harness", _mutated(lambda d: d.__setitem__("harness", "other-harness")), "unsupported_harness"),
            ("missing_selected_group", _mutated(lambda d: d.__setitem__("selected_quota_group", "missing-group")), "quota_missing"),
            (
                "duplicate_group_name",
                _mutated(lambda d: d["quota_groups"].append(copy.deepcopy(d["quota_groups"][0]))),
                "malformed_output",
            ),
        ]
        for label, fixture, expected_cat in cases:
            with self.subTest(case=label):
                self._assert_overwrites_verified_with_failure(fixture, expected_cat)


if __name__ == "__main__":
    unittest.main()
