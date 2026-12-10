"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
from tempfile import TemporaryDirectory


class CandidatePatchError(Exception):
    """Git rejected the submitted patch against the fixed base."""


def apply_candidate(git, base, candidate):
    # Validate against the fixed tree, independently of image residue and the
    # real index. A reverse check only establishes a worktree postimage.
    with TemporaryDirectory(prefix="yaegi-patch-") as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn")
        check = git(*args, "--check", "--", candidate, env=env, check=False,
                    capture_output=True)
        if check.returncode:
            diagnostic = check.stderr.decode(errors="replace").strip()
            errors = [line for line in diagnostic.splitlines()
                      if line.startswith(("error: ", "fatal: "))]
            invalid_input = re.compile(
                r"^error: (?:patch failed: |.*: patch does not apply$|"
                r".*: (?:does not exist|already exists) in index$|"
                r".*does not match index$|invalid path |corrupt patch at line |"
                r"patch fragment without header |No valid patches in input)"
            )
            if check.returncode in (1, 128) and errors and all(
                invalid_input.search(line) for line in errors
            ):
                raise CandidatePatchError(diagnostic)
            raise RuntimeError(f"Git could not check the candidate patch: {diagnostic}")

        git(*args, "--", candidate, env=env)
        tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
        paths = git("diff", "--no-renames", "--name-only", "-z", base, tree,
                    capture_output=True).stdout
        if paths:
            # Keep the base index for restore so deleted files remain known,
            # including deletions already staged in the real index.
            git("read-tree", base, env=env)
            git("restore", f"--source={tree}", "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)


def prepare(app, tests, artifacts):
    app = app.resolve()

    def git(*args, check=True, **kwargs):
        return subprocess.run(
            ["git", "--literal-pathspecs", "-c", f"safe.directory={app}",
             "-C", str(app), *map(str, args)],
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
            # Ignored Go test files still participate in go test.
            added = git("ls-files", "--others", "-z", "--", "interp",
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
    except CandidatePatchError as exc:
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        (logs / "reward-details.json").write_text(json.dumps({
            "eval_exit_code": 1,
            "verdict": "candidate_failed",
            "candidate_input_error": str(exc),
        }) + "\n")
        (logs / "reward.json").write_text('{"reward": 0}\n')
        print(f"[verifier] Candidate patch rejected against the base:\n{exc}")
