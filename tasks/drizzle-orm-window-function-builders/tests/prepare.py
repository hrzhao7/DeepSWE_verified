"""Apply the submission and restore the published tests in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


class InapplicablePatch(Exception):
    pass


def apply_candidate(git, base, candidate):
    # Validate against the fixed Base even if the worktree already contains
    # the patch postimage. The real index and unrelated image files stay intact.
    with TemporaryDirectory(prefix="deepswe-index-") as temporary:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temporary) / "index"),
               "GIT_LITERAL_PATHSPECS": "1", "LC_ALL": "C"}
        git("read-tree", base, env=env)
        result = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                     env=env, check=False, capture_output=True)
        if result.returncode:
            diagnostic = result.stderr.decode(errors="replace").strip()
            print(diagnostic, file=sys.stderr)
            # Git also uses failure exits for index and object I/O. Recognize
            # patch diagnostics explicitly and propagate other failures.
            lines = diagnostic.splitlines()
            patch_error = re.compile(
                r"error: (?:patch failed: .+|corrupt patch at line \d+|"
                r"No valid patches in input \(allow with .+\)|invalid path .+|"
                r".+: (?:patch does not apply|does not exist in index|"
                r"already exists in index|wrong type|has type .+, expected .+))"
            )
            if lines and all(patch_error.fullmatch(line) for line in lines):
                raise InapplicablePatch
            result.check_returncode()

        paths = git("diff", "--cached", "--name-only", "--no-renames", "-z", base,
                    env=env, capture_output=True).stdout
        if paths:
            tree = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            git("read-tree", base, env=env)
            git("restore", "--source", tree, "--worktree", "--pathspec-from-file=-",
                "--pathspec-file-nul", env=env, input=paths)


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
    tests_dir = Path(os.environ.get("TESTS_DIR", "/tests")).resolve()
    try:
        prepare(
            Path(os.environ.get("APP_DIR", "/app")),
            tests_dir,
            Path(os.environ.get("ARTIFACTS_DIR", "/logs/artifacts")).resolve(),
        )
    except InapplicablePatch:
        print("[verifier] Submitted model.patch does not apply to the fixed Base", flush=True)
        subprocess.run([sys.executable, "-I", str(tests_dir / "log_parser.py"), "--apply-failed"], check=True)
