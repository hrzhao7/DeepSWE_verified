"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import tempfile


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
        patch = candidate.read_bytes()
    except FileNotFoundError:
        patch = b""
    if patch:
        with tempfile.TemporaryDirectory(prefix="sqlite-verifier-index-") as temp:
            env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "LC_ALL": "C"}
            git("read-tree", base, env=env)
            # Parse the submitted bytes separately so a malformed delta is a
            # candidate error and an unexpected Git failure remains visible.
            syntax = git("apply", "--numstat", "-", input=patch, env=env,
                         check=False, capture_output=True)
            if syntax.returncode:
                malformed = (b"error: No valid patches in input", b"error: corrupt patch")
                if not syntax.stderr.startswith(malformed):
                    print(syntax.stderr.decode(errors="replace"), flush=True)
                    syntax.check_returncode()
                reject_patch(logs, syntax.stderr)
                return
            applied = git("apply", "--cached", "--whitespace=nowarn", "-", input=patch,
                          env=env, check=False, stderr=subprocess.PIPE)
            if applied.returncode:
                lines = applied.stderr.splitlines()
                candidate_errors = (b": patch does not apply", b": does not exist in index",
                                    b": already exists in index", b": wrong type")
                if applied.returncode != 1 or not lines or not all(
                    line.startswith(b"error: patch failed:") or
                    (line.startswith(b"error: ") and line.endswith(candidate_errors))
                    for line in lines
                ):
                    print(applied.stderr.decode(errors="replace"), flush=True)
                    applied.check_returncode()
                reject_patch(logs, applied.stderr)
                return
            # Copy only paths changed by the validated patch, preserving the
            # pinned image's unrelated files and handling pre-applied content.
            changed = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                          env=env, capture_output=True).stdout
            if changed:
                tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
                git("read-tree", base, env=env)
                git("--literal-pathspecs", "restore", f"--source={tree}", "--worktree",
                    "--pathspec-from-file=-", "--pathspec-file-nul", input=changed, env=env)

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


def reject_patch(logs, stderr):
    message = stderr.decode(errors="replace").strip()
    print(f"[verifier] Submitted model.patch failed to apply to the fixed Base: {message}")
    (logs / "reward-details.json").write_text(json.dumps({
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": 1,
        "reason": message,
    }) + "\n")
    (logs / "reward.json").write_text('{"reward": 0}\n')


if __name__ == "__main__":
    prepare(
        Path(os.environ.get("APP_DIR", "/app")),
        Path(os.environ.get("TESTS_DIR", "/tests")).resolve(),
        Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
        Path(os.environ.get("VERIFIER_DIR", "/logs/verifier")).resolve(),
    )
