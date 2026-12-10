"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
import re
from fnmatch import fnmatchcase
import subprocess
import sys
import tempfile


# Git uses the same exit status for invalid patches and some I/O errors.
# Only report a candidate failure for recognized patch diagnostics.
PATCH_REJECTION = re.compile(
    r"error: (?:"
    r"patch failed: .+|.+: patch does not apply|.+: does not exist in index"
    r"|.+: already exists in index|.+: wrong type|.+: .* mode does not match"
    r"|corrupt patch at line \d+|No valid patches in input.*"
    r"|patch fragment without header at line .+|unrecognized input"
    r"|invalid path .+|git diff header lacks filename information.*"
    r")"
)


def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "--literal-pathspecs", "-c", f"safe.directory={app}", "-C", str(app), *map(str, args)],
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
        with tempfile.TemporaryDirectory(prefix="pebble-verifier-") as scratch:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index"), "LC_ALL": "C"}
            git("read-tree", base, env=env)
            applied = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                          env=env, check=False, capture_output=True)
            if applied.returncode:
                sys.stderr.buffer.write(applied.stderr)
                diagnostics = applied.stderr.decode(errors="replace").splitlines()
                if applied.returncode != 1 or not diagnostics or not all(
                    PATCH_REJECTION.fullmatch(line) for line in diagnostics
                ):
                    applied.check_returncode()
                (logs / "reward-details.json").write_text(json.dumps({
                    "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": 1,
                    "f2p_passed": 0, "f2p_total": len(config["f2p_node_ids"]),
                    "p2p_passed": 0, "p2p_total": len(config["p2p_node_ids"]),
                    "additional_passed": 0, "additional_total": 0,
                }) + "\n")
                (logs / "reward.json").write_text('{"reward": 0}\n')
                return

            # Materialize only the changes validated against Base, regardless
            # of whether /app already contains candidate or image residue.
            paths = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                        env=env, capture_output=True).stdout
            if paths:
                postimage = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
                git("read-tree", base, env=env)
                git("restore", "--worktree", "--source", postimage, "--pathspec-from-file=-",
                    "--pathspec-file-nul", env=env, input=paths)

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
