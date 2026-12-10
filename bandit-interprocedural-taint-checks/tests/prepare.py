"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
from tempfile import TemporaryDirectory


# Only deterministic input diagnostics from a check against the fixed Base
# can turn a prepare failure into a candidate score.
PATCH_INPUT_ERROR = re.compile(
    r"error: (?:patch failed: .+|.+: patch does not apply|.+: does not exist in index"
    r"|.+: already exists in index|No valid patches in input.*|corrupt patch at line \d+"
    r"|unrecognized input|invalid path '.+')"
)


def check_candidate(git, candidate, base):
    with TemporaryDirectory(prefix="bandit-base-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--check", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, capture_output=True, text=True, errors="replace")
    if result.returncode == 0:
        return None
    lines = result.stderr.splitlines()
    if result.returncode in (1, 128) and lines and all(PATCH_INPUT_ERROR.fullmatch(line) for line in lines):
        return result.stderr.strip()
    raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)


def record_invalid_candidate(tests, logs, reason):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": 1,
        "patch_error": reason,
        "errors": [],
    }
    for label, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                       ("additional", "required_additions")):
        detail[f"{label}_passed"] = 0
        detail[f"{label}_total"] = len(qualification.get(key, []))
    (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
    (logs / "reward.json").write_text(json.dumps({"reward": 0, "apply_failed": 1}) + "\n")
    print(f"[verifier] Submitted model.patch does not apply to the fixed Base:\n{reason}")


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
        reason = check_candidate(git, candidate, base)
        if reason is not None:
            record_invalid_candidate(tests, logs, reason)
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
