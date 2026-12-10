"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
from tempfile import TemporaryDirectory


# Git uses the same exit code for some input and repository errors.
PATCH_ERRORS = (
    "error: patch failed:",
    "error: corrupt patch at line ",
    "error: unrecognized input",
    "error: No valid patches in input",
    "error: git diff header lacks filename information",
    "error: patch fragment without header at line ",
    "error: invalid path ",
)
PATCH_ERROR_ENDINGS = (
    ": patch does not apply",
    ": already exists in index",
    ": does not exist in index",
    ": wrong type",
    ": does not match index",
)


def apply_candidate(app, git, base, patch):
    """Validate and apply the submission against a private copy of Base's index."""
    with TemporaryDirectory(prefix="cliffy-verifier-index-") as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn", "--")
        check = git(*args, patch, env=env, check=False, capture_output=True, text=True)
        if check.returncode:
            sys.stderr.write(check.stderr)
            errors = check.stderr.splitlines()
            if (check.returncode in (1, 128) and errors and all(
                line.startswith(PATCH_ERRORS)
                or (line.startswith("error: ") and line.endswith(PATCH_ERROR_ENDINGS))
                for line in errors
            )):
                return False
            check.check_returncode()

        # Only install files changed by this patch, leaving unrelated image files
        # and the repository's real index alone.
        diff = ("diff", "--cached", "--name-only", "--no-renames", "-z")
        deleted = git(*diff, "--diff-filter=D", base, env=env, capture_output=True).stdout
        files = git(*diff, "--diff-filter=d", base, env=env, capture_output=True).stdout
        for path in deleted.split(b"\0"):
            if path:
                target = app / os.fsdecode(path)
                if not target.parent.resolve().is_relative_to(app):
                    raise ValueError(f"Candidate path points outside the worktree: {target}")
                target.unlink(missing_ok=True)
        if files:
            git("checkout-index", "--force", "-z", "--stdin", env=env, input=files)
        return True


def reject_candidate(tests, logs):
    subprocess.run([sys.executable, "-I", str(tests / "grader.py"), "grade", "--apply-failed"],
                   check=True)
    qualification = json.loads((tests / "qualification.json").read_bytes())
    details = {
        "eval_exit_code": 1,
        "verdict": "candidate_failed",
        "apply_failed": 1,
        "upstream_whitelist_reward": 0,
        "errors": [],
    }
    for prefix, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                        ("additional", "required_additions")):
        details[f"{prefix}_passed"] = 0
        details[f"{prefix}_total"] = len(qualification.get(key, []))
    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")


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
    try:
        has_patch = candidate.stat().st_size > 0
    except FileNotFoundError:
        has_patch = False
    if has_patch and not apply_candidate(app, git, base, candidate):
        reject_candidate(tests, Path(os.environ.get("VERIFIER_DIR", "/logs/verifier")))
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
