"""Apply the candidate against the fixed Base and install the published tests."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
from tempfile import TemporaryDirectory


class InvalidCandidatePatch(Exception):
    """Git rejected the submitted patch against the fixed Base."""


def apply_candidate(git, base, candidate):
    patch = candidate.read_bytes()
    with TemporaryDirectory(prefix="oxvg-base-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", env=env,
                     input=patch, capture_output=True, check=False)
        if result.returncode:
            diagnostic = result.stderr.decode(errors="replace").strip()
            # Git also uses nonzero exits for repository and filesystem faults.
            # Only recognized input errors are eligible for a candidate score.
            lines = diagnostic.splitlines()
            if lines and all(is_patch_error(line) for line in lines):
                raise InvalidCandidatePatch(diagnostic)
            raise RuntimeError(f"Git could not validate the candidate patch: {diagnostic}")

        paths = git("diff", "--cached", "--no-renames", "--name-only", "-z", base,
                    env=env, capture_output=True).stdout
        if paths:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", tree, "--staged", "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)


def is_patch_error(line):
    if not line.startswith("error: "):
        return False
    return line.startswith((
        "error: patch failed: ",
        "error: corrupt patch at line ",
        "error: No valid patches in input",
        "error: unrecognized input",
        "error: patch fragment without header at line ",
        "error: patch with only garbage at line ",
        "error: invalid path ",
    )) or line.endswith((
        ": patch does not apply",
        ": does not exist in index",
        ": already exists in index",
    ))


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
        apply_candidate(git, base, candidate)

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
    try:
        prepare(
            Path(os.environ.get("APP_DIR", "/app")),
            Path(os.environ.get("TESTS_DIR", "/tests")).resolve(),
            Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
        )
    except InvalidCandidatePatch as error:
        print(f"[verifier] Candidate patch did not apply to Base:\n{error}", flush=True)
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        (logs / "reward-details.json").write_text(json.dumps({
            "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": 1,
        }) + "\n")
        (logs / "reward.json").write_text('{"reward": 0, "apply_failed": 1}\n')
