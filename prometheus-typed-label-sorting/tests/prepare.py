"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import tempfile


# Git uses overlapping exit codes for patch rejection and repository errors.
# Only recognize diagnostics for invalid patch content or a mismatching preimage.
PATCH_REJECTION = (
    "error: No valid patches in input",
    "error: corrupt patch at line ",
    "error: patch fragment without header at line ",
    "error: unrecognized input",
    "error: patch failed: ",
    "error: invalid path ",
)
PREIMAGE_REJECTION = ("patch does not apply", "does not exist in index", "already exists in index")


def apply_candidate(git, base, patch):
    with tempfile.TemporaryDirectory(prefix="deepswe-index-") as scratch:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"), LC_ALL="C")
        git("read-tree", base, env=env)
        apply = ("apply", "--cached", "--whitespace=nowarn")
        result = git(*apply, "--check", "-", env=env, input=patch, check=False, capture_output=True)
        if result.returncode:
            diagnostics = result.stderr.decode(errors="replace").strip().splitlines()
            if not diagnostics or not all(
                line.startswith(PATCH_REJECTION)
                or (line.startswith("error: ") and line.endswith(PREIMAGE_REJECTION))
                for line in diagnostics
            ):
                print(result.stderr.decode(errors="replace").strip(), flush=True)
                result.check_returncode()
            print("[verifier] Candidate patch rejected against fixed Base", flush=True)
            print(result.stderr.decode(errors="replace").strip(), flush=True)
            return False

        git(*apply, "-", env=env, input=patch)
        tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
        paths = git("diff-tree", "--no-commit-id", "--no-renames", "--name-only", "-r", "-z",
                    base, tree, capture_output=True).stdout
        if paths:
            # Restore must see Base entries for paths deleted by the candidate,
            # including deletions already staged in the real index.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)
    return True


def reject_candidate(tests, logs):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    detail = {
        "verdict": "candidate_failed",
        "eval_exit_code": 1,
        "apply_failed": True,
        "upstream_whitelist_reward": 0,
        "missing_reports": [],
        "missing_required_cases": [],
        "errors": [],
        "unscored_failures": [],
    }
    for label, group in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"),
                         ("additional", "required_additions")):
        detail[f"{label}_passed"] = 0
        detail[f"{label}_total"] = len(qualification[group])
    (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
    (logs / "reward.json").write_text(json.dumps({"reward": 0}) + "\n")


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
    if candidate.exists():
        patch = candidate.read_bytes()
        if patch and not apply_candidate(git, base, patch):
            reject_candidate(tests, Path(os.environ.get("VERIFIER_DIR", "/logs/verifier")))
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
    )
