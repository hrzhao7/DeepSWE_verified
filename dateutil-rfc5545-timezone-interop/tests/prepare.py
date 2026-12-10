"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


def apply_candidate(git, app, base, patch):
    with TemporaryDirectory(prefix="dateutil-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "-", input=patch,
                     capture_output=True, check=False, env=env)
        if result.returncode:
            sys.stderr.buffer.write(result.stderr)
            # Recognize input rejections. Unknown diagnostics, including
            # object, index and filesystem errors, remain execution errors.
            rejected = (
                rb"error: (?:patch failed: .*|No valid patches in input.*|"
                rb"corrupt patch at line \d+|invalid path .*|unrecognized input.*|"
                rb"patch fragment without header .*|"
                rb".*: (?:patch does not apply|does not exist in index|"
                rb"already exists in index|wrong type|wrong mode))"
            )
            lines = result.stderr.splitlines()
            if result.returncode > 0 and lines and all(re.fullmatch(rejected, line) for line in lines):
                return False
            result.check_returncode()

        def changed(kind):
            return git("diff", "--cached", "--name-only", "--no-renames", "-z",
                       f"--diff-filter={kind}", base, "--", capture_output=True, env=env).stdout

        removed = changed("D")
        if removed:
            for name in removed.rstrip(b"\0").split(b"\0"):
                path = app / os.fsdecode(name)
                if not path.parent.resolve().is_relative_to(app):
                    raise ValueError(f"Candidate path points outside the worktree: {name!r}")
                path.unlink(missing_ok=True)
        written = changed("d")
        if written:
            git("checkout-index", "--force", "-z", "--stdin", input=written, env=env)
    return True


def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "-c", f"safe.directory={app}", "-C", str(app), *map(str, args)],
            check=check,
            **kwargs,
        )

    config = json.loads((tests / "config.json").read_bytes())
    base = git("rev-parse", "--verify", config["base_commit"] + "^{commit}",
               capture_output=True, text=True).stdout.strip()
    candidate = artifacts / "model.patch"
    try:
        patch = candidate.read_bytes()
    except FileNotFoundError:
        patch = b""
    if patch and not apply_candidate(git, app, base, patch):
        print("[verifier] Submitted model.patch does not apply to the fixed Base", flush=True)
        (logs / "reward-details.json").write_text(json.dumps({
            "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": True,
        }) + "\n")
        (logs / "reward.json").write_text('{"reward": 0}\n')
        return

    names = set(json.loads((tests / "verifier-owned-paths.json").read_bytes()))
    policy = tests / "integrity.json"
    if policy.is_file():
        globs = json.loads(policy.read_bytes()).get("candidate_test_paths", [])
        if globs:
            tracked = git("diff", "--name-only", "-z", base, capture_output=True, text=True).stdout
            added = git("ls-files", "--others", "--exclude-standard", "-z",
                        capture_output=True, text=True).stdout
            names.update(name for name in (tracked + added).split("\0")
                         if name and any(fnmatchcase(name, pattern) for pattern in globs))
    for name in sorted(names):
        relative = PurePosixPath(name)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError(f"Invalid verifier path: {name}")
        path = app / relative
        if not path.parent.resolve().is_relative_to(app):
            raise ValueError(f"Verifier path points outside the worktree: {name}")
        preimage = git("ls-tree", "-z", base, "--", name, capture_output=True).stdout
        if preimage:
            git("restore", "--source", base, "--worktree", "--", name)
        else:
            path.unlink(missing_ok=True)

    git("apply", "--whitespace=nowarn", "--", tests / "test_patch.diff")
    inner = app / "test.sh"
    if inner.is_file():
        inner.chmod(inner.stat().st_mode | 0o111)


if __name__ == "__main__":
    prepare(
        Path(os.environ.get("APP_DIR", "/app")),
        Path(os.environ.get("TESTS_DIR", "/tests")).resolve(),
        Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
        Path(os.environ.get("VERIFIER_DIR", "/logs/verifier")).resolve(),
    )
