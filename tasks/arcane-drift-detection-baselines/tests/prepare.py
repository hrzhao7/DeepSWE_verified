"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


PATCH_INPUT_ERROR = re.compile(
    r"(?:patch failed: .+:[0-9]+|.+: (?:patch does not apply|does not exist in index|"
    r"already exists in index|wrong type)|corrupt patch at line [0-9]+|"
    r"No valid patches in input \(allow with .+\))"
)


def prepare(app, tests, artifacts, logs):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "--literal-pathspecs", "-c", f"safe.directory={app}", "-C", str(app), *map(str, args)],
            check=check,
            **kwargs,
        )

    def restore_preimage(name):
        relative = PurePosixPath(name)
        if relative.is_absolute() or not relative.parts or ".." in relative.parts:
            raise ValueError(f"Invalid worktree path: {name}")
        path = app / relative
        if not path.parent.resolve().is_relative_to(app):
            raise ValueError(f"Worktree path points outside the worktree: {name}")
        preimage = git("ls-tree", "-z", base, "--", name, capture_output=True).stdout
        if preimage:
            git("restore", "--source", base, "--worktree", "--", name)
        else:
            path.unlink(missing_ok=True)

    config = json.loads((tests / "config.json").read_bytes())
    base = git("rev-parse", "--verify", config["base_commit"] + "^{commit}",
               capture_output=True, text=True).stdout.strip()
    candidate = artifacts / "model.patch"
    if candidate.is_file() and candidate.stat().st_size:
        # Verify the submission against Base before consulting the image worktree.
        with TemporaryDirectory() as temporary:
            index_env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index"), "LC_ALL": "C"}
            git("read-tree", base, env=index_env)
            command = ("apply", "--whitespace=nowarn", "--", candidate)
            validation = git("apply", "--cached", *command[1:], env=index_env,
                             check=False, capture_output=True, text=True)
            if validation.returncode:
                sys.stderr.write(validation.stderr)
                diagnostics = validation.stderr.splitlines()
                if diagnostics and all(line.startswith("error: ") and PATCH_INPUT_ERROR.fullmatch(line[7:])
                                       for line in diagnostics):
                    (logs / "reward-details.json").write_text(json.dumps({
                        "verdict": "candidate_failed", "eval_exit_code": 1,
                        "apply_failed": True, "reason": validation.stderr.strip(),
                    }) + "\n")
                    (logs / "reward.json").write_text('{"reward": 0}\n')
                    return
                validation.check_returncode()

            preapplied = git("apply", "--reverse", "--check", "--", candidate,
                             check=False, capture_output=True).returncode == 0
            if not preapplied:
                if git("apply", "--check", *command[1:], check=False, capture_output=True).returncode:
                    changed = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                                  env=index_env, capture_output=True).stdout
                    for name in os.fsdecode(changed).split("\0"):
                        if name:
                            restore_preimage(name)
                git(*command)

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
        restore_preimage(name)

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
