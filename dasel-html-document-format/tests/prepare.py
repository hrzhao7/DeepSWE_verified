"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


# These diagnostics from the fixed Git toolchain describe invalid patch input.
# Unexpected diagnostics (including I/O errors) must stop the verifier.
PATCH_REJECTION = re.compile(
    rb"error: (?:"
    rb"patch failed: .+|.+: patch does not apply|"
    rb".+: (?:does not exist|already exists) in index|"
    rb"No valid patches in input.*|corrupt patch at line [0-9]+|"
    rb"unrecognized input|patch fragment without header at line .+|"
    rb"invalid path '.+'|affected file '.+' is beyond a symbolic link"
    rb")"
)


def apply_candidate(git, base, candidate):
    patch = candidate.read_bytes()
    with TemporaryDirectory(prefix="dasel-verifier-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        apply = ("apply", "--cached", "--whitespace=nowarn", "-")
        check = git(*apply[:-1], "--check", "-", input=patch, env=env,
                    check=False, capture_output=True)
        if check.returncode:
            diagnostic = check.stderr.splitlines()
            if check.returncode == 1 and diagnostic and all(
                PATCH_REJECTION.fullmatch(line) for line in diagnostic
            ):
                return check.stderr.decode(errors="replace").strip()
            print(check.stderr.decode(errors="replace"), file=sys.stderr, end="")
            check.check_returncode()

        git(*apply, input=patch, env=env)
        tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
        paths = git("diff-tree", "--no-commit-id", "--no-renames", "--name-only",
                    "-r", "-z", base, tree, capture_output=True).stdout
        if paths:
            # Restore needs the Base index to recognize paths deleted from the
            # candidate tree, including deletions already staged in the real index.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", input=paths, env=env)
    return None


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
        rejection = apply_candidate(git, base, candidate)
        if rejection:
            return rejection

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
    tests = Path(os.environ.get("TESTS_DIR", "/tests")).resolve()
    rejection = prepare(
        Path(os.environ.get("APP_DIR", "/app")),
        tests,
        Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
    )
    if rejection:
        print(f"[verifier] Submitted model.patch does not apply to Base:\n{rejection}", file=sys.stderr)
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        qualification = json.loads((tests / "qualification.json").read_bytes())
        details = {
            "verdict": "candidate_failed",
            "eval_exit_code": 1,
            "upstream_whitelist_reward": 0,
            "apply_failed": True,
            "reason": rejection,
        }
        for short, group in (
            ("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"), ("additional", "required_additions")
        ):
            details[f"{short}_passed"] = 0
            details[f"{short}_total"] = len(qualification.get(group, []))
        (logs / "reward-details.json").write_text(json.dumps(details) + "\n")
        (logs / "reward.json").write_text('{"reward": 0}\n')
