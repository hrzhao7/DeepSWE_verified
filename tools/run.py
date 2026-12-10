"""Run the shipped verifier on a pristine pinned Docker image."""

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess


TASKS = Path(__file__).resolve().parent.parent / "tasks"


def run(task, mode, output, patch, timeout):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    artifacts = output / "artifacts"
    artifacts.mkdir()
    logs = output / "verifier"
    logs.mkdir()
    if mode != "base":
        shutil.copyfile(task / "solution/golden.patch" if mode == "gold" else patch, artifacts / "model.patch")
    metadata = (task / "task.toml").read_text()
    image = re.search(r'^docker_image\s*=\s*"([^"]+@sha256:[a-f0-9]{64})"', metadata, re.MULTILINE)
    if image is None:
        raise ValueError("The task image must have a pinned digest")
    image = image[1]
    create = [
        "docker", "create", "--platform", "linux/amd64", "--network", "none",
        "--cpus", "2", "--memory", "8g", "--entrypoint", "/bin/bash",
        "--mount", f"type=bind,source={task / 'tests'},target=/tests,readonly",
        "--mount", f"type=bind,source={artifacts},target=/logs/artifacts,readonly",
        "--mount", f"type=bind,source={logs},target=/logs/verifier",
        image, "/tests/test.sh",
    ]
    container = None
    status = {"mode": mode, "image": image, "reward": 0, "verdict": "evaluation_error"}
    try:
        with (output / "test-stdout.txt").open("wb") as stdout:
            container = subprocess.run(create, check=True, text=True, stdout=subprocess.PIPE,
                                       stderr=stdout).stdout.strip()
            result = subprocess.run(["docker", "start", "-a", container],
                                    timeout=timeout, stdout=stdout, stderr=subprocess.STDOUT)
        status["exit_code"] = result.returncode
        if result.returncode == 0:
            reward = json.loads((logs / "reward.json").read_bytes())["reward"]
            verdict = json.loads((logs / "reward-details.json").read_bytes())["verdict"]
            if verdict not in {"passed", "candidate_failed", "evaluation_error"} or reward != int(verdict == "passed"):
                raise ValueError("Inconsistent verifier reward and verdict")
            status.update(reward=reward, verdict=verdict)
        else:
            status["error"] = "Verifier process exited unsuccessfully"
    except subprocess.TimeoutExpired:
        status.update(exit_code=124, error=f"Verifier exceeded {timeout} seconds")
    except subprocess.CalledProcessError as error:
        status.update(exit_code=error.returncode, error="Unable to create the verifier container")
    except (OSError, ValueError, KeyError, TypeError) as error:
        status.update(exit_code=2, error=str(error))
    finally:
        if container:
            subprocess.run(["docker", "rm", "-f", container], check=False, stdout=subprocess.DEVNULL)
        (output / "run.json").write_text(json.dumps(status, indent=2) + "\n")
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task")
    parser.add_argument("mode", choices=("base", "gold", "candidate"))
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--patch", type=Path)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    task = TASKS / args.task
    if not re.fullmatch(r"[a-z0-9-]+", args.task) or not (task / "task.toml").is_file():
        parser.error("unknown task")
    if args.mode == "candidate" and (args.patch is None or not args.patch.is_file()):
        parser.error("candidate mode needs --patch")
    status = run(task, args.mode, args.output, args.patch, args.timeout)
    print(json.dumps(status))
    return status["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
