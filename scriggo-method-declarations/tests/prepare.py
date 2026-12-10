"""Restore the published test patch's preimage in a disposable worktree."""

import json
import os
import re
from pathlib import Path, PurePosixPath
from fnmatch import fnmatchcase
import subprocess
import sys
from tempfile import TemporaryDirectory


# Git uses exit 1 for some input and system errors, and exit 128 for both
# corrupt diffs and fatal Git failures. Only explicit input diagnostics score 0.
PATCH_REJECTION = re.compile(
    r"(?:error|fatal): (?:"
    r"patch failed: .+|.+: (?:patch does not apply|does not exist in index|already exists in index|wrong type)"
    r"|(?:corrupt patch|patch fragment without header|patch with only garbage|unrecognized binary patch) at line .+"
    r"|(?:No valid patches in input.*|unrecognized input)"
    r"|(?:cannot apply binary patch to|binary patch does not apply to|invalid path) .+"
    r")"
)


class InvalidCandidatePatch(Exception):
    pass


def apply_candidate(git, base, candidate):
    with TemporaryDirectory(prefix="scriggo-patch-") as temp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(temp) / "index"), LC_ALL="C")
        git("read-tree", base, env=env)
        applied = git("apply", "--cached", "--whitespace=nowarn", "--", candidate,
                      env=env, check=False, capture_output=True, text=True)
        if applied.returncode:
            print(applied.stderr, file=sys.stderr, end="")
            diagnostics = [line for line in applied.stderr.splitlines()
                           if not line.startswith(("warning: ", "hint: "))]
            if diagnostics and all(PATCH_REJECTION.fullmatch(line) for line in diagnostics):
                raise InvalidCandidatePatch(applied.stderr.strip())
            applied.check_returncode()

        changed = git("diff", "--cached", "--no-renames", "--name-only", "-z", base,
                      env=env, capture_output=True).stdout
        if changed:
            postimage = git("write-tree", env=env, capture_output=True, text=True).stdout.strip()
            git("read-tree", base, env=env)
            git("--literal-pathspecs", "restore", "--source", postimage, "--worktree",
                "--pathspec-from-file=-", "--pathspec-file-nul", input=changed, env=env)
        return set(os.fsdecode(changed).split("\0")) - {""}


def score_invalid_patch(config, logs, reason):
    detail = {
        "eval_exit_code": 1, "verdict": "candidate_failed",
        "upstream_whitelist_reward": 0, "apply_failed": 1, "reason": reason,
        "f2p_total": len(config["f2p_node_ids"]), "f2p_passed": 0,
        "p2p_total": len(config["p2p_node_ids"]), "p2p_passed": 0,
        "additional_total": 0, "additional_passed": 0,
        "errors": [], "missing_reports": [], "missing_required_cases": [],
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
    changed = set()
    if candidate.is_file() and candidate.stat().st_size:
        try:
            changed = apply_candidate(git, base, candidate)
        except InvalidCandidatePatch as error:
            score_invalid_patch(config, logs, str(error))
            return

    names = set(json.loads((tests / "verifier-owned-paths.json").read_bytes()))
    policy = tests / "integrity.json"
    if policy.is_file():
        globs = json.loads(policy.read_bytes()).get("candidate_test_paths", [])
        if globs:
            tracked = git("diff", "--name-only", "-z", base, capture_output=True, text=True).stdout
            added = git("ls-files", "--others", "--exclude-standard", "-z",
                        capture_output=True, text=True).stdout
            changed.update((tracked + added).split("\0"))
            names.update(name for name in changed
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
