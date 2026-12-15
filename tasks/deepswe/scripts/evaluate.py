"""Grade exactly one frozen patch per Agensh run using pinned Harbor."""

from __future__ import annotations

import json
from pathlib import Path

from . import grading

from .prepare import Commands, load_prepared
from .tasks import HARBOR_VERSION, TASK, load_plan


def evaluation_config(directory: Path, task: dict, model: str) -> dict:
    return dict(job_name="evaluation", jobs_dir=str(directory / "harbor"),
                n_attempts=1, n_concurrent_trials=1, retry=dict(max_retries=0),
                environment=dict(type="docker"),
                agents=[dict(import_path="scripts.harbor:PatchReplayAgent", model_name=model,
                             override_timeout_sec=300, kwargs=dict(submission_dir=str(directory)))],
                tasks=[dict(path=task["path"])])


def parse_result(path: Path) -> dict:
    result = json.loads(path.read_text())
    rewards = (result.get("verifier_result") or {}).get("rewards") or {}
    reward = rewards.get("reward")
    if result.get("exception_info") or type(reward) not in (int, float) or reward not in (0, 1):
        return dict(status="error", reward=None, rewards=rewards, exception=result.get("exception_info"),
                    result_path=str(path))
    return dict(status="graded", reward=reward, rewards=rewards, result_path=str(path))


def evaluate_all(run_dir: Path, workers=None, attempt_dirs=None, include_failed=False):
    """Grade the attempts that exported a submission. A failed attempt's partial submission is graded
    only with include_failed, and never counts as the attempt's result."""
    plan = load_plan(run_dir)
    prepared = load_prepared(run_dir, plan)
    commands = Commands(plan["config"]["docker"])

    def check_images(task):
        # Harbor uses the official task definition, including its original image tag.
        # Fail rather than grade against a tag that moved after preparation.
        if commands.inspect(task["image"])["Id"] != prepared["tasks"][task["name"]]["base"]["id"]:
            raise ValueError("Official task image tag changed after preparation")

    def grade(attempt):
        task = next(task for task in plan["tasks"] if task["name"] == attempt["task"])
        return grading.evaluate_attempt(
            run_dir, plan, attempt, task=task, model=plan["config"]["wire_model"] or plan["config"]["model"],
            working_directory=TASK, evaluation_config=evaluation_config, parse_result=parse_result,
            check_images=check_images, include_failed=include_failed)

    grading.evaluate_all(run_dir, plan, grade, harbor_version=HARBOR_VERSION, label="deepswe",
                         workers=workers, attempt_dirs=attempt_dirs)
