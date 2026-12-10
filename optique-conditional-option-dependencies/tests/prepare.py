"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


PATCH_REJECTION = re.compile(
    r'error: (?:patch failed: .+|.+: (?:patch does not apply|does not exist in index|'
    r'already exists in index|wrong type|does not match index)|'
    r'corrupt patch at line \d+|patch fragment without header at line .+|'
    r'No valid patches in input.*|unrecognized input|invalid path .+)'
)


def apply_candidate(git, base, candidate):
    with TemporaryDirectory(prefix="optique-patch-") as temporary:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn")
        check = git(*args, "--check", "--", candidate, env=env,
                    check=False, stderr=subprocess.PIPE, text=True, errors="replace")
        if check.returncode:
            sys.stderr.write(check.stderr)
            diagnostics = check.stderr.splitlines()
            if check.returncode in (1, 128) and diagnostics and all(
                PATCH_REJECTION.fullmatch(line) for line in diagnostics
            ):
                return False
            check.check_returncode()
        git(*args, "--", candidate, env=env)
        paths = git("diff", "--cached", "--no-renames", "--name-only", "-z", base,
                    env=env, capture_output=True).stdout
        if paths:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--worktree", "--source", tree,
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)
        return True


def record_rejected_patch(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    details = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": 1,
        "upstream_whitelist_reward": 0,
        "errors": [],
    }
    for name, group in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                        ("additional", "required_additions")):
        details[f"{name}_passed"] = 0
        details[f"{name}_total"] = len(qualification.get(group, []))
    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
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
        candidate_size = candidate.stat().st_size
    except FileNotFoundError:
        candidate_size = 0
    if candidate_size and not apply_candidate(git, base, candidate):
        record_rejected_patch(tests, logs)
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
