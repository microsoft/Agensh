"""What state an attempt is in, including one whose runner was killed before it could say so."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path

from .usage import sum_known

# An attempt ends as "exported" (its submission is the team's main at the deadline) or "failed".
FINAL = ("exported", "failed")


def _process_start(pid: int):
    try:
        # Field 22 of /proc/<pid>/stat, after the parenthesised command name.
        return int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return None


def runner_identity() -> dict:
    """This process, as an attempt's status records its runner."""
    return dict(pid=os.getpid(), started=_process_start(os.getpid()), boot_id=_boot_id())


def runner_alive(identity) -> bool:
    if not isinstance(identity, dict) or not identity.get("pid") or identity.get("started") is None:
        return False
    return identity.get("boot_id") == _boot_id() and _process_start(identity["pid"]) == identity["started"]


def attempt_state(directory: Path) -> tuple[dict, str]:
    """An attempt's status record and its state: pending (never started), running, exported, failed, or
    interrupted — started, not finished, and its runner is gone, so it will never finish."""
    path = directory / "status.json"
    if not path.exists():
        return {}, "pending"
    status = json.loads(path.read_text())
    state = status.get("status", "pending")
    if state not in FINAL and state != "pending":
        state = "running" if runner_alive(status.get("runner")) else "interrupted"
    return status, state


def attempt_rows(run_dir: Path, plan: dict, valid_reward) -> list[dict]:
    """One row per planned attempt. Only an attempt that finished and was graded has a reward: a
    failed or interrupted attempt's partial submission is not a result."""
    rows = []
    for attempt in plan["attempts"]:
        directory = run_dir / attempt["directory"]
        status, state = attempt_state(directory)
        eval_file = directory / "evaluation.json"
        evaluation = json.loads(eval_file.read_text()) if eval_file.exists() else {}
        reward = evaluation.get("reward") if evaluation.get("status") == "graded" and state == "exported" else None
        if not valid_reward(reward):
            reward = None
        start, end = status.get("inference_started_at"), status.get("inference_finished_at")
        latency = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() if start and end else None
        usages = status.get("usage", [])
        rows.append(dict(
            task=attempt["task"], workers=attempt["workers"], repeat=attempt["repeat"], status=state,
            evaluation_status=evaluation.get("status", "pending"), reward=reward,
            rewards=evaluation.get("rewards"), latency_seconds=latency,
            partial_submission=bool(status.get("partial_submission")),
            cost_usd=sum_known([u.get("cost_usd") for u in usages]),
            # Already inside cost_usd; listed apart to show what the agents of skills added.
            skills_cost_usd=sum_known([u.get("cost_usd") for u in usages if u.get("source") == "skills"]),
            directory=attempt["directory"]))
    return rows


def condition_counts(rows: list[dict]) -> dict:
    """How a team size's attempts ended."""
    return dict(
        planned=len(rows),
        graded=sum(row["reward"] is not None for row in rows),
        ungraded=sum(row["reward"] is None for row in rows),
        inference_errors=sum(row["status"] in ("failed", "interrupted") for row in rows),
        interrupted=sum(row["status"] == "interrupted" for row in rows),
        evaluation_errors=sum(row["status"] == "exported" and row["evaluation_status"] == "error" for row in rows),
        running=sum(row["status"] == "running" for row in rows),
        pending=sum(row["status"] == "pending" for row in rows))
