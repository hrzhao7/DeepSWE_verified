"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
import tempfile


# Git reports rejected hunks and malformed submission diffs on stderr. Unknown
# failures stay verifier errors, including failures reading or writing the index.
PATCH_REJECTION = re.compile(
    rb"error: (?:patch failed: .*|.*: patch does not apply|"
    rb"corrupt patch at line [0-9]+|No valid patches in input .*|"
    rb".*does not exist in index|.*already exists in index|"
    rb"invalid path .*|.*: wrong type|.*: does not match index|"
    rb"unrecognized input.*|patch with only garbage at line [0-9]+|"
    rb"git apply: bad git-diff - .*|cannot apply binary patch to .*|"
    rb"the patch applies to .* not to its contents|"
    rb"binary patch does not apply to .*|unable to find filename in patch at line [0-9]+)"
)


def apply_candidate(git, base, candidate):
    with tempfile.TemporaryDirectory(prefix="tomlkit-verifier-index-") as directory:
        env = {
            **os.environ,
            "GIT_INDEX_FILE": str(Path(directory) / "index"),
            "GIT_LITERAL_PATHSPECS": "1",
            "LC_ALL": "C",
        }
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn")
        validation = git(*args, "--check", "--", candidate, env=env,
                         check=False, stderr=subprocess.PIPE)
        if validation.returncode:
            sys.stderr.buffer.write(validation.stderr)
            diagnostics = validation.stderr.splitlines()
            if (validation.returncode in (1, 128) and diagnostics
                    and all(PATCH_REJECTION.fullmatch(line) for line in diagnostics)):
                return False
            validation.check_returncode()

        git(*args, "--", candidate, env=env)
        paths = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                    env=env, stdout=subprocess.PIPE).stdout
        if paths:
            tree = git("write-tree", env=env, stdout=subprocess.PIPE).stdout.decode().strip()
            # Use the temporary baseline index for deletions, even when a deletion
            # was already staged in the caller's real index.
            git("read-tree", base, env=env)
            git("restore", "--source", tree, "--worktree", "--ignore-skip-worktree-bits",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)
        return True


def reject_candidate(tests, logs):
    config = json.loads((tests / "config.json").read_bytes())
    logs.mkdir(parents=True, exist_ok=True)
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": 1,
        "upstream_whitelist_reward": 0,
        "f2p_passed": 0,
        "f2p_total": len(config["f2p_node_ids"]),
        "p2p_passed": 0,
        "p2p_total": len(config["p2p_node_ids"]),
        "additional_passed": 0,
        "additional_total": 0,
    }
    (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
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
    if candidate.is_file() and candidate.stat().st_size:
        if not apply_candidate(git, base, candidate):
            print("[verifier] submitted model.patch does not apply to the fixed base")
            reject_candidate(tests, logs)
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
