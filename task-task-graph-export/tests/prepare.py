"""Apply candidate and verifier patches in a disposable worktree."""

import json
import os
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
from tempfile import TemporaryDirectory


def apply_candidate(git, app, base, candidate):
    # Validate against the fixed Base, including when the worktree already
    # contains the same postimage. Never read or change the real staging area.
    with TemporaryDirectory(prefix="deepswe-patch-") as scratch:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / "index"), LC_ALL="C")

        def indexed(*args, **kwargs):
            return git(*args, env=env, **kwargs)

        indexed("read-tree", base)
        args = ("apply", "--cached", "--whitespace=nowarn", "--", candidate)
        applied = indexed(*args, check=False, capture_output=True, text=True)
        if applied.returncode:
            errors = applied.stderr.splitlines()
            patch_error = any(
                line.startswith(("error: patch failed:", "error: corrupt patch", "error: No valid patches",
                                 "error: unrecognized input", "error: invalid path"))
                or line.endswith((": patch does not apply", ": does not exist in index",
                                  ": already exists in index", ": does not match index"))
                for line in errors
            )
            if patch_error and not any(line.startswith("fatal:") for line in errors):
                return applied.stderr.strip()
            raise subprocess.CalledProcessError(applied.returncode, applied.args,
                                                output=applied.stdout, stderr=applied.stderr)

        changed = ("diff", "--cached", "--no-renames", "--name-only", "-z")
        deleted = indexed(*changed, "--diff-filter=D", base, capture_output=True).stdout
        updated = indexed(*changed, "--diff-filter=ACMRT", base, capture_output=True).stdout
        for name in os.fsdecode(deleted).split("\0"):
            if name:
                path = app / name
                if not path.parent.resolve().is_relative_to(app):
                    raise ValueError(f"Candidate path points outside the worktree: {name}")
                path.unlink(missing_ok=True)
        if updated:
            indexed("checkout-index", "--force", "--stdin", "-z", input=updated)
    return None


def reject_patch(tests, logs, diagnostic):
    qualification = json.loads((tests / "qualification.json").read_bytes())
    detail = {
        "verdict": "candidate_failed", "eval_exit_code": 1, "apply_failed": 1,
        "reason": diagnostic, "errors": [], "missing_reports": [], "missing_required_cases": [],
    }
    for group, key in (("f2p", "fail_to_pass"), ("p2p", "pass_to_pass"), ("additional", "required_additions")):
        detail[f"{group}_passed"] = 0
        detail[f"{group}_total"] = len(qualification.get(key, []))
    print(f"[verifier] Candidate patch rejected against fixed Base:\n{diagnostic}", flush=True)
    (logs / "reward-details.json").write_text(json.dumps(detail) + "\n")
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
    if candidate.is_file() and candidate.stat().st_size:
        diagnostic = apply_candidate(git, app, base, candidate)
        if diagnostic:
            reject_patch(tests, logs, diagnostic)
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
