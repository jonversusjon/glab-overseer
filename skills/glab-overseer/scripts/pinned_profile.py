#!/usr/bin/python3 -ISB
"""Generate a private self-verifying launcher from a reviewed detached checkout."""
import argparse
import hashlib
import os
import shutil
from pathlib import Path
import stat
import subprocess
import sys
import tempfile


PIN = None
SCRIPTS = Path("skills/glab-overseer/scripts")


def git(root, *args, check=True):
    return subprocess.run(
        ["/usr/bin/git", "--no-replace-objects", "-c", "core.fsmonitor=false",
         "-C", root, *args], check=check, capture_output=True,
        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
             "GIT_CONFIG_GLOBAL": "/dev/null"},
    )


def verified(root, sha, digest):
    if root != root.resolve() or git(root, "rev-parse", "HEAD").stdout.decode().strip() != sha:
        raise ValueError("pinned checkout or commit changed")
    if git(root, "symbolic-ref", "-q", "HEAD", check=False).returncode != 1:
        raise ValueError("pinned checkout must be detached")
    if git(root, "status", "--porcelain", "--untracked-files=all").stdout:
        raise ValueError("pinned checkout is dirty")
    tracked = set()
    for row in git(root, "ls-tree", "-rz", sha, "--", str(SCRIPTS)).stdout.split(b"\0"):
        if not row:
            continue
        header, name = row.split(b"\t", 1)
        mode, kind, blob = header.split()
        path = root / os.fsdecode(name)
        if (kind != b"blob" or mode not in (b"100644", b"100755") or path != path.resolve()
                or not stat.S_ISREG(path.lstat().st_mode)):
            raise ValueError("unexpected object in pinned executable tree")
        data = path.read_bytes()
        actual = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()
        if actual.encode() != blob:
            raise ValueError("pinned executable contents changed")
        tracked.add(path)
    for path in (root / SCRIPTS).rglob("*"):
        if path.is_symlink() or (not path.is_dir() and path not in tracked):
            raise ValueError("unexpected file in pinned executable tree")
    entry = root / SCRIPTS / "overseer.py"
    if entry not in tracked:
        raise ValueError("missing pinned entry point")
    sys.path.insert(0, str(entry.parent))
    from overseer import profile
    if profile.profile_digest("zf1-annot") != digest:
        raise ValueError("routing profile digest changed")
    return entry


def binary_digest(file):
    h = hashlib.sha256()
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def pin_executables(executables):
    pins = {}
    for role, name in executables.items():
        path = Path(name)
        if not path.is_absolute() or path.name != role or not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError("invalid executable for " + role)
        pins[role] = (str(path), str(path.resolve()), binary_digest(path))
    return pins


def select_executables(pins):
    directories = list(dict.fromkeys(str(Path(row[0]).parent) for row in pins.values()))
    search = os.pathsep.join(directories + ["/usr/bin", "/bin", os.environ.get("PATH", "")])
    for role, (path, target, digest) in pins.items():
        if (shutil.which(role, path=search) != path or str(Path(path).resolve()) != target
                or binary_digest(Path(path)) != digest):
            raise ValueError("pinned harness executable changed: " + role)
    os.environ["PATH"] = search


def install():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--checkout", type=Path, required=True)
    p.add_argument("--commit", required=True)
    p.add_argument("--profile-digest", required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--agy-executable", required=True)
    p.add_argument("--codex-executable", required=True)
    args = p.parse_args()
    pins = pin_executables({"agy": args.agy_executable, "codex": args.codex_executable})
    select_executables(pins)
    root = args.checkout.resolve()
    verified(root, args.commit, args.profile_digest)
    source = (root / SCRIPTS / "pinned_profile.py").read_text()
    marker = "\nPIN = None\n"
    if source.count(marker) != 1:
        raise ValueError("invalid launcher template")
    source = source.replace(marker, "\nPIN = " + repr((str(root), args.commit, args.profile_digest, pins)) + "\n")
    output = args.output.absolute()
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=output.parent, delete=False) as f:
        f.write(source)
        os.chmod(f.name, 0o700)
    os.replace(f.name, output)


def main():
    if PIN is None:
        install()
        return
    root, sha, digest, pins = PIN
    select_executables(pins)
    entry = verified(Path(root), sha, digest)
    args = sys.argv[1:]
    if any(arg != "--" and arg.startswith("--") and "--routing-profile".startswith(arg.split("=")[0]) for arg in args):
        raise ValueError("this launcher fixes the routing profile")
    for name in list(os.environ):
        if name.startswith("GIT_"):
            del os.environ[name]
    os.environ["GIT_NO_REPLACE_OBJECTS"] = "1"
    os.execv(sys.executable, [sys.executable, "-ISB", str(entry), "--routing-profile", "zf1-annot", *args])


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
