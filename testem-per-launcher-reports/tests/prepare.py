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
    rb'error: (?:No valid patches in input \(allow with "--allow-empty"\)'
    rb"|corrupt patch at line \d+|patch fragment without header at line \d+:.*"
    rb"|patch failed: .+:\d+|.+: (?:patch does not apply|does not exist in index"
    rb"|already exists in index)|invalid path '.+')"
)


def apply_candidate(git, base, patch):
    """Validate against Base and install the candidate's paths without changing the real index."""
    with TemporaryDirectory(prefix="testem-verifier-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        apply = ("apply", "--cached", "--whitespace=nowarn")
        checked = git(*apply, "--check", "-", input=patch, env=env,
                      check=False, capture_output=True)
        if checked.returncode:
            sys.stderr.buffer.write(checked.stderr)
            diagnostics = checked.stderr.splitlines()
            # Git shares exit codes between patch rejection and repository errors.
            if (checked.returncode in (1, 128) and diagnostics
                    and all(PATCH_INPUT_ERROR.fullmatch(line) for line in diagnostics)):
                return False
            checked.check_returncode()

        git(*apply, "-", input=patch, env=env)
        tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
        paths = git("diff-tree", "--no-commit-id", "--no-renames", "--name-only",
                    "-r", "-z", base, tree, capture_output=True).stdout
        if paths:
            # Restore needs the Base index to recognize a path removed by the patch.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", input=paths, env=env)
    return True


def record_rejection(tests, logs):
    print("[verifier] Submitted model.patch does not apply to Base", file=sys.stderr)
    qualification = json.loads((tests / "qualification.json").read_bytes())
    details = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "upstream_whitelist_reward": 0,
        "apply_failed": True,
        "tests_executed": False,
    }
    for short, group in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                         ("additional", "required_additions")):
        details[f"{short}_total"] = len(qualification.get(group, []))
        details[f"{short}_passed"] = 0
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
        candidate.lstat()
    except FileNotFoundError:
        patch = b""
    else:
        patch = candidate.read_bytes()
    if patch and not apply_candidate(git, base, patch):
        record_rejection(tests, logs)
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
