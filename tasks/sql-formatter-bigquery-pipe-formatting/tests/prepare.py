"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
from tempfile import TemporaryDirectory


PATCH_ERROR = re.compile(
    r"error: (?:No valid patches in input.*|corrupt patch at line \d+|"
    r"patch fragment without header.*|unrecognized input.*|"
    r"patch failed: .*|.*: (?:patch does not apply|does not exist in index|"
    r"already exists in index|already exists in working directory)|invalid path '.*')"
)


def apply_candidate(git, base, candidate):
    # Derive the postimage from the fixed base, even if the live worktree
    # already contains the patch or generated files absent from Git.
    with TemporaryDirectory() as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn")
        checked = git(*args, "--check", "--", candidate, env=env, check=False,
                      capture_output=True, text=True, errors="replace")
        if checked.returncode:
            sys.stderr.write(checked.stderr)
            errors = checked.stderr.splitlines()
            if checked.returncode == 1 and errors and all(PATCH_ERROR.fullmatch(line) for line in errors):
                return False
            checked.check_returncode()

        git(*args, "--", candidate, env=env)
        changed = git("diff-index", "--cached", "--name-only", "--no-renames", "-z", base,
                      env=env, capture_output=True).stdout
        if changed:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            # Anchor path arguments literally and match additions, deletions
            # and renames against the base index.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", f"--source={tree}", "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=changed)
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
        patch_size = candidate.stat().st_size
    except FileNotFoundError:
        patch_size = 0
    if patch_size and not apply_candidate(git, base, candidate):
        qualification = json.loads((tests / "qualification.json").read_bytes())
        details = {
            "eval_exit_code": 1,
            "verdict": "candidate_failed",
            "apply_failed": 1,
            "reason": "Submitted patch does not apply to the fixed Git base",
        }
        for group, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                           ("additional", "required_additions")):
            details[f"{group}_passed"] = 0
            details[f"{group}_total"] = len(qualification.get(key, []))
        (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
        (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')
        return

    # Read the runner settings directly from the fixed base.
    package = json.loads(git("show", f"{base}:package.json", capture_output=True).stdout)
    (logs / "jest-config.json").write_text(json.dumps({**package["jest"], "rootDir": str(app)}) + "\n")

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
