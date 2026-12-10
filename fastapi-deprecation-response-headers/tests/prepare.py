"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


PATCH_REJECTION = re.compile(
    rb"error: (?:patch failed: .*|.*: (?:patch does not apply|does not exist in index|"
    rb"already exists in index|wrong type of file)|corrupt patch at line \d+|"
    rb"No valid patches in input .*|unrecognized input|invalid path .*)"
)


def apply_candidate(app, git, base, candidate):
    # Validate against the fixed Base, independently of the index and files
    # left in the verifier image. Keep unrelated worktree paths as supplied.
    with TemporaryDirectory() as temp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temp) / "index"), LC_ALL="C")
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, stderr=subprocess.PIPE)
        if result.returncode:
            sys.stderr.buffer.write(result.stderr)
            diagnostics = result.stderr.splitlines()
            if (result.returncode in (1, 128) and diagnostics
                    and all(PATCH_REJECTION.fullmatch(line) for line in diagnostics)):
                return False
            result.check_returncode()

        def paths(change_filter):
            listing = git("diff", "--cached", "--no-renames", f"--diff-filter={change_filter}",
                          "--name-only", "-z", base, "--", env=env,
                          stdout=subprocess.PIPE).stdout
            return os.fsdecode(listing).split("\0")[:-1]

        changed = paths("d")
        if changed:
            git("--literal-pathspecs", "restore", "--worktree", "--", *changed, env=env)
        for name in paths("D"):
            path = app / name
            if not path.parent.resolve().is_relative_to(app):
                raise ValueError(f"Candidate deletion points outside the worktree: {name}")
            path.unlink(missing_ok=True)
    return True


def record_candidate_rejection(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    counts = {}
    for label, group in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                         ("additional", "required_additions")):
        counts[f"{label}_passed"] = 0
        counts[f"{label}_total"] = len(qualification.get(group, []))
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": 1,
        "upstream_whitelist_reward": 0,
        "errors": [],
        "missing_reports": [],
        "missing_required_cases": [],
        **counts,
    }
    (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
    (logs / "reward.json").write_text('{"reward": 0}\n')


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
        if not apply_candidate(app, git, base, candidate):
            record_candidate_rejection(tests, logs)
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
