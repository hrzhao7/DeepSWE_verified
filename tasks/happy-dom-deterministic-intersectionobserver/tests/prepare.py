"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
from tempfile import TemporaryDirectory


def apply_candidate(git, app, base, candidate, logs):
    # Validate the submitted preimage against the fixed Base independently of
    # any files the image or the harness has already placed in the worktree.
    with TemporaryDirectory(prefix="happy-dom-candidate-") as temporary:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        apply = ("apply", "--cached", "--whitespace=nowarn")
        checked = git(*apply, "--check", "--", candidate, env=env, check=False,
                      capture_output=True, text=True)
        if checked.returncode:
            print(checked.stderr, end="", flush=True)
            # Ordinary apply errors are candidate failures. Git or filesystem
            # errors must still surface as evaluation errors.
            patch_error = re.compile(
                r"error: (patch failed: .*|.*: (?:patch does not apply|does not exist in index|"
                r"already exists in index|does not match index)|corrupt patch at line \d+|"
                r"No valid patches in input.*|invalid path '.*')"
            )
            diagnostics = checked.stderr.splitlines()
            if not diagnostics or not all(patch_error.fullmatch(line) for line in diagnostics):
                checked.check_returncode()
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "reward.json").write_text(json.dumps({"reward": 0}) + "\n")
            (logs / "reward-details.json").write_text(json.dumps({
                "verdict": "candidate_failed", "apply_failed": 1,
                "errors": [], "reason": "model.patch does not apply to the fixed Base",
            }) + "\n")
            return False
        git(*apply, "--", candidate, env=env)
        diff = ("diff", "--cached", "--no-renames", "--name-only", "-z", base)
        removed = git(*diff, "--diff-filter=D", env=env, capture_output=True).stdout
        for name in removed.split(b"\0"):
            if name:
                (app / os.fsdecode(name)).unlink(missing_ok=True)
        remaining = git(*diff, "--diff-filter=d", env=env, capture_output=True).stdout
        if remaining:
            git("checkout-index", "--force", "-z", "--stdin", env=env, input=remaining)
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
    if candidate.is_file() and candidate.stat().st_size:
        if not apply_candidate(git, app, base, candidate, logs):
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
