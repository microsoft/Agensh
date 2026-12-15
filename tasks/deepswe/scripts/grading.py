"""Grade exported attempts with the benchmark's own verifier, through pinned Harbor."""

from __future__ import annotations

import fcntl
import importlib.metadata
import json
from pathlib import Path
import subprocess
import time

from .images import Commands
from .state import attempt_state
from .util import clean_environment, now, sha256, write_json


def evaluate_attempt(run_dir: Path, plan: dict, attempt: dict, *, task: dict, model: str, working_directory: Path,
                     evaluation_config, parse_result, check_images, include_failed=False):
    """Grade one attempt's pinned submission once.

    Returns None when there is nothing to grade: no submission, or an attempt that did not finish
    (its partial submission is kept for diagnosis and graded only with include_failed). A grading
    that ended in an error, or that a killed evaluator left running, is put aside and repeated."""
    directory = run_dir / attempt["directory"]
    submission_file = directory / "submission.json"
    if not submission_file.is_file():
        return None
    state = attempt_state(directory)[1]
    if state != "exported" and not include_failed:
        return None
    submission = json.loads(submission_file.read_text())
    if sha256((directory / "model.patch").read_bytes()) != submission["patch_sha256"]:
        raise ValueError("Submission changed after cutoff: " + attempt["directory"])
    output = directory / "evaluation.json"
    with (directory / "evaluation.lock").open("w") as lock:
        # One grading of an attempt at a time, also across evaluator processes.
        fcntl.flock(lock, fcntl.LOCK_EX)
        if output.exists():
            previous = json.loads(output.read_text())
            if previous.get("patch_sha256") != submission["patch_sha256"]:
                raise ValueError("Existing evaluation belongs to a different submission")
            if previous.get("status") == "graded":
                return previous
            stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            output.rename(directory / f"evaluation.{previous.get('status', 'unknown')}-{stamp}.json")
            if (directory / "harbor").exists():
                (directory / "harbor").rename(directory / f"harbor.{stamp}")
        check_images(task)
        config = evaluation_config(directory, task, model)
        from harbor.models.job.config import JobConfig
        JobConfig.model_validate(config)
        config_file = directory / "harbor-config.json"
        write_json(config_file, config)
        value = dict(status="running", started_at=now(), patch_sha256=submission["patch_sha256"],
                     attempt_status=state)
        write_json(output, value)
        try:
            # Harbor's Docker backend invokes `docker` itself, not the configured Docker prefix: run
            # Harbor as a user with Docker access.
            with (directory / "evaluation.log").open("w") as stream:
                Commands(plan["config"]["docker"]).run(
                    plan["config"]["harbor"] + ["run", "--config", str(config_file)],
                    cwd=working_directory, env=clean_environment(), stdout=stream, stderr=subprocess.STDOUT)
            results = list((directory / "harbor/evaluation").glob("*/result.json"))
            if len(results) != 1:
                raise RuntimeError("Expected exactly one Harbor trial result")
            value.update(parse_result(results[0]))
        except Exception as error:
            value.update(status="error", reward=None, error_type=type(error).__name__)
        value["finished_at"] = now()
        write_json(output, value)
        return value


def evaluate_all(run_dir: Path, plan: dict, grade, *, harbor_version: str, label: str, workers=None,
                 attempt_dirs=None):
    """Grade every selected attempt with `grade(attempt)`; raise when any could not be graded."""
    if importlib.metadata.version("harbor") != harbor_version:
        raise ValueError("Evaluation requires harbor==" + harbor_version)
    failures = []
    for attempt in plan["attempts"]:
        if attempt_dirs is not None and attempt["directory"] not in attempt_dirs:
            continue
        if workers is not None and attempt["workers"] not in workers:
            continue
        value = grade(attempt)
        if value is None:
            continue
        print(f"[{label}] {value['status']} {attempt['directory']} reward={value.get('reward')}", flush=True)
        if value["status"] != "graded":
            failures.append(attempt["directory"])
    if failures:
        raise RuntimeError(f"{len(failures)} submissions could not be graded; inspect evaluation logs")
