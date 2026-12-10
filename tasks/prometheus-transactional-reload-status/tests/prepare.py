"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


_PATCH_REJECTION = re.compile(
    r"(?:patch failed: .+|.+: patch does not apply|.+: does not (?:exist in|match) index|"
    r".+: already exists in index|invalid path '.+'|corrupt patch at line \d+|"
    r"unrecognized input|No valid patches in input.*|"
    r"patch fragment without header at line \d+.*|"
    r"git apply: bad git-diff - .+|cannot apply binary patch to '.+'.*|"
    r".+: binary patch does not apply)"
)


def rejected_patch(stderr):
    errors = [line.removeprefix("error: ") for line in stderr.splitlines()
              if line.startswith(("error: ", "fatal: "))]
    return bool(errors) and all(_PATCH_REJECTION.fullmatch(error) for error in errors)


def apply_candidate(git, base, candidate):
    with TemporaryDirectory(prefix="reload-verifier-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        applied = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                      env=env, check=False, capture_output=True, text=True, errors="replace")
        if applied.returncode:
            sys.stderr.write(applied.stderr)
            if rejected_patch(applied.stderr):
                return False
            applied.check_returncode()

        changed = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                      env=env, capture_output=True).stdout
        if changed:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            # The Base index supplies deletion paths and the candidate tree supplies additions.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", f"--source={tree}", "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=changed)
        return True


def record_rejected_patch(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    details = {
        "eval_exit_code": 1, "verdict": "candidate_failed", "upstream_whitelist_reward": 0,
        "apply_failed": True, "reason": "Submitted patch does not apply to the fixed Base",
        "errors": [], "missing_reports": [], "missing_required_cases": [],
    }
    for prefix, group in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                          ("additional", "required_additions")):
        details[f"{prefix}_total"] = len(qualification.get(group, []))
        details[f"{prefix}_passed"] = 0
    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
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
    if candidate.is_file() and candidate.stat().st_size and not apply_candidate(git, base, candidate):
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
