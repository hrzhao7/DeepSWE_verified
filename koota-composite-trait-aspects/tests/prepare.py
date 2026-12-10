"""Prepare a candidate from the fixed Base and install the published tests."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
from tempfile import TemporaryDirectory


# Only diagnosed patch-input errors become candidate failures. Git and
# filesystem failures must still abort preparation as evaluation errors.
PATCH_INPUT_ERROR = re.compile(
    rb"error: (?:patch failed: .*|.*: patch does not apply|"
    rb".* does not exist in index|.* already exists in index|"
    rb"corrupt patch at line \d+|No valid patches in input.*|"
    rb"unrecognized input|patch fragment without header at line .*|invalid path .*)"
)


def apply_candidate(git, app, base, candidate):
    with TemporaryDirectory(prefix="koota-candidate-index-") as temporary:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, stderr=subprocess.PIPE)
        if result.returncode:
            diagnostics = result.stderr.splitlines()
            if diagnostics and all(PATCH_INPUT_ERROR.fullmatch(line) for line in diagnostics):
                return os.fsdecode(result.stderr).strip()
            raise RuntimeError(os.fsdecode(result.stderr).strip() or
                               f"git apply exited with {result.returncode}")

        diff = ("diff", "--cached", "--no-renames", "--name-only", "-z", base)
        deleted = git(*diff, "--diff-filter=D", "--", env=env,
                      stdout=subprocess.PIPE).stdout
        materialized = git(*diff, "--diff-filter=d", "--", env=env,
                           stdout=subprocess.PIPE).stdout
        for name in deleted.split(b"\0"):
            if name:
                path = app / os.fsdecode(name)
                if not path.parent.resolve().is_relative_to(app):
                    raise ValueError(f"Deleted path points outside the worktree: {path}")
                path.unlink(missing_ok=True)
        if materialized:
            git("checkout-index", "--force", "-z", "--stdin", env=env, input=materialized)
    return None


def record_invalid_patch(verifier, config, error):
    print(error, flush=True)
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "upstream_whitelist_reward": 0,
        "apply_failed": 1,
        "reason": error,
        "f2p_passed": 0,
        "f2p_total": len(config["f2p_node_ids"]),
        "p2p_passed": 0,
        "p2p_total": len(config["p2p_node_ids"]),
        "additional_passed": 0,
        "additional_total": 0,
    }
    (verifier / "reward-details.json").write_text(json.dumps(detail) + "\n")
    (verifier / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')


def prepare(app, tests, artifacts, verifier):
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
        error = apply_candidate(git, app, base, candidate)
        if error is not None:
            record_invalid_patch(verifier, config, error)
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
