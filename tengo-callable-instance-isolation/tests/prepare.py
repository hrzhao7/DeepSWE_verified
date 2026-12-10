"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory


# Git uses the same exit codes for patch rejection and some repository errors.
# Only known input diagnostics from the fixed-base check can earn an apply failure.
PATCH_REJECTION = re.compile(
    rb"error: (?:patch failed: .*|.*: patch does not apply|"
    rb".*: (?:does not exist|already exists) in index|.*: wrong type|"
    rb"corrupt patch at line \d+|unrecognized input|"
    rb"No valid patches in input \(allow with [^)]*\)|"
    rb"patch fragment without header at line .*|invalid path '.*'|"
    rb".*: does not match index|.*: does not match the current contents|"
    rb"cannot apply binary patch to .* without full index line|"
    rb"git diff header lacks filename information when removing \d+ leading pathname components.*)"
)


def apply_candidate(git, base, candidate):
    with TemporaryDirectory(prefix="tengo-verifier-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        apply = ("apply", "--cached", "--whitespace=nowarn")
        result = git(*apply, "--check", "--", candidate, env=env, check=False, capture_output=True)
        if result.returncode:
            sys.stderr.buffer.write(result.stderr)
            diagnostics = result.stderr.splitlines()
            if result.returncode in (1, 128) and diagnostics and all(
                PATCH_REJECTION.fullmatch(line) for line in diagnostics
            ):
                return False
            result.check_returncode()

        git(*apply, "--", candidate, env=env)
        postimage = git("write-tree", env=env, capture_output=True).stdout.strip().decode("ascii")
        paths = git("diff-tree", "-r", "--no-renames", "--name-only", "-z", base, postimage,
                    env=env, capture_output=True).stdout
        if paths:
            # Restore against the Base index so deleted paths still have entries,
            # even when the caller has already staged the same deletion.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", postimage, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)
    return True


def record_apply_failure(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    counts = {}
    for prefix, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                        ("additional", "required_additions")):
        counts[f"{prefix}_passed"] = 0
        counts[f"{prefix}_total"] = len(qualification.get(key, []))
    (logs / "reward-details.json").write_text(json.dumps({
        "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": 1,
        "reason": "model.patch does not apply to the fixed Base",
        "errors": [], "missing_reports": [], "missing_required_cases": [], **counts,
    }) + "\n")
    (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')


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
        patch_stat = candidate.stat()
    except FileNotFoundError:
        patch_stat = None
    if patch_stat is not None:
        if not stat.S_ISREG(patch_stat.st_mode):
            raise ValueError(f"Expected a regular model patch: {candidate}")
        if patch_stat.st_size and not apply_candidate(git, base, candidate):
            record_apply_failure(tests, logs)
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
