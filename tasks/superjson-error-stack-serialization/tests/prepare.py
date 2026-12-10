"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


PATCH_REJECTION = re.compile(
    r"error: (No valid patches in input(?: .*)?|corrupt patch at line \d+|"
    r"patch failed: .+:\d+|"
    r".+: (patch does not apply|does not exist in index|already exists in index))"
)


def apply_candidate(git, base, patch):
    # Validate and compute the postimage independently of any image residue or
    # already-applied changes. Update only the paths touched by the patch.
    with TemporaryDirectory(prefix="superjson-base-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "-",
                     env=env, input=patch, check=False, capture_output=True)
        if result.stderr:
            sys.stderr.buffer.write(result.stderr)
        if result.returncode:
            diagnostics = result.stderr.decode(errors="replace").splitlines()
            if result.returncode in (1, 128) and diagnostics and all(
                PATCH_REJECTION.fullmatch(line) for line in diagnostics
            ):
                return False
            result.check_returncode()

        paths = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                    env=env, capture_output=True).stdout
        if paths:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            # Restore also needs the Base index to recognize deleted paths,
            # even if the real index already has the deletion staged.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)
    return True


def report_apply_failure(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    details = {
        "eval_exit_code": 1,
        "verdict": "candidate_failed",
        "apply_failed": 1,
        "tests_executed": False,
        "upstream_whitelist_reward": 0,
    }
    for group, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                       ("additional", "required_additions")):
        details[f"{group}_passed"] = 0
        details[f"{group}_total"] = len(qualification.get(key, []))
    (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
    (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')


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
    if patch and not apply_candidate(git, base, patch):
        print("[verifier] Candidate patch does not apply to the fixed Base", flush=True)
        report_apply_failure(tests, logs)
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
