"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
import subprocess
import sys
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory


PATCH_ERRORS = re.compile(
    r"^error: (?:patch failed: |.+: patch does not apply$|"
    r".+: (?:does not exist|already exists) in index$|"
    r"corrupt patch at line |No valid patches in input|"
    r"unrecognized input|patch fragment without header|"
    r"invalid path |git apply: bad git-diff|"
    r"patch with only garbage |.+: wrong type$|"
    r"cannot apply binary patch to |the patch applies to )"
)


class CandidatePatchError(Exception):
    pass


def apply_candidate(git, app, base, candidate):
    # Validate against the fixed commit, independently of the image worktree.
    with TemporaryDirectory() as scratch:
        index_env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index"),
                     "LC_ALL": "C"}
        git("read-tree", base, env=index_env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     check=False, capture_output=True, text=True, errors="replace", env=index_env)
        if result.returncode:
            sys.stderr.write(result.stderr)
            # Git also returns nonzero for index/object/OS failures. Only
            # recognizable patch-input diagnostics are candidate failures.
            diagnostics = [line for line in result.stderr.splitlines()
                           if line.startswith(("error:", "fatal:"))]
            if diagnostics and all(PATCH_ERRORS.match(line) for line in diagnostics):
                raise CandidatePatchError("model.patch does not apply to the fixed base")
            result.check_returncode()

        changes = git("diff", "--cached", "--name-status", "--no-renames",
                      "--no-ext-diff", "-z", base, env=index_env,
                      capture_output=True).stdout.split(b"\0")
        changes = zip(changes[0:-1:2], changes[1:-1:2])

    # Replay only candidate paths from their preimages. This also handles a
    # patch already applied by the agent without trusting worktree postimages.
    restore = []
    for status, raw_name in changes:
        name = os.fsdecode(raw_name)
        if status == b"A":
            path = app / name
            if not path.parent.resolve().is_relative_to(app):
                raise ValueError(f"Candidate path points outside the worktree: {name}")
            if path.is_symlink() or not path.is_dir():
                try:
                    path.unlink(missing_ok=True)
                except NotADirectoryError:
                    pass
        else:
            restore.append(name)
    if restore:
        git("--literal-pathspecs", "restore", "--source", base, "--worktree", "--", *restore)
    git("apply", "--whitespace=nowarn", "--", candidate)


def record_invalid_patch(tests, logs, reason):
    logs.mkdir(parents=True, exist_ok=True)
    qualification = json.loads((tests / "qualification.json").read_bytes())
    details = {
        "eval_exit_code": 1, "verdict": "candidate_failed", "apply_failed": True,
        "reason": str(reason), "upstream_whitelist_reward": 0,
    }
    for group, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                       ("additional", "required_additions")):
        details[f"{group}_passed"] = 0
        details[f"{group}_total"] = len(qualification.get(key, []))
    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
    (logs / "reward.json").write_text('{"reward": 0}\n')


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
    try:
        has_patch = candidate.stat().st_size > 0
    except FileNotFoundError:
        has_patch = False
    if has_patch:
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
    tests = Path(os.environ.get("TESTS_DIR", "/tests")).resolve()
    try:
        prepare(
            Path(os.environ.get("APP_DIR", "/app")),
            tests,
            Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
        )
    except CandidatePatchError as error:
        record_invalid_patch(
            tests, Path(os.environ.get("VERIFIER_DIR", "/logs/verifier")), error,
        )
