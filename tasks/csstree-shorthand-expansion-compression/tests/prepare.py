"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
from tempfile import TemporaryDirectory


def rejected_patch(result):
    # Keep unexpected Git failures on the evaluation-error path. Git can use
    # the same exit code for an inapplicable patch and an index/object error.
    messages = result.stderr.splitlines()
    return bool(messages) and all(
        line.startswith(("error: patch failed: ", "error: corrupt patch at line ",
                         "error: unrecognized input", "error: No valid patches in input",
                         "error: invalid path "))
        or (line.startswith("error: ") and line.endswith(
            (": patch does not apply", ": already exists in index", ": does not exist in index",
             ": wrong type", ": does not match index")))
        for line in messages
    )


def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "-c", f"safe.directory={app}", "-C", str(app), *map(str, args)],
            check=check,
            env={**kwargs.pop("env", os.environ), "LC_ALL": "C"},
            **kwargs,
        )

    def worktree_path(name):
        relative = PurePosixPath(name)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError(f"Invalid verifier path: {name}")
        path = app / relative
        if not path.parent.resolve().is_relative_to(app):
            raise ValueError(f"Path points outside the worktree: {name}")
        return path

    config = json.loads((tests / "config.json").read_bytes())
    base = git("rev-parse", "--verify", config["base_commit"] + "^{commit}",
               capture_output=True, text=True).stdout.strip()
    candidate = artifacts / "model.patch"
    if candidate.exists() and candidate.stat().st_size:
        git("ls-files", "--stage", stdout=subprocess.DEVNULL)
        with TemporaryDirectory(prefix="csstree-base-index-") as temporary:
            clean = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index")}
            git("read-tree", base, env=clean)
            validation = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                             env=clean, check=False, capture_output=True, text=True)
            if validation.returncode:
                if not rejected_patch(validation):
                    validation.check_returncode()
                print(validation.stderr, end="", flush=True)
                detail = {"verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": 1}
                (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
                (logs / "reward.json").write_text(json.dumps({"reward": 0, "apply_failed": 1}) + "\n")
                return
            changed = git("diff", "--cached", "--name-status", "--no-renames", "-z", base,
                          env=clean, capture_output=True).stdout.split(b"\0")

        preapplied = git("apply", "--reverse", "--check", "--", candidate,
                        check=False, capture_output=True).returncode == 0
        if not preapplied:
            for status, raw_name in zip(changed[::2], changed[1::2]):
                name = os.fsdecode(raw_name)
                path = worktree_path(name)
                if status == b"A":
                    if path.is_file() or path.is_symlink():
                        path.unlink()
                else:
                    git("restore", "--source", base, "--worktree", "--", name)
            git("apply", "--whitespace=nowarn", "--", candidate)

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
        path = worktree_path(name)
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
