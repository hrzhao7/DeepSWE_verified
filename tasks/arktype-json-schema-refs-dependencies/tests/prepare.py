"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import re
import subprocess
from tempfile import TemporaryDirectory


PATCH_REJECTION = re.compile(
    r"error: (?:patch failed: .+|.+: patch does not apply|.+: does not exist in index"
    r"|.+: already exists in index|corrupt patch at line \d+"
    r"|No valid patches in input \(allow with \"--allow-empty\"\)"
    r"|invalid path '.+')"
)


def record_rejection(tests, logs, message):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    groups = {
        "f2p": "fail_to_pass",
        "p2p": "pass_to_pass",
        "additional": "required_additions",
    }
    details = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": 1,
        "patch_rejection": message,
    }
    for name, group in groups.items():
        details[f"{name}_passed"] = 0
        details[f"{name}_total"] = len(qualification.get(group, []))
    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
    (logs / "reward.json").write_text('{"reward": 0}\n')


def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, env=None, **kwargs):
        return subprocess.run(
            ["git", "-c", f"safe.directory={app}", "-C", str(app), *map(str, args)],
            check=check,
            env={**os.environ, "LC_ALL": "C", **(env or {})},
            **kwargs,
        )

    def worktree_path(name):
        relative = PurePosixPath(name)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError(f"Invalid worktree path: {name}")
        path = app / relative
        if not path.parent.resolve().is_relative_to(app):
            raise ValueError(f"Path points outside the worktree: {name}")
        return path

    config = json.loads((tests / "config.json").read_bytes())
    base = git("rev-parse", "--verify", config["base_commit"] + "^{commit}",
               capture_output=True, text=True).stdout.strip()
    candidate = artifacts / "model.patch"
    if candidate.is_file() and candidate.stat().st_size:
        with TemporaryDirectory(prefix="verifier-index-") as temporary:
            clean_index = {"GIT_INDEX_FILE": str(Path(temporary) / "index")}
            git("read-tree", base, env=clean_index)
            check = git("apply", "--cached", "--check", "--whitespace=nowarn", "--", candidate,
                        env=clean_index, check=False, capture_output=True, text=True)
            if check.returncode:
                message = check.stderr.strip()
                print(message, flush=True)
                if message and all(PATCH_REJECTION.fullmatch(line) for line in message.splitlines()):
                    record_rejection(tests, logs, message)
                    return
                check.check_returncode()

            preapplied = git("apply", "--reverse", "--check", "--", candidate,
                             check=False, capture_output=True).returncode == 0
            if not preapplied:
                forward = git("apply", "--check", "--whitespace=nowarn", "--", candidate,
                              check=False, capture_output=True)
                if forward.returncode:
                    git("apply", "--cached", "--whitespace=nowarn", "--", candidate, env=clean_index)
                    changed = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                                  env=clean_index, capture_output=True, text=True).stdout
                    for name in filter(None, changed.split("\0")):
                        path = worktree_path(name)
                        if git("ls-tree", "-z", base, "--", name, capture_output=True).stdout:
                            git("restore", "--source", base, "--worktree", "--", name)
                        else:
                            path.unlink(missing_ok=True)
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
