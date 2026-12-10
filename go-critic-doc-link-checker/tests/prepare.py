"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


class CandidatePatchError(Exception):
    """The submitted diff has no valid application to the task baseline."""


def worktree_path(app, name):
    relative = PurePosixPath(name)
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"Invalid worktree path: {name}")
    path = app / relative
    if not path.parent.resolve().is_relative_to(app):
        raise ValueError(f"Path points outside the worktree: {name}")
    return path


def apply_candidate(git, app, base, candidate):
    # A reverse check only proves that the postimage is in the worktree.
    # Validate the preimage against the fixed baseline, independently of it.
    with TemporaryDirectory(prefix="doclink-index-") as directory:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / "index"), LC_ALL="C")
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn", "--", candidate)
        result = git(*args[:2], "--check", *args[2:], env=env, check=False,
                     capture_output=True, text=True)
        if result.returncode:
            reason = result.stderr.strip()
            if re.match(r"^error: (?:patch failed:|[^\n]+: (?:does not exist|already exists) in index|"
                        r"corrupt patch at line |unrecognized input|No valid patches in input|"
                        r"patch fragment without header|invalid path |git apply: bad git-diff)", reason):
                raise CandidatePatchError(reason)
            result.check_returncode()
        if git("apply", "--reverse", "--check", "--", candidate, check=False,
               capture_output=True).returncode == 0:
            return
        # Materialize just the changed paths from the verified index. Image
        # changes outside the submitted patch are left in place.
        git(*args, env=env)
        diff = ("diff", "--cached", "--name-only", "--no-renames", "-z", base)
        deleted = git(*diff, "--diff-filter=D", env=env, capture_output=True).stdout
        for name in deleted.split(b"\0"):
            if name:
                worktree_path(app, os.fsdecode(name)).unlink(missing_ok=True)
        updated = git(*diff, "--diff-filter=ACMT", env=env, capture_output=True).stdout
        if updated:
            for name in updated.rstrip(b"\0").split(b"\0"):
                worktree_path(app, os.fsdecode(name))
            git("checkout-index", "--force", "--stdin", "-z", input=updated, env=env)


def prepare(app, tests, artifacts):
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
        apply_candidate(git, app, base, candidate)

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
    tests = Path(os.environ.get("TESTS_DIR", "/tests")).resolve()
    try:
        prepare(
            Path(os.environ.get("APP_DIR", "/app")),
            tests,
            Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
        )
    except CandidatePatchError as error:
        print(f"[verifier] Submitted patch does not apply to the fixed Base: {error}", file=sys.stderr)
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        qualification = json.loads((tests / "qualification.json").read_bytes())
        details = {
            "verdict": "candidate_failed",
            "eval_exit_code": 1,
            "apply_failed": 1,
            "upstream_whitelist_reward": 0,
            "errors": [],
        }
        for group, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                           ("additional", "required_additions")):
            details[f"{group}_total"] = len(qualification[key])
            details[f"{group}_passed"] = 0
        (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
        (logs / "reward.json").write_text('{"reward": 0}\n')
