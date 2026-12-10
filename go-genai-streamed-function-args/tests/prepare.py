"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
from tempfile import TemporaryDirectory


def rejected_patch(stderr):
    # Git uses overlapping exit codes for bad input and repository or I/O errors.
    # Only recognized patch diagnostics qualify for a candidate zero.
    messages = stderr.splitlines()
    prefixes = (
        b'error: No valid patches in input',
        b'error: corrupt patch at line ',
        b'error: patch fragment without header ',
        b'error: unrecognized input',
        b'error: patch failed: ',
        b'error: invalid path ',
    )
    suffixes = (
        b': patch does not apply',
        b': does not exist in index',
        b': already exists in index',
        b': wrong type',
    )
    return bool(messages) and all(
        line.startswith(prefixes) or
        (line.startswith(b'error: ') and line.endswith(suffixes))
        for line in messages
    )


def apply_candidate(git, worktree_path, base, candidate):
    with TemporaryDirectory(prefix="verifier-index-") as temporary:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temporary) / "index"), LC_ALL="C")
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, capture_output=True)
        if result.returncode:
            sys.stderr.buffer.write(result.stderr)
            if rejected_patch(result.stderr):
                return False
            result.check_returncode()

        diff = ("diff", "--cached", "--no-renames", "--name-only", "-z")
        deleted = git(*diff, "--diff-filter=D", base, "--", env=env, capture_output=True).stdout
        updated = git(*diff, "--diff-filter=d", base, "--", env=env, capture_output=True).stdout
        for name in deleted.split(b"\0")[:-1]:
            path = worktree_path(os.fsdecode(name))
            if not path.is_symlink() and path.is_dir():
                path.rmdir()
            else:
                path.unlink(missing_ok=True)
        if updated:
            git("checkout-index", "--force", "-z", "--stdin", env=env, input=updated)
    return True


def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "-c", f"safe.directory={app}", "-C", str(app), *map(str, args)],
            check=check,
            **kwargs,
        )

    def worktree_path(name):
        relative = PurePosixPath(name)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError(f"Invalid worktree path: {name}")
        path = app / relative
        if not path.parent.resolve().is_relative_to(app):
            raise ValueError(f"Path points outside the worktree: {name}")
        return path

    config = json.loads((tests / "config.json").read_bytes())
    base = git("rev-parse", "--verify", config["base_commit"] + "^{commit}",
               capture_output=True, text=True).stdout.strip()
    candidate = artifacts / "model.patch"
    try:
        size = candidate.stat().st_size
    except FileNotFoundError:
        size = 0
    if size and not apply_candidate(git, worktree_path, base, candidate):
        detail = {"eval_exit_code": 1, "verdict": "candidate_failed", "apply_failed": 1}
        (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
        (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')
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
        path = worktree_path(name)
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
