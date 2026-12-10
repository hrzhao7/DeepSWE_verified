"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
import tempfile


# Git also uses nonzero exit codes for index and object I/O errors.
PATCH_REJECTION = re.compile(
    rb"error: (?:patch failed: .+|.+: (?:patch does not apply|already exists in index|"
    rb"does not exist in index|wrong type|does not match index)|"
    rb"corrupt patch at line \d+|No valid patches in input .*|"
    rb"unrecognized input|invalid path '.+'|patch fragment without header at line .+)"
)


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
    if candidate.is_file() and candidate.stat().st_size:
        with tempfile.TemporaryDirectory() as temp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "LC_ALL": "C"}
            git("read-tree", base, env=env)
            apply_args = ("apply", "--cached", "--whitespace=nowarn")
            result = git(*apply_args, "--check", "--", candidate, env=env,
                         check=False, stderr=subprocess.PIPE)
            if result.returncode:
                sys.stderr.buffer.write(result.stderr)
                errors = result.stderr.splitlines()
                if result.returncode not in (1, 128) or not errors or not all(
                    PATCH_REJECTION.fullmatch(line) for line in errors
                ):
                    result.check_returncode()
                (logs / "reward-details.json").write_text(json.dumps({
                    "verdict": "candidate_failed", "apply_failed": True, "eval_exit_code": 1,
                    "errors": [], "missing_required_cases": [],
                }) + "\n")
                (logs / "reward.json").write_text('{"reward": 0}\n')
                return
            git(*apply_args, "--", candidate, env=env)
            diff_args = ("diff", "--cached", "--name-only", "--no-renames", "-z")
            deleted = git(*diff_args, "--diff-filter=D", base, env=env, capture_output=True).stdout
            updated = git(*diff_args, "--diff-filter=d", base, env=env, capture_output=True).stdout
            for name in deleted.split(b"\0"):
                if name:
                    path = app / os.fsdecode(name)
                    if not path.parent.resolve().is_relative_to(app):
                        raise ValueError(f"Candidate path points outside the worktree: {path}")
                    path.unlink(missing_ok=True)
            git("checkout-index", "--force", "-z", "--stdin", env=env, input=updated)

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
