"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
from tempfile import TemporaryDirectory


def candidate_patch_error(result):
    """Recognize Git's patch/input diagnostics. Unknown Git failures remain errors."""
    diagnostics = [line for line in result.stderr.splitlines() if line and not line.startswith("warning:")]
    if not diagnostics:
        return False
    prefixes = (
        "error: patch failed: ", "error: corrupt patch at line ",
        "error: No valid patches in input", "error: unrecognized input",
        "error: invalid path ", "error: git diff header ",
        "error: patch fragment without header", "error: patch with only garbage",
        "error: cannot apply binary patch to ",
    )
    suffixes = (
        ": patch does not apply", ": does not exist in index", ": already exists in index",
        ": wrong type", ": does not match index",
    )
    return all(line.startswith(prefixes) or (line.startswith("error: ") and line.endswith(suffixes))
               for line in diagnostics)


def apply_candidate(git, base, candidate):
    with TemporaryDirectory() as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        check = git("apply", "--cached", "--check", "--whitespace=nowarn", "--", candidate,
                    env=env, check=False, stderr=subprocess.PIPE, text=True)
        if check.returncode:
            sys.stderr.write(check.stderr)
            if check.returncode in (1, 128) and candidate_patch_error(check):
                return False
            check.check_returncode()

        git("apply", "--cached", "--whitespace=nowarn", "--", candidate, env=env)
        paths = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                    env=env, capture_output=True).stdout
        if paths:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            # The Base index supplies paths that are absent from both the postimage
            # and the real index when a deletion is already staged.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)
    return True


def record_rejected_patch(logs, config, tests):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "upstream_whitelist_reward": 0,
        "apply_failed": 1,
        "errors": [],
        "missing_reports": [],
        "missing_required_cases": [],
    }
    for key, cases in (("f2p", config["f2p_node_ids"]), ("p2p", config["p2p_node_ids"]),
                       ("additional", qualification.get("required_additions", []))):
        detail[f"{key}_passed"] = 0
        detail[f"{key}_total"] = len(cases)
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
    try:
        size = candidate.stat().st_size
    except FileNotFoundError:
        size = 0
    if size and not apply_candidate(git, base, candidate):
        record_rejected_patch(logs, config, tests)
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
