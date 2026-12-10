"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
from tempfile import TemporaryDirectory


PATCH_REJECTIONS = re.compile(
    r"error: (?:patch failed: .+:[0-9]+|.+: (?:patch does not apply|"
    r"already exists in index|does not exist in index|wrong type)|"
    r"corrupt patch at line [0-9]+|unrecognized input|"
    r"No valid patches in input \(allow with \"--allow-empty\"\)|invalid path '.+')"
)


def apply_candidate(git, base, candidate):
    # Check against the fixed Base, even when the image already contains
    # some or all of the submitted postimage.
    with TemporaryDirectory() as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"),
                   GIT_LITERAL_PATHSPECS="1", LC_ALL="C")
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn")
        result = git(*args, "--check", "--", candidate, env=env, check=False,
                     capture_output=True, text=True)
        if result.returncode:
            lines = result.stderr.splitlines()
            if result.returncode in (1, 128) and lines and all(
                PATCH_REJECTIONS.fullmatch(line) for line in lines
            ):
                print(result.stderr, end="")
                return False
            result.check_returncode()

        git(*args, "--", candidate, env=env)
        postimage = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
        paths = git("diff-tree", "--no-commit-id", "--name-only", "--no-renames",
                    "-r", "-z", base, postimage, env=env, capture_output=True).stdout
        if paths:
            git("read-tree", base, env=env)
            git("restore", "--source", postimage, "--worktree", "--pathspec-from-file=-",
                "--pathspec-file-nul", env=env, input=paths)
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
    if candidate.is_file() and candidate.stat().st_size and not apply_candidate(git, base, candidate):
        (logs / "reward-details.json").write_text(json.dumps({
            "eval_exit_code": 1,
            "verdict": "candidate_failed",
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
        Path(os.environ.get("VERIFIER_DIR", "/logs/verifier")).resolve(),
    )
