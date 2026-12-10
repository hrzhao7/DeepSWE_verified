"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
from tempfile import TemporaryDirectory


# Only unambiguous Git input diagnostics are eligible for a candidate zero.
PATCH_ERRORS = tuple(re.compile(pattern) for pattern in (
    r"error: patch failed: .+:\d+",
    r"error: .+: (?:patch does not apply|does not exist in index|already exists in index|wrong type)",
    r"error: (?:corrupt patch at line \d+|No valid patches in input.*|invalid path .*|unrecognized input)",
))


def apply_candidate(app, git, base, candidate):
    with TemporaryDirectory(prefix="rego-patch-index-") as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, capture_output=True, text=True, errors="replace")
        if result.returncode:
            print(result.stderr, end="", file=sys.stderr)
            lines = result.stderr.splitlines()
            if result.returncode in (1, 128) and lines and all(
                any(pattern.fullmatch(line) for pattern in PATCH_ERRORS) for line in lines
            ):
                return False
            result.check_returncode()

        if git("apply", "--check", "--", candidate, check=False, capture_output=True).returncode == 0:
            git("apply", "--whitespace=nowarn", "--", candidate)
            return True
        if git("apply", "--reverse", "--check", "--", candidate,
               check=False, capture_output=True).returncode == 0:
            return True

        def changed_paths(status):
            result = git("diff", "--cached", "--name-only", "--no-renames", "-z",
                         f"--diff-filter={status}", base, env=env, capture_output=True)
            return result.stdout

        # A partially prepared worktree can contain stale files from this patch.
        # Restore only the affected paths before applying it again.
        added = changed_paths("A")
        existing = changed_paths("DMT")
        for name in added.split(b"\0"):
            if name:
                path = app / os.fsdecode(name)
                if not path.parent.resolve().is_relative_to(app):
                    raise ValueError(f"Candidate path points outside the worktree: {path}")
                path.unlink(missing_ok=True)
        if existing:
            git("--literal-pathspecs", "restore", "--source", base, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", input=existing)
        git("apply", "--whitespace=nowarn", "--", candidate)
        return True


def record_rejected_patch():
    logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
    (logs / "reward-details.json").write_text(json.dumps({
        "verdict": "candidate_failed", "eval_exit_code": 1,
        "apply_failed": True, "reason": "Candidate patch does not apply to the fixed Base",
    }) + "\n")
    (logs / "reward.json").write_text('{"reward": 0}\n')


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
        candidate_size = candidate.stat().st_size
    except FileNotFoundError:
        candidate_size = 0
    if candidate_size and not apply_candidate(app, git, base, candidate):
        record_rejected_patch()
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
