"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory


def check_on_base(git, base, candidate):
    with TemporaryDirectory(prefix="anko-patch-check-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        return git("apply", "--cached", "--check", "--whitespace=nowarn", "--", candidate,
                   env=env, check=False, capture_output=True, text=True)


def candidate_rejection(result):
    lines = result.stderr.strip().splitlines()
    expected = (
        r"error: patch failed: .+:[0-9]+",
        r"error: .+: (patch does not apply|does not exist in index|already exists in index)",
        r"error: (corrupt patch at line [0-9]+|No valid patches in input .+)",
    )
    return result.returncode in (1, 128) and bool(lines) and all(
        any(re.fullmatch(pattern, line) for pattern in expected) for line in lines
    )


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
        # A matching postimage is evidence of preapplication only after the
        # submitted patch has been checked against the registered base.
        base_check = check_on_base(git, base, candidate)
        if base_check.returncode:
            sys.stderr.write(base_check.stderr)
            if not candidate_rejection(base_check):
                base_check.check_returncode()
            qualification = json.loads((tests / "qualification.json").read_bytes())
            detail = {
                "verdict": "candidate_failed",
                "eval_exit_code": 1,
                "apply_failed": True,
                "reason": "Submitted patch cannot apply to the registered base",
            }
            for label, group in (
                ("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                ("additional", "required_additions"),
            ):
                detail[f"{label}_total"] = len(qualification[group])
                detail[f"{label}_passed"] = 0
            (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
            (logs / "reward.json").write_text('{"reward": 0}\n')
            return

        preapplied = git("apply", "--reverse", "--check", "--", candidate,
                        check=False, capture_output=True).returncode == 0
        if not preapplied:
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
