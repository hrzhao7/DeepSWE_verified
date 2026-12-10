"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
from tempfile import TemporaryDirectory


def apply_candidate(git, base, candidate):
    # Validate against the fixed tree regardless of the image's worktree or
    # whether the caller has already applied the candidate.
    with TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, capture_output=True, text=True)
        if result.returncode:
            lines = result.stderr.splitlines()
            for line in lines:
                print(line, flush=True)
            # Git apply uses the same exit codes for several input and I/O
            # failures. Only grade diagnostics known to indicate bad input.
            mismatch = r"error: (?:patch failed: .+|.+: (?:patch does not apply|does not exist in index|already exists in index))"
            malformed = r"error: (?:No valid patches in input.*|corrupt patch at line \d+|unrecognized input)"
            if lines and all(re.fullmatch(mismatch + "|" + malformed, line) for line in lines):
                return False
            result.check_returncode()

        paths = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                    env=env, capture_output=True).stdout.split(b"\0")[:-1]
        if paths:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul",
                env=env, input=b"\0".join(paths) + b"\0")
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
    if candidate.is_file() and candidate.stat().st_size and not apply_candidate(git, base, candidate):
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        print("[verifier] model.patch does not apply to the fixed Base", flush=True)
        (logs / "reward-details.json").write_text(json.dumps({
            "verdict": "candidate_failed",
            "eval_exit_code": 1,
            "apply_failed": True,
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
