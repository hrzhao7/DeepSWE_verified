"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile


def apply_candidate(git, app, base, candidate):
    with tempfile.TemporaryDirectory() as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, capture_output=True, text=True)
        if result.returncode:
            print(result.stderr, end="", file=sys.stderr)
            errors = [line for line in result.stderr.splitlines() if line.startswith("error: ")]
            input_error = re.compile(
                r"error: (?:patch failed: .*|corrupt patch at line \d+|"
                r"No valid patches in input.*|unrecognized input|invalid path .*|"
                r".+: (?:patch does not apply|already exists in index|"
                r"does not exist in index|does not match index))"
            )
            if result.returncode in (1, 128) and errors and not any(
                line.startswith("fatal:") for line in result.stderr.splitlines()
            ) and all(input_error.fullmatch(line) for line in errors):
                return False
            result.check_returncode()

        if git("apply", "--reverse", "--check", "--", candidate,
               check=False, capture_output=True).returncode == 0:
            return True

        changed = git("diff", "--cached", "--name-only", "--no-renames", "-z", base, "--",
                      env=env, capture_output=True).stdout
        for name in filter(None, os.fsdecode(changed).split("\0")):
            path = app / name
            if not path.parent.resolve().is_relative_to(app):
                raise ValueError(f"Candidate path points outside the worktree: {name}")
            pathspec = f":(literal){name}"
            preimage = git("ls-tree", "-z", base, "--", name, capture_output=True,
                           env={**os.environ, "GIT_LITERAL_PATHSPECS": "1"}).stdout
            if preimage:
                git("restore", "--source", base, "--worktree", "--", pathspec)
            else:
                path.unlink(missing_ok=True)
        git("apply", "--whitespace=nowarn", "--", candidate)
        return True


def prepare(app, tests, artifacts):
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
        if not apply_candidate(git, app, base, candidate):
            return False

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
    return True


if __name__ == "__main__":
    prepared = prepare(
        Path(os.environ.get("APP_DIR", "/app")),
        Path(os.environ.get("TESTS_DIR", "/tests")).resolve(),
        Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
    )
    if not prepared:
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        (logs / "reward.json").write_text(json.dumps({"reward": 0, "apply_failed": 1}) + "\n")
        detail = {"verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": True,
                  "reason": "Submitted model.patch does not apply to the fixed base"}
        (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
