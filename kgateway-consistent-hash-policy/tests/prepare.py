"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
from tempfile import TemporaryDirectory


# Git reports both patch syntax failures and platform failures with exit 128.
# Only explicit input diagnostics qualify as a rejected submission.
PATCH_ERROR = re.compile(
    r"error: (?:patch failed: .+|.+: patch does not apply|"
    r".+: (?:already exists|does not exist) in index|"
    r"(?:invalid path|corrupt patch at line|patch fragment without header|"
    r"unrecognized input|No valid patches in input).*)"
)


def apply_candidate(git, base, candidate):
    with TemporaryDirectory(prefix="kgateway-patch-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, stderr=subprocess.PIPE, text=True)
        if result.returncode:
            diagnostics = result.stderr.splitlines()
            errors = [line for line in diagnostics if not line.startswith("warning: ")]
            if result.returncode in (1, 128) and errors and all(PATCH_ERROR.fullmatch(line) for line in errors):
                return result.stderr.strip()
            raise subprocess.CalledProcessError(result.returncode, result.args, stderr=result.stderr)

        paths = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                    env=env, capture_output=True).stdout
        if paths:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", input=paths, env=env)
    return None


def record_rejection(tests, logs, reason):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    print(f"[verifier] submitted model.patch failed to apply to Base:\n{reason}", flush=True)
    details = {"verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": True, "message": reason}
    for prefix, name in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"), ("additional", "required_additions")):
        details[f"{prefix}_passed"] = 0
        details[f"{prefix}_total"] = len(qualification.get(name, []))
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
    try:
        has_patch = candidate.stat().st_size > 0
    except FileNotFoundError:
        has_patch = False
    if has_patch:
        rejection = apply_candidate(git, base, candidate)
        if rejection:
            record_rejection(tests, logs, rejection)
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
