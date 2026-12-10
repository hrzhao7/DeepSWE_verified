"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


# Git uses the same exit status for some bad inputs and operational errors.
# Only diagnostics attributable to the submitted diff are scored as a rejection.
PATCH_INPUT_ERROR = re.compile(
    r"error: (?:patch failed: .+|.+: (?:patch does not apply|"
    r"does not exist in index|already exists in index|"
    r"does not match index|wrong type|wrong mode)|"
    r"(?:corrupt patch at line|patch fragment without header at line|"
    r"unrecognized input at line|git diff header lacks filename information at line) .+|"
    r"No valid patches in input.*|invalid path '.+'(?: in patch)?)"
)


def apply_candidate(git, app, candidate, base):
    # Check against the fixed preimage even when a worktree happens to contain
    # the submitted postimage. The temporary index leaves the real index alone.
    with TemporaryDirectory(prefix="state-data-patch-") as scratch:
        index_env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=index_env)
        applied = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                      env=index_env, check=False, capture_output=True, text=True, errors="replace")
        if applied.returncode:
            diagnostics = applied.stderr.splitlines()
            if diagnostics and all(PATCH_INPUT_ERROR.fullmatch(line) for line in diagnostics):
                return applied.stderr.strip()
            sys.stderr.write(applied.stderr)
            applied.check_returncode()

        removed = git("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=D",
                      "-z", base, env=index_env, capture_output=True).stdout
        for name in removed.split(b"\0"):
            if name:
                path = app / os.fsdecode(name)
                if not path.parent.resolve().is_relative_to(app):
                    raise ValueError(f"Deleted candidate path points outside the worktree: {path}")
                path.unlink(missing_ok=True)
        updated = git("diff", "--cached", "--name-only", "--no-renames", "--diff-filter=AMT",
                      "-z", base, env=index_env, capture_output=True).stdout
        if updated:
            git("checkout-index", "--force", "-z", "--stdin", env=index_env, input=updated)
    return None


def record_rejection(config, logs, message):
    print(f"[verifier] submitted model.patch failed to apply to fixed Base:\n{message}", flush=True)
    details = {
        "verdict": "candidate_failed", "eval_exit_code": 1,
        "apply_failed": 1, "apply_error": message,
        "f2p_passed": 0, "f2p_total": len(config["f2p_node_ids"]),
        "p2p_passed": 0, "p2p_total": len(config["p2p_node_ids"]),
        "additional_passed": 0, "additional_total": 0,
    }
    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
    (logs / "reward.json").write_text(json.dumps({"reward": 0}) + "\n")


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
    if candidate.is_file() and candidate.stat().st_size:
        message = apply_candidate(git, app, candidate, base)
        if message is not None:
            record_rejection(config, logs, message)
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
