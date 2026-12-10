"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import tempfile


def rejected_patch(stderr):
    # In a fresh index, these diagnostics describe bad patch syntax or a
    # mismatch with the fixed base. Preserve other Git errors as evaluation errors.
    candidate_diagnostic = re.compile(
        r"error: (?:patch failed: .*|.*: patch does not apply|"
        r".*: (?:does not exist|already exists) in index|invalid path '.*'|"
        r"corrupt patch at line \d+|No valid patches in input.*)"
    )
    lines = stderr.splitlines()
    return bool(lines) and all(candidate_diagnostic.fullmatch(line) for line in lines)


def install_candidate(app, git, base, patch, logs):
    with tempfile.TemporaryDirectory(prefix="link-style-index-") as tmp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(tmp) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--",
                     input=patch, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                     check=False, env=env)
        if result.returncode:
            diagnostic = result.stderr.decode(errors="replace")
            if result.returncode not in (1, 128) or not rejected_patch(diagnostic):
                raise RuntimeError(f"Git could not validate model.patch: {diagnostic.strip()}")
            print(f"[verifier] model.patch cannot apply to {base}: {diagnostic.strip()}")
            (logs / "reward-details.json").write_text(json.dumps({
                "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": True,
            }) + "\n")
            (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')
            return False

        # Materialize only candidate paths from the validated index. An already
        # applied patch and a stale copy of a touched file get the same content.
        changed = git("diff", "--cached", "--name-status", "--no-renames", "-z", base,
                      capture_output=True, env=env).stdout.split(b"\0")
        paths = []
        for status, name in zip(changed[0::2], changed[1::2]):
            if status == b"D":
                (app / os.fsdecode(name)).unlink(missing_ok=True)
            else:
                paths.append(name)
        if paths:
            git("checkout-index", "--force", "--stdin", "-z",
                input=b"\0".join(paths) + b"\0", env=env)
    return True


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
    if patch and not install_candidate(app, git, base, patch, logs):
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
