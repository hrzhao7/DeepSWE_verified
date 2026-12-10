"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import tempfile


# Git reports both input rejections and repository failures via nonzero status.
# Match known input diagnostics, leaving unrecognized failures to the runner.
PATCH_REJECTION = re.compile(
    rb"error: (?:patch failed: .*|.*: (?:patch does not apply|does not exist in index|"
    rb"already exists in index)|No valid patches in input .*|corrupt patch at line \d+)"
)


def apply_candidate(git, base, payload):
    """Check against the fixed Git tree and write only the resulting candidate paths."""
    with tempfile.TemporaryDirectory() as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}

        def indexed_git(*args, **kwargs):
            return git("--literal-pathspecs", *args, env=env, **kwargs)

        indexed_git("read-tree", base)
        process = indexed_git("apply", "--cached", "--whitespace=nowarn", "-",
                              input=payload, capture_output=True, check=False)
        if process.returncode:
            lines = process.stderr.splitlines()
            diagnostic = process.stderr.decode(errors="replace").strip()
            if lines and all(PATCH_REJECTION.fullmatch(line) for line in lines):
                return diagnostic
            raise RuntimeError(f"Git apply failed ({process.returncode}): {diagnostic}")

        paths = indexed_git("diff", "--cached", "--no-renames", "--name-only", "-z", base,
                            capture_output=True).stdout
        if paths:
            result = indexed_git("write-tree", capture_output=True, text=True).stdout.strip()
            # Restore against the Base index so deleted paths are still known,
            # even when the real index already records their deletion.
            indexed_git("read-tree", base)
            indexed_git("restore", "--source", result, "--worktree",
                        "--pathspec-from-file=-", "--pathspec-file-nul", input=paths)
    return None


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
        payload = candidate.read_bytes()
    except FileNotFoundError:
        payload = b""
    if payload:
        rejection = apply_candidate(git, base, payload)
        if rejection is not None:
            print(f"[verifier] Submitted model.patch rejected against Base:\n{rejection}", flush=True)
            qualification = json.loads((tests / "qualification.json").read_bytes())
            details = {
                "verdict": "candidate_failed",
                "eval_exit_code": 1,
                "upstream_whitelist_reward": 0,
                "apply_failed": 1,
                "f2p_passed": 0,
                "f2p_total": len(qualification["fail_to_pass"]),
                "p2p_passed": 0,
                "p2p_total": len(qualification["pass_to_pass"]),
                "additional_passed": 0,
                "additional_total": len(qualification.get("required_additions", [])),
            }
            (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
            (logs / "reward.json").write_text('{"reward": 0}\n')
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
