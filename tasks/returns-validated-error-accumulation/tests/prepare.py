"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
import sys
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
from tempfile import TemporaryDirectory


# Git uses the same exit codes for input errors and repository/IO errors.
# Only recognized patch diagnostics from the isolated Base index are scored.
PATCH_ERRORS = (
    re.compile(r"error: (?:patch failed: .+:[0-9]+|.+: patch does not apply)"),
    re.compile(r"error: .+: (?:does not exist in index|already exists in index|"
               r"wrong type|wrong mode|has type .* but expected .*)"),
    re.compile(r"error: (?:corrupt patch at line [0-9]+|"
               r"No valid patches in input.*|patch fragment without header at line .*|"
               r"invalid path '.+'|unrecognized input|patch with only garbage at line .*)"),
)


def rejected_patch(result):
    diagnostics = result.stderr.splitlines()
    return result.returncode in (1, 128) and bool(diagnostics) and all(
        any(pattern.fullmatch(line) for pattern in PATCH_ERRORS)
        for line in diagnostics
    )


def write_patch_failure(logs, qualification):
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": 1,
        "f2p_passed": 0,
        "f2p_total": len(qualification["fail_to_pass"]),
        "p2p_passed": 0,
        "p2p_total": len(qualification["pass_to_pass"]),
        "additional_passed": 0,
        "additional_total": len(qualification.get("required_additions", [])),
    }
    (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
    (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')


def worktree_path(app, name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"Invalid verifier path: {name}")
    path = app / relative
    if not path.parent.resolve().is_relative_to(app):
        raise ValueError(f"Verifier path points outside the worktree: {name}")
    return path


def apply_candidate(git, app, base, candidate):
    with TemporaryDirectory(prefix="verifier-index-") as temporary:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, capture_output=True, text=True, errors="replace")
        if result.returncode:
            sys.stderr.write(result.stderr)
            if rejected_patch(result):
                return False
            result.check_returncode()

        reverse = git("apply", "--reverse", "--check", "--", candidate,
                      check=False, capture_output=True)
        if reverse.returncode == 0:
            return True

        diff = ("diff", "--cached", "--no-renames", "--name-only", "-z")
        additions = git(*diff, "--diff-filter=A", base, env=env, capture_output=True)
        originals = git(*diff, "--diff-filter=DMT", base,
                        env=env, capture_output=True)
        for name in os.fsdecode(originals.stdout).split("\0"):
            if name:
                worktree_path(app, name)
                git("restore", "--source", base, "--worktree", "--", name)
        for name in os.fsdecode(additions.stdout).split("\0"):
            if name:
                path = worktree_path(app, name)
                if path.is_symlink() or path.is_file():
                    path.unlink()
        git("apply", "--whitespace=nowarn", "--", candidate)
    return True

def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "-c", f"safe.directory={app}", "-C", str(app), "--literal-pathspecs", *map(str, args)],
            check=check,
            **kwargs,
        )

    config = json.loads((tests / "config.json").read_bytes())
    base = git("rev-parse", "--verify", config["base_commit"] + "^{commit}",
               capture_output=True, text=True).stdout.strip()
    candidate = artifacts / "model.patch"
    try:
        size = candidate.stat().st_size
    except FileNotFoundError:
        size = 0
    if size and not apply_candidate(git, app, base, candidate):
        qualification = json.loads((tests / "qualification.json").read_bytes())
        write_patch_failure(logs, qualification)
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


if __name__ == "__main__":
    prepare(
        Path(os.environ.get("APP_DIR", "/app")),
        Path(os.environ.get("TESTS_DIR", "/tests")).resolve(),
        Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
        Path(os.environ.get("VERIFIER_DIR", "/logs/verifier")).resolve(),
    )
