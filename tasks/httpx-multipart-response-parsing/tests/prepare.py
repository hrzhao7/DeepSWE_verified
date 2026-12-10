"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
from tempfile import TemporaryDirectory


class InvalidCandidatePatch(Exception):
    pass


def apply_candidate(git, base, patch):
    # Validate against Base independently of any pre-applied or leftover files.
    with TemporaryDirectory() as temp:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(temp) / "index"), "LC_ALL": "C"}
        git("read-tree", base, env=env)
        args = ("apply", "--cached", "--whitespace=nowarn", "-")
        result = git(*args[:-1], "--check", "-", env=env, input=patch, check=False,
                     stderr=subprocess.PIPE)
        if result.returncode:
            diagnostics = result.stderr.decode(errors="replace")
            # A Git crash, object read error, or index I/O error must stay an
            # evaluator error. Only known patch rejections earn candidate zero.
            rejection = (
                "error: patch failed: ",
                "error: corrupt patch at line ",
                "error: No valid patches in input",
                "error: unrecognized input",
                "error: git diff header lacks filename information ",
                "error: patch fragment without header ",
            )
            lines = diagnostics.splitlines()
            if lines and all(line.startswith(rejection) or
                             line.startswith("error: ") and line.endswith((
                                 ": patch does not apply", ": already exists in index",
                                 ": does not exist in index", ": wrong type", ": invalid path",
                             )) for line in lines):
                raise InvalidCandidatePatch(diagnostics.rstrip())
            print(diagnostics, file=sys.stderr, end="")
            result.check_returncode()
        git(*args, env=env, input=patch)
        target = git("write-tree", env=env, stdout=subprocess.PIPE).stdout.strip().decode("ascii")
        paths = git("diff", "--name-only", "--no-renames", "-z", base, target, "--",
                    env=env, stdout=subprocess.PIPE).stdout
        if paths:
            # Restore with Base as the index so deletions are known, even if
            # the live worktree or its index already has the patched state.
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", target, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", env=env, input=paths)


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
    try:
        patch = (artifacts / "model.patch").read_bytes()
    except FileNotFoundError:
        patch = b""
    if patch:
        apply_candidate(git, base, patch)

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
    except InvalidCandidatePatch as exc:
        logs = Path(os.environ.get("VERIFIER_DIR", "/logs/verifier"))
        print(f"[verifier] Candidate patch rejected against Base: {exc}", file=sys.stderr)
        (logs / "reward-details.json").write_text(json.dumps({
            "verdict": "candidate_failed",
            "eval_exit_code": 1,
            "apply_failed": 1,
            "reason": str(exc),
        }) + "\n")
        (logs / "reward.json").write_text('{"reward": 0}\n')
