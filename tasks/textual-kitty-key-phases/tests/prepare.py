"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


def worktree_path(app, name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"Invalid worktree path: {name}")
    path = app / relative
    if not path.parent.resolve().is_relative_to(app):
        raise ValueError(f"Path points outside the worktree: {name}")
    return path


def apply_candidate(git, app, base, candidate):
    # Validate against the fixed Base. A live worktree can contain either
    # residue or a submitted patch that was already applied.
    with TemporaryDirectory(prefix="candidate-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        check = git("apply", "--cached", "--check", "--whitespace=nowarn", "--", candidate,
                    env=env, check=False, capture_output=True)
        if check.returncode:
            diagnostics = check.stderr.decode(errors="replace")
            # A Git/tool failure has no candidate verdict. Accept only Git's
            # diagnostics for a rejected preimage or malformed patch.
            lines = diagnostics.splitlines()
            if lines and all(re.fullmatch(
                r"error: (?:patch failed: .+|.+: (?:patch does not apply|does not exist in index|already exists in index)"
                r"|corrupt patch at line \d+|No valid patches in input.*|unrecognized input)",
                line,
            ) for line in lines):
                sys.stderr.write(diagnostics)
                return False
            sys.stderr.write(diagnostics)
            check.check_returncode()

        git("apply", "--cached", "--whitespace=nowarn", "--", candidate, env=env)
        # Both path sets come from the Base-relative temporary index. Write
        # only those paths and leave the real staged state alone.
        deleted = git("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=D",
                      "-z", base, env=env, capture_output=True).stdout
        updated = git("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=ACMRT",
                      "-z", base, env=env, capture_output=True).stdout
        for raw_name in deleted.split(b"\0")[:-1]:
            worktree_path(app, os.fsdecode(raw_name)).unlink(missing_ok=True)
        if updated:
            git("checkout-index", "--force", "--stdin", "-z", env=env, input=updated)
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
        path = worktree_path(app, name)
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
    accepted = prepare(
        Path(os.environ.get("APP_DIR", "/app")),
        Path(os.environ.get("TESTS_DIR", "/tests")).resolve(),
        Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
    )
    if not accepted:
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        detail = {"verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": 1}
        (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
        (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')
