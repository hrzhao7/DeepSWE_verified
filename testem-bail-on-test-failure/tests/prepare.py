"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
import tempfile


def is_invalid_patch(result):
    # Git also returns 1 for some tool failures. Classify only patch diagnostics.
    prefixes = (
        "error: patch failed: ", "error: corrupt patch at line ",
        "error: No valid patches in input", "error: invalid path '",
        "error: unrecognized input",
    )
    suffixes = (": patch does not apply", ": does not exist in index", ": already exists in index",
                ": wrong type", ": does not match index")
    lines = result.stderr.splitlines()
    return result.returncode in (1, 128) and bool(lines) and all(
        line.startswith(prefixes) or (line.startswith("error: ") and line.endswith(suffixes))
        for line in lines
    )


def apply_candidate(git, app, base, candidate):
    with tempfile.TemporaryDirectory(prefix="testem-index-") as temp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temp) / "index"), LC_ALL="C")
        git("read-tree", base, env=env)
        patch_args = ("apply", "--cached", "--whitespace=nowarn", "--", candidate)
        check = git(*patch_args[:2], "--check", *patch_args[2:], env=env,
                    check=False, capture_output=True, text=True)
        if check.returncode:
            print(check.stderr, end="", file=sys.stderr)
            if is_invalid_patch(check):
                return False
            check.check_returncode()

        git(*patch_args, env=env)
        changes = git("diff", "--cached", "--name-status", "--no-renames", "-z", base,
                      env=env, capture_output=True).stdout.split(b"\0")[:-1]
        modified, deleted = [], []
        for status, raw_path in zip(changes[::2], changes[1::2]):
            path = app / os.fsdecode(raw_path)
            if path.parent.resolve() != path.parent:
                raise ValueError(f"Candidate path has a symlink ancestor: {path}")
            if status == b"D":
                deleted.append(path)
            else:
                modified.append(raw_path)
        for path in deleted:
            path.unlink(missing_ok=True)
        if modified:
            git("checkout-index", "--force", "--stdin", "-z", env=env,
                input=b"\0".join(modified) + b"\0")
    return True


def reject_patch(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    detail = {
        "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": 1,
        "f2p_passed": 0, "f2p_total": len(qualification["fail_to_pass"]),
        "p2p_passed": 0, "p2p_total": len(qualification["pass_to_pass"]),
        "additional_passed": 0, "additional_total": len(qualification.get("required_additions", [])),
    }
    (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
    (logs / "reward.json").write_text('{\"reward\": 0}\n')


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
    if candidate.is_file() and candidate.stat().st_size and not apply_candidate(git, app, base, candidate):
        print("[verifier] Submitted patch does not apply to the fixed Base", file=sys.stderr)
        reject_patch(tests, logs)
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
