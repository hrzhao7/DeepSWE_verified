"""Restore the published test patch's preimage in a disposable worktree."""

from fnmatch import fnmatchcase
import json
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tempfile


TRACKED_PIN = b"_min_llvmlite_version = (0, 47, 0)"
IMAGE_PIN = b"_min_llvmlite_version = (0, 46, 0)"
INVALID_PATCH_MESSAGES = (
    b"patch does not apply",
    b"does not exist in index",
    b"already exists in index",
    b"corrupt patch",
    b"unrecognized input",
    b"No valid patches in input",
    b"invalid path",
)


def apply_candidate(git, app, base, candidate, logs, config):
    # The image checkout and a preapplied submission can both differ from Base.
    # Validate the exact submission against a temporary index seeded from Base.
    with tempfile.TemporaryDirectory() as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        patch_args = ("--cached", "--whitespace=nowarn", "--", candidate)
        result = git("apply", "--check", *patch_args, env=env, check=False, capture_output=True)
        if result.returncode:
            sys.stderr.write(result.stderr.decode(errors="replace"))
            diagnostics = result.stderr.splitlines()
            patch_error = any(message in result.stderr for message in INVALID_PATCH_MESSAGES)
            unknown_fatal = any(
                line.startswith(b"fatal:")
                and not any(message in line for message in INVALID_PATCH_MESSAGES)
                for line in diagnostics
            )
            if not patch_error or unknown_fatal:
                result.check_returncode()
            (logs / "reward.json").write_text(json.dumps({"reward": 0}) + "\n")
            (logs / "reward-details.json").write_text(json.dumps({
                "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": True,
                "f2p_passed": 0, "f2p_total": len(config["f2p_node_ids"]),
                "p2p_passed": 0, "p2p_total": len(config["p2p_node_ids"]),
                "additional_passed": 0, "additional_total": 0,
            }) + "\n")
            return False

        git("apply", *patch_args, env=env)
        diff = ("diff", "--cached", "--name-only", "--no-renames", "-z")
        updated = git(*diff, "--diff-filter=d", base, env=env, capture_output=True).stdout
        deleted = git(*diff, "--diff-filter=D", base, env=env, capture_output=True).stdout
        init = app / "numba/__init__.py"
        keep_image_pin = False
        if b"numba/__init__.py" in updated.split(b"\0") and init.is_file() and not init.is_symlink():
            tracked = git("show", f"{base}:numba/__init__.py", capture_output=True).stdout
            keep_image_pin = tracked.count(TRACKED_PIN) == 1 and init.read_bytes() == tracked.replace(TRACKED_PIN, IMAGE_PIN)

        # Replay only paths changed by the submission, including paths already
        # present in the worktree. Clean-index validation also covers deletions.
        for raw_path in filter(None, deleted.split(b"\0")):
            path = app / os.fsdecode(raw_path)
            if not path.parent.resolve().is_relative_to(app):
                raise ValueError(f"Candidate deletion points outside the worktree: {path}")
            path.unlink(missing_ok=True)
        if updated:
            git("checkout-index", "--force", "-z", "--stdin", env=env, input=updated)
        if keep_image_pin and not init.is_symlink():
            applied = init.read_bytes()
            if applied.count(TRACKED_PIN) == 1 and IMAGE_PIN not in applied:
                init.write_bytes(applied.replace(TRACKED_PIN, IMAGE_PIN))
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
    if candidate.is_file() and candidate.stat().st_size:
        if not apply_candidate(git, app, base, candidate, logs, config):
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
