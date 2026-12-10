"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


PATCH_INPUT_ERROR = re.compile(
    r"error: (?:patch failed: .*|.*: patch does not apply|"
    r".*: (?:already exists|does not exist) in index|"
    r"corrupt patch at line \d+|patch with only garbage at line \d+|"
    r"unrecognized input|No valid patches in input.*)"
)


def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "--literal-pathspecs", "-c", f"safe.directory={app}", "-C", str(app), *map(str, args)],
            check=check,
            **kwargs,
        )

    config = json.loads((tests / "config.json").read_bytes())
    base = git("rev-parse", "--verify", config["base_commit"] + "^{commit}",
               capture_output=True, text=True).stdout.strip()
    candidate = artifacts / "model.patch"
    if candidate.is_file() and candidate.stat().st_size:
        # Validate against the committed preimage before inspecting the worktree.
        # The resulting index also supplies the exact paths to restore.
        with TemporaryDirectory() as directory:
            index_env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
            git("read-tree", base, env=index_env)
            applied = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                          env=index_env, check=False, stderr=subprocess.PIPE, text=True)
            if applied.returncode:
                print(applied.stderr, end="", file=sys.stderr)
                errors = applied.stderr.splitlines()
                if not errors or not all(PATCH_INPUT_ERROR.fullmatch(line) for line in errors):
                    applied.check_returncode()
                (logs / "reward-details.json").write_text(json.dumps({
                    "verdict": "candidate_failed",
                    "eval_exit_code": 1,
                    "apply_failed": True,
                    "reason": "model.patch does not apply to the fixed base",
                }) + "\n")
                (logs / "reward.json").write_text('{"reward": 0}\n')
                return
            changes = git("diff", "--cached", "--name-status", "--no-renames", "-z", base,
                          env=index_env, capture_output=True).stdout
        entries = iter(changes.decode(errors="surrogateescape").split("\0")[:-1])
        for status in entries:
            name = next(entries)
            path = app / name
            if not path.parent.resolve().is_relative_to(app):
                raise ValueError(f"Candidate path points outside the worktree: {name}")
            if status == "A":
                path.unlink(missing_ok=True)
            else:
                git("restore", "--source", base, "--worktree", "--", name)
        git("apply", "--whitespace=nowarn", "--", candidate)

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
