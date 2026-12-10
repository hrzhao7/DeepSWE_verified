"""Validate the candidate against the fixed Base, then install verifier tests."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import tempfile


# A check failure can also come from Git or the filesystem. Only a patch
# syntax or applicability diagnostic is sufficient to issue a candidate score.
PATCH_ERROR = re.compile(
    r"^(?:error: )?(?:corrupt patch at line \d+|patch fragment without header.*|"
    r"No valid patches in input.*|unrecognized input.*|"
    r"patch failed: .+|.+: patch does not apply|.+: does not exist in index|"
    r".+: already exists in index|.+: wrong type|.+: does not match index|"
    r".+: does not exist in the index|.+: already exists in the index|"
    r"invalid path '.+'|.+: patch is beyond a symbolic link)$"
)


def apply_candidate(app, base, candidate, git):
    env = {**os.environ, "LC_ALL": "C"}
    with tempfile.TemporaryDirectory(prefix="tengo-candidate-") as scratch:
        env["GIT_INDEX_FILE"] = str(Path(scratch) / "index")
        git("read-tree", base, env=env)
        command = ("apply", "--cached", "--whitespace=nowarn")
        result = git(*command, "--check", "--", candidate, env=env, check=False,
                     capture_output=True, text=True, errors="replace")
        if result.returncode:
            messages = result.stderr.strip().splitlines()
            if result.returncode in (1, 128) and messages and all(
                    PATCH_ERROR.fullmatch(message) for message in messages):
                print(f"[verifier] Candidate patch does not apply to Base:\n{result.stderr}", flush=True)
                return False
            raise RuntimeError(f"Git could not validate candidate patch:\n{result.stderr}")

        git(*command, "--", candidate, env=env)
        changes = git("diff", "--cached", "--name-only", "--no-renames", "-z",
                      base, env=env, capture_output=True).stdout
        removed = git("diff", "--cached", "--name-only", "--no-renames",
                      "--diff-filter=D", "-z", base, env=env, capture_output=True).stdout
        deletions = set(removed.split(b"\0")) - {b""}
        paths = changes.split(b"\0")[:-1]
        for name in paths:
            path = app / os.fsdecode(name)
            if not path.parent.resolve().is_relative_to(app):
                raise RuntimeError(f"Candidate path points outside the worktree: {path}")

        for name in deletions:
            path = app / os.fsdecode(name)
            if path.parent.is_dir():
                path.unlink(missing_ok=True)

        updates = [name for name in paths if name not in deletions]
        for name in updates:
            path = app / os.fsdecode(name)
            if path.is_dir() and not path.is_symlink():
                path.rmdir()  # Preserve unrelated files in an obstructing directory.
        if updates:
            git("checkout-index", "--force", "--stdin", "-z", env=env,
                input=b"\0".join(updates) + b"\0")
    return True


def record_apply_failure(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": True,
        "errors": [],
        "missing_required_cases": [],
        "missing_reports": [],
    }
    for group, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                       ("additional", "required_additions")):
        detail[f"{group}_passed"] = 0
        detail[f"{group}_total"] = len(qualification.get(key, []))
    logs.mkdir(parents=True, exist_ok=True)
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
    try:
        has_candidate = candidate.stat().st_size > 0
    except FileNotFoundError:
        has_candidate = False
    if has_candidate and not apply_candidate(app, base, candidate, git):
        record_apply_failure(tests, logs)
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
