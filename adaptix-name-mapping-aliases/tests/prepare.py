"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys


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
        preapplied = git("apply", "--reverse", "--check", "--", candidate,
                        check=False, capture_output=True).returncode == 0
        if not preapplied:
            args = ("--whitespace=nowarn", "--", candidate)
            result = git("apply", "--check", *args, check=False, capture_output=True,
                         env={**os.environ, "LC_ALL": "C"})
            if result.returncode:
                diagnostics = result.stderr.splitlines()
                rejected_hunk = result.returncode == 1 and any(
                    line.startswith(b"error: patch failed: ") for line in diagnostics
                )
                malformed = result.returncode == 128 and any(
                    line.startswith((b"error: corrupt patch at line ", b"error: No valid patches in input"))
                    for line in diagnostics
                )
                sys.stderr.buffer.write(result.stderr)
                # A mismatched hunk on a dirty image can be a verifier preimage error.
                if malformed or (
                    rejected_hunk and git("diff", "--quiet", base, "--", check=False).returncode == 0
                ):
                    logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
                    qualification = json.loads((tests / "qualification.json").read_bytes())
                    details = {
                        "verdict": "candidate_failed",
                        "eval_exit_code": 1,
                        "apply_failed": True,
                        "reason": "Submitted model.patch did not apply to the pinned Base",
                        "f2p_passed": 0,
                        "f2p_total": len(config["f2p_node_ids"]),
                        "p2p_passed": 0,
                        "p2p_total": len(config["p2p_node_ids"]),
                        "additional_passed": 0,
                        "additional_total": len(qualification.get("required_additions", [])),
                    }
                    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
                    (logs / "reward.json").write_text('{"reward": 0}\n')
                    return
                result.check_returncode()
            git("apply", *args)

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
    )
