"""Regression tests for zf1-annot profile worker lifecycle, isolation, and fail-closed evidence."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "skills" / "glab-overseer" / "scripts"
_OVERSEER_ENTRY = _SCRIPTS_DIR / "overseer.py"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from overseer import profile, profile_probes, profile_transport, profile_worker, route_preflight, routes, store


def _is_within(path, boundary):
    p = os.path.realpath(path)
    b = os.path.realpath(boundary)
    try:
        return os.path.commonpath([p, b]) == b
    except ValueError:
        return False


def _fake_model_label(route):
    tag = profile_transport._APPROVED_EFFORT_DISPLAY[route.effort]
    if route.model.startswith("gemini-"):
        base = "Gemini Test Model"
    elif route.model.startswith("claude-"):
        base = "Claude Test Model"
    else:
        base = "Test Model"
    return base, f"{base} {tag}"


def _supported_agy_version():
    if "1.5.18" in profile_transport.SUPPORTED_AGY_VERSIONS:
        return "1.5.18"
    return sorted(profile_transport.SUPPORTED_AGY_VERSIONS)[0]


def _write_fake_agy(bin_dir, log_path, route, *, mode="preflight_ok_gen_fail"):
    git_exe = shutil.which("git") or "/usr/bin/git"
    version = _supported_agy_version()
    label_base, label = _fake_model_label(route)
    script = (
        "#!/usr/bin/env python3\n"
        "import json, os, stat, subprocess, sys\n"
        f"LOG = {str(log_path)!r}\n"
        f"MODEL = {route.model!r}\n"
        f"EFFORT = {route.effort!r}\n"
        f"VERSION = {version!r}\n"
        f"LABEL_BASE = {label_base!r}\n"
        f"LABEL = {label!r}\n"
        f"MODE = {mode!r}\n"
        f"GIT = {git_exe!r}\n"
        "cwd = os.getcwd()\n"
        "st = os.lstat(cwd)\n"
        "g = subprocess.run([GIT, 'rev-parse', '--git-dir'], cwd=cwd, capture_output=True, text=True)\n"
        "rec = {\n"
        "    'argv': sys.argv[1:],\n"
        "    'cwd': cwd,\n"
        "    'mode': stat.S_IMODE(st.st_mode),\n"
        "    'uid': st.st_uid,\n"
        "    'entries': sorted(os.listdir(cwd)),\n"
        "    'git_rc': g.returncode,\n"
        "    'tmpdir': os.environ.get('TMPDIR'),\n"
        "}\n"
        "with open(LOG, 'a', encoding='utf-8') as fh:\n"
        "    fh.write(json.dumps(rec) + '\\n')\n"
        "if MODE == 'fail_fast':\n"
        "    sys.exit(1)\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print(f'agy {VERSION}')\n"
        "    sys.exit(0)\n"
        "if args == ['models']:\n"
        "    print(f'{MODEL}\\t{LABEL}')\n"
        "    sys.exit(0)\n"
        "if '--print' in args and '/model' in args:\n"
        "    print(json.dumps({\n"
        "        'status': 'SUCCESS', 'num_turns': 0,\n"
        "        'command': {'name': '/model', 'data': {\n"
        "            'id': MODEL, 'label': LABEL, 'effort': EFFORT, 'is_default': False\n"
        "        }},\n"
        "    }))\n"
        "    sys.exit(0)\n"
        "if '--print' in args and '/usage' in args:\n"
        "    print(json.dumps({\n"
        "        'status': 'SUCCESS', 'num_turns': 0,\n"
        "        'command': {'name': '/usage', 'data': {'groups': [{\n"
        "            'name': 'primary',\n"
        "            'description': f'Models within this group: {LABEL_BASE}.',\n"
        "            'buckets': [\n"
        "                {'id': 'w1', 'window': 'weekly', 'remaining_fraction': 0.9, 'reset_time': '2026-12-01T00:00:00Z'},\n"
        "                {'id': 'h1', 'window': '5h', 'remaining_fraction': 0.8, 'reset_time': '2026-11-27T12:00:00Z'},\n"
        "            ],\n"
        "        }]}},\n"
        "    }))\n"
        "    sys.exit(0)\n"
        "sys.stderr.write('simulated generation failure\\n')\n"
        "sys.exit(1)\n"
    )
    exe = bin_dir / "agy"
    exe.write_text(script, encoding="utf-8")
    exe.chmod(0o700)
    return exe


def _setup_approved_repo(parent, *, prompt="Change hello.txt from before to after.\r\nOnly edit hello.txt."):
    home = parent / "home"
    home.mkdir()
    bin_dir = parent / "bin"
    bin_dir.mkdir()
    root = parent / "project"
    root.mkdir()
    bad_tmp = root / "project_tmp"
    bad_tmp.mkdir()
    remote = parent / "origin.git"
    git_exe = shutil.which("git") or "/usr/bin/git"
    path_parts = [str(bin_dir), os.path.dirname(sys.executable), os.path.dirname(git_exe), "/usr/bin", "/bin"]
    dedup_path = os.pathsep.join(dict.fromkeys(p for p in path_parts if p and os.path.isabs(p)))
    env = {
        "HOME": str(home),
        "PATH": dedup_path,
        "LC_ALL": "C.UTF-8",
        "OVERSEER_DISABLE_SLURM": "1",
        "TMPDIR": str(bad_tmp),
    }
    subprocess.run([git_exe, "init", "-q", "--bare", str(remote)], env=env, check=True)
    subprocess.run([git_exe, "init", "-q", "-b", "main"], cwd=root, env=env, check=True)
    (root / "hello.txt").write_text("before\n", encoding="utf-8")
    subprocess.run([git_exe, "add", "hello.txt"], cwd=root, env=env, check=True)
    subprocess.run(
        [git_exe, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "init"],
        cwd=root, env=env, check=True,
    )
    subprocess.run([git_exe, "remote", "add", "origin", str(remote)], cwd=root, env=env, check=True)
    subprocess.run([git_exe, "push", "-q", "origin", "main"], cwd=root, env=env, check=True)
    unit = {
        "id": "feature",
        "kind": "code",
        "title": "Synthetic edit",
        "prompt": prompt,
        "claims": ["Synthetic edit passes"],
        "test_command": "test \"$(cat hello.txt)\" = after",
        "outputs": ["hello.txt"],
        "scope": ["hello.txt"],
        "needs": [],
        "author_role": "feature",
        "review_role": "review",
    }
    plan = {
        "repo": "fixture/test",
        "routing_profile": "zf1-annot",
        "plan_id": "test-plan",
        "target_branch": "main",
        "scope": ["hello.txt"],
        "slurm": {"partition": "cpu", "time": "00:01:00", "mem": "1G"},
        "units": [unit],
    }
    plan_path = parent / "plan.json"
    plan_path.write_text(json.dumps(plan), encoding="utf-8")
    p = subprocess.run(
        [sys.executable, "-B", str(_OVERSEER_ENTRY), "--root", str(root), "--routing-profile", "zf1-annot",
         "plan", "approve", str(plan_path), "--approver", "unit-tester"],
        cwd=root, env=env, capture_output=True, text=True, timeout=60,
    )
    assert p.returncode == 0, (p.returncode, p.stdout, p.stderr)
    return root, bin_dir, bad_tmp, env, unit


def _wait_for_exit(inv_dir, timeout=30.0):
    deadline = time.monotonic() + timeout
    exit_file = inv_dir / "exit.json"
    while time.monotonic() < deadline:
        if exit_file.exists():
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting for worker exit.json")


def _good_transport_result(route, text):
    _label_base, label = _fake_model_label(route)
    return {
        "ok": True,
        "outcome": "success",
        "timed_out": False,
        "role": "feature",
        "harness": route.harness,
        "model": route.model,
        "effort": route.effort,
        "used_tools": False,
        "used_subagents": False,
        "used_alternate": False,
        "session_id": "sess-lifecycle-1",
        "observed_init_model": route.model,
        "observed_planner_model": route.model,
        "observed_response_model": route.model,
        "observed_display_name": label,
        "agent": "default",
        "permission_mode": "default",
        "num_turns": 1,
        "tool_steps": 0,
        "elapsed_seconds": 0.1,
        "effective_timeout_seconds": 600.0,
        "text": text,
    }


class ProfileWorkerLifecycleTests(unittest.TestCase):
    def setUp(self):
        with profile.use_profile("zf1-annot"):
            self.route = routes.resolve("feature")

    def test_isolated_subprocess_activates_profile_and_isolates_all_agy_cwds(self):
        with tempfile.TemporaryDirectory(prefix="ovr-life-sub-") as td:
            parent = Path(td)
            root, bin_dir, bad_tmp, env, unit = _setup_approved_repo(parent)
            log_path = parent / "agy_calls.jsonl"
            _write_fake_agy(bin_dir, log_path, self.route, mode="preflight_ok_gen_fail")
            with mock.patch.dict(os.environ, env, clear=False):
                with profile.use_profile("zf1-annot"):
                    launched = profile_worker.dispatch_code(str(root), "test-plan", unit)
            inv_dir = Path(launched["dir"])
            wt_dir = Path(launched["cwd"])
            _wait_for_exit(inv_dir)

            state = json.loads((inv_dir / "profile_state.json").read_text(encoding="utf-8"))
            chk = json.loads((inv_dir / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertNotEqual(state["category"], "containment_error")
            self.assertNotEqual(state["category"], "task_mismatch")
            self.assertEqual(chk["profile"], "zf1-annot")

            calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 5, calls)
            uid = os.getuid()
            real_root = os.path.realpath(str(root))
            real_wt = os.path.realpath(str(wt_dir))
            for rec in calls:
                self.assertEqual(rec["mode"], 0o700)
                self.assertEqual(rec["uid"], uid)
                self.assertNotEqual(rec["git_rc"], 0)
                self.assertFalse(_is_within(rec["cwd"], real_root))
                self.assertFalse(_is_within(rec["cwd"], real_wt))
                self.assertFalse(_is_within(rec["cwd"], str(bad_tmp)))
                if rec["tmpdir"] is not None:
                    self.assertFalse(_is_within(rec["tmpdir"], real_root))
                for arg in rec["argv"]:
                    self.assertNotIn(real_root, arg)
                    self.assertNotIn(real_wt, arg)
            preflight_cwds = {rec["cwd"] for rec in calls[:4]}
            self.assertEqual(len(preflight_cwds), 1)
            preflight_cwd = next(iter(preflight_cwds))
            model_cwd = calls[4]["cwd"]
            self.assertNotEqual(preflight_cwd, model_cwd)
            self.assertEqual(os.path.dirname(preflight_cwd), os.path.dirname(model_cwd))
            self.assertEqual(calls[4]["entries"], [".agents"])
            scratch_parent = os.path.dirname(preflight_cwd)
            self.assertFalse(os.path.exists(scratch_parent))

    def test_inprocess_success_crlf_and_scratch_cleanup(self):
        with tempfile.TemporaryDirectory(prefix="ovr-life-ok-") as td:
            parent = Path(td)
            root, bin_dir, bad_tmp, env, unit = _setup_approved_repo(parent)
            log_path = parent / "agy_calls.jsonl"
            _write_fake_agy(bin_dir, log_path, self.route, mode="fail_fast")
            with mock.patch.dict(os.environ, env, clear=False):
                with profile.use_profile("zf1-annot"):
                    launched = profile_worker.dispatch_code(str(root), "test-plan", unit)
            inv_dir = Path(launched["dir"])
            wt_dir = Path(launched["cwd"])
            _wait_for_exit(inv_dir)
            for fn in ("profile_state.json", "checkpoint.json"):
                p = inv_dir / fn
                if p.exists():
                    p.unlink()
            log_path.unlink(missing_ok=True)
            _write_fake_agy(bin_dir, log_path, self.route, mode="preflight_ok_gen_fail")
            seen = {}

            def fake_invoke(info, prompt_text, *, cwd, env, timeout):
                st = os.lstat(cwd)
                seen["cwd"] = cwd
                seen["mode"] = stat.S_IMODE(st.st_mode)
                seen["uid"] = st.st_uid
                seen["entries"] = os.listdir(cwd)
                seen["tmpdir"] = env.get("TMPDIR")
                seen["has_crlf"] = "\r\n" in prompt_text
                return _good_transport_result(
                    self.route,
                    "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-before\n+after\n",
                )

            out, err = io.StringIO(), io.StringIO()
            self.assertIsNone(profile.active_profile())
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(os, "getcwd", return_value=str(wt_dir)), \
                 mock.patch.object(profile_transport, "invoke_text", side_effect=fake_invoke), \
                 contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = profile_worker.main(["--request", str(inv_dir / "worker_request.json")])
            self.assertEqual(rc, 0, err.getvalue())
            term = json.loads(out.getvalue().strip())
            self.assertEqual(term["subtype"], "success")
            self.assertFalse(term["is_error"])
            self.assertEqual(term["files_applied"], ["hello.txt"])
            self.assertEqual((wt_dir / "hello.txt").read_text(encoding="utf-8"), "after\n")
            self.assertTrue(seen["has_crlf"])
            self.assertEqual(seen["mode"], 0o700)
            self.assertEqual(seen["uid"], os.getuid())
            self.assertEqual(seen["entries"], [])
            self.assertFalse(_is_within(seen["cwd"], str(root)))
            self.assertFalse(_is_within(seen["cwd"], str(wt_dir)))
            self.assertFalse(_is_within(seen["cwd"], str(bad_tmp)))
            if seen["tmpdir"] is not None:
                self.assertFalse(_is_within(seen["tmpdir"], str(root)))
            self.assertFalse(os.path.exists(os.path.dirname(seen["cwd"])))
            self.assertIsNone(profile.active_profile())

    def test_conflicting_profile_and_unvalidated_parent_fail_closed_without_writes(self):
        with tempfile.TemporaryDirectory(prefix="ovr-life-unval-") as td:
            arb = Path(td) / "arbitrary"
            arb.mkdir()
            req_file = arb / "worker_request.json"
            req_file.write_text(json.dumps({"version": 1, "profile": "zf1-annot"}), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = profile_worker.main(["--request", str(req_file)])
            self.assertNotEqual(rc, 0)
            self.assertIn("invalid_request", err.getvalue())
            self.assertFalse((arb / "checkpoint.json").exists())
            self.assertFalse((arb / "profile_state.json").exists())

            full_req = {
                "version": 1, "root": str(arb), "plan_id": "p1", "unit_id": "u1", "attempt": 1,
                "kind": "author", "profile": "zf1-annot", "supervisor_commit": "deadbeef",
                "profile_digest": "0" * 64, "role": "feature", "harness": "agy",
                "model": self.route.model, "effort": self.route.effort,
                "branch": "overseer/p1/u1/a1", "base": "0" * 40, "worktree": str(arb),
                "inv_dir": str(arb), "task_file": str(arb / "task.md"), "task_sha256": "0" * 64,
            }
            req_file.write_text(json.dumps(full_req), encoding="utf-8")
            out2, err2 = io.StringIO(), io.StringIO()
            with mock.patch.object(profile, "active_profile", return_value="conflicting"), \
                 contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc2 = profile_worker.main(["--request", str(req_file)])
            self.assertNotEqual(rc2, 0)
            self.assertIn("profile_mismatch", err2.getvalue())
            self.assertFalse((arb / "checkpoint.json").exists())
            self.assertFalse((arb / "profile_state.json").exists())

    def test_nested_target_collision_rejected(self):
        diff_lines = [
            "--- /dev/null", "+++ b/a", "@@ -0,0 +1 @@", "+x",
            "--- /dev/null", "+++ b/a-b", "@@ -0,0 +1 @@", "+y",
            "--- /dev/null", "+++ b/a/c", "@@ -0,0 +1 @@", "+z",
        ]
        with self.assertRaises(profile_worker.WorkerError) as ctx:
            profile_worker._parse_strict_diff(diff_lines, ["**"])
        self.assertEqual(ctx.exception.category, "unsafe_path")

    def test_provider_failure_sanitized_and_evidence_failure_reports_uncertainty(self):
        with tempfile.TemporaryDirectory(prefix="ovr-life-err-") as td:
            parent = Path(td)
            root, bin_dir, _bad_tmp, env, unit = _setup_approved_repo(parent)
            log_path = parent / "agy_calls.jsonl"
            _write_fake_agy(bin_dir, log_path, self.route, mode="fail_fast")
            with mock.patch.dict(os.environ, env, clear=False):
                with profile.use_profile("zf1-annot"):
                    launched = profile_worker.dispatch_code(str(root), "test-plan", unit)
            inv_dir = Path(launched["dir"])
            wt_dir = Path(launched["cwd"])
            _wait_for_exit(inv_dir)
            _write_fake_agy(bin_dir, log_path, self.route, mode="preflight_ok_gen_fail")

            def bad_invoke(*_args, **_kwargs):
                return {
                    "ok": False,
                    "category": "BAD\nCAT",
                    "outcome": "BAD\x1b[31mOUT",
                    "finished_reason": "boom\x1b[31m\nsecret\tline",
                }

            out1, err1 = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(os, "getcwd", return_value=str(wt_dir)), \
                 mock.patch.object(profile_transport, "invoke_text", side_effect=bad_invoke), \
                 contextlib.redirect_stdout(out1), contextlib.redirect_stderr(err1):
                rc1 = profile_worker.main(["--request", str(inv_dir / "worker_request.json")])
            self.assertEqual(rc1, 1)
            term1 = json.loads(out1.getvalue().strip())
            self.assertEqual(term1["category"], "transport_error")
            self.assertEqual(term1["outcome"], "transport_error")
            st1 = json.loads((inv_dir / "profile_state.json").read_text(encoding="utf-8"))
            self.assertNotIn("\x1b", st1["error"])
            self.assertNotIn("\n", st1["error"])

            for fn in ("profile_state.json", "checkpoint.json"):
                (inv_dir / fn).unlink(missing_ok=True)
            orig_write = store.write_json_atomic

            def fail_checkpoint(path, obj):
                if os.path.basename(path) == "checkpoint.json":
                    raise OSError("simulated disk full")
                return orig_write(path, obj)

            out2, err2 = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch.object(os, "getcwd", return_value=str(wt_dir)), \
                 mock.patch.object(
                     profile_transport, "invoke_text",
                     return_value=_good_transport_result(
                         self.route,
                         "--- a/hello.txt\n+++ b/hello.txt\n@@ -1 +1 @@\n-before\n+after\n",
                     ),
                 ), \
                 mock.patch.object(store, "write_json_atomic", side_effect=fail_checkpoint), \
                 contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err2):
                rc2 = profile_worker.main(["--request", str(inv_dir / "worker_request.json")])
            self.assertEqual(rc2, 1)
            term2 = json.loads(out2.getvalue().strip())
            self.assertTrue(term2["is_error"])
            self.assertEqual(term2["subtype"], "error")
            self.assertEqual(term2["category"], "evidence_error")
            self.assertEqual(term2["outcome"], "uncertain")
            st2 = json.loads((inv_dir / "profile_state.json").read_text(encoding="utf-8"))
            self.assertFalse(st2["ok"])
            self.assertEqual(st2["outcome"], "uncertain")

    def test_preflight_compat_and_probe_transport_use_neutral_scratch(self):
        with tempfile.TemporaryDirectory(prefix="ovr-life-probe-") as td:
            parent = Path(td)
            root, bin_dir, bad_tmp, env, _unit = _setup_approved_repo(parent)
            log_path = parent / "agy_calls.jsonl"
            _write_fake_agy(bin_dir, log_path, self.route, mode="preflight_ok_gen_fail")

            with profile.use_profile("zf1-annot"):
                info = route_preflight.inspect_agy("feature", base=env, timeout=30)
            self.assertEqual(info["model"], self.route.model)
            calls = [json.loads(ln) for ln in log_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(calls), 4)
            for rec in calls:
                self.assertEqual(rec["mode"], 0o700)
                self.assertEqual(rec["uid"], os.getuid())
                self.assertNotEqual(rec["git_rc"], 0)
                self.assertFalse(_is_within(rec["cwd"], str(root)))
                self.assertFalse(_is_within(rec["cwd"], str(bad_tmp)))
                self.assertFalse(os.path.exists(rec["cwd"]))

            captured = {}

            def fake_invoker(_info, _prompt, **kwargs):
                cwd = kwargs["cwd"]
                st = os.lstat(cwd)
                captured["cwd"] = cwd
                captured["mode"] = stat.S_IMODE(st.st_mode)
                captured["uid"] = st.st_uid
                captured["entries"] = os.listdir(cwd)
                captured["tmpdir"] = kwargs["env"].get("TMPDIR")
                git_exe = shutil.which("git") or "/usr/bin/git"
                captured["git_rc"] = subprocess.run(
                    [git_exe, "rev-parse", "--git-dir"], cwd=cwd, capture_output=True, text=True
                ).returncode
                raise RuntimeError("stop after capture")

            with profile.use_profile("zf1-annot"):
                rc = profile_probes.run_probe_transport(
                    str(root), "feature", base=env, invoker=fake_invoker
                )
            self.assertNotEqual(rc, 0)
            self.assertEqual(captured["mode"], 0o700)
            self.assertEqual(captured["uid"], os.getuid())
            self.assertEqual(captured["entries"], [])
            self.assertNotEqual(captured["git_rc"], 0)
            self.assertFalse(_is_within(captured["cwd"], str(root)))
            self.assertFalse(_is_within(captured["cwd"], str(bad_tmp)))
            if captured["tmpdir"] is not None:
                self.assertFalse(_is_within(captured["tmpdir"], str(root)))
            self.assertFalse(os.path.exists(captured["cwd"]))


if __name__ == "__main__":
    unittest.main()
