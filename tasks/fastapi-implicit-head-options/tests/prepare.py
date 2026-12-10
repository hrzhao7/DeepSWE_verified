"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
from tempfile import TemporaryDirectory


def apply_candidate(git, app, base, candidate):
    # Validate the submitted diff against the fixed baseline, independent of
    # whether the runner already populated the live index or worktree.
    with TemporaryDirectory() as temp:
        clean_index = os.environ | {
            "GIT_INDEX_FILE": str(Path(temp) / "index"),
            "LC_ALL": "C",
        }
        git("read-tree", base, env=clean_index)
        result = git("apply", "--cached", "--whitespace=nowarn", "--",
                     candidate, env=clean_index, check=False, capture_output=True)
        if result.returncode:
            reason = result.stderr.decode(errors="replace").strip()
            if invalid_patch(reason):
                print(f"[verifier] Submitted patch rejected: {reason}")
                return reason
            raise subprocess.CalledProcessError(result.returncode, result.args,
                                                stderr=result.stderr)
        changes = git("diff", "--cached", "--no-renames", "--name-status", "-z",
                      base, env=clean_index, capture_output=True).stdout.split(b"\0")[:-1]

    # Restore only affected paths. Reapplying the verified diff gives the same
    # result on a clean worktree and when the runner left candidate files behind.
    paths = list(zip(changes[::2], changes[1::2]))
    tracked = [path for status, path in paths if status != b"A"]
    if tracked:
        git("--literal-pathspecs", "restore", "--source", base, "--worktree",
            "--pathspec-from-file=-", "--pathspec-file-nul",
            input=b"\0".join(tracked) + b"\0")
    for status, path in paths:
        if status == b"A":
            new_path = app / os.fsdecode(path)
            if new_path.parent.resolve().is_relative_to(app) and not new_path.is_dir():
                new_path.unlink(missing_ok=True)

    git("apply", "--whitespace=nowarn", "--", candidate)
    return ""


def invalid_patch(reason):
    # The clean index was loaded successfully. Only known input diagnostics
    # are scored here. Unrecognized Git errors propagate as evaluation errors.
    return all(re.fullmatch(
        r'(?:warning: .*|'
        r'error: (?:No valid patches in input.*|corrupt patch at line [0-9]+|'
        r'unrecognized input|patch failed: .*|.*: patch does not apply|'
        r'.*: (?:does not exist|already exists|does not match) in index|'
        r'invalid path .*|patch fragment without header at line .*|'
        r'git diff header lacks filename information when removing .*|'
        r'patch with only garbage at line [0-9]+))',
        line,
    ) for line in reason.splitlines()) and bool(reason)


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
        invalid = apply_candidate(git, app, base, candidate)
        if invalid:
            logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
            logs.mkdir(parents=True, exist_ok=True)
            (logs / "reward-details.json").write_text(json.dumps({
                "verdict": "candidate_failed",
                "eval_exit_code": 1,
                "apply_failed": 1,
                "reason": invalid,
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
    )
