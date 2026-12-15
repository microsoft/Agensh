"""Report one submission per team and retain ungraded attempts explicitly."""

from __future__ import annotations

from collections import defaultdict
import math
from pathlib import Path
import statistics

from .state import attempt_rows, condition_counts
from .usage import (mean_known, proxy_calls, session_calls, sum_known, unrecorded_usage,
                                 usage_summary)
from .util import write_json

from .tasks import load_plan

__all__ = ["markdown", "pass_at", "proxy_calls", "session_calls", "sum_known", "summarize", "unrecorded_usage",
           "usage_summary"]


def pass_at(attempts, k):
    if not attempts or any(len(values) < k for values in attempts):
        return None
    return statistics.mean(1 - math.comb(len(values) - values.count(1), k) / math.comb(len(values), k)
                           for values in attempts)


def summarize(run_dir: Path) -> dict:
    plan = load_plan(run_dir, verify=False)
    rows = attempt_rows(run_dir, plan, lambda reward: type(reward) in (int, float) and reward in (0, 1))
    summaries = []
    for count in plan["config"]["workers"]:
        condition = [row for row in rows if row["workers"] == count]
        groups, by_task = defaultdict(list), defaultdict(list)
        for row in condition:
            groups[row["repeat"]].append(row)
            if row["reward"] is not None:
                by_task[row["task"]].append(row["reward"])
        for task in plan["tasks"]:
            by_task.setdefault(task["name"], [])
        repeats = [dict(repeat=index, accuracy=mean_known([row["reward"] for row in group]),
                        latency_seconds=mean_known([row["latency_seconds"] for row in group]),
                        cost_usd=mean_known([row["cost_usd"] for row in group]))
                   for index, group in sorted(groups.items())]
        summaries.append(dict(
            workers=count, submissions_per_run=1, **condition_counts(condition),
            resolved=sum(row["reward"] == 1 for row in condition), repeats=repeats,
            task_accuracy={name: mean_known(values) if values else None for name, values in by_task.items()},
            accuracy=mean_known([r["accuracy"] for r in repeats]),
            cost_per_submission_usd=mean_known([r["cost_usd"] for r in repeats]),
            # pass@k needs several trials of one worker count; it is reported for the 1-agent team.
            pass_at={str(k): pass_at(list(by_task.values()), k) for k in (1, 2, 4, 5, 8)} if count == 1 else None))
    result = dict(plan_sha256=plan["plan_sha256"], dataset=plan["dataset"],
                  submission_unit="one integrated committed patch per run", conditions=summaries, attempts=rows)
    write_json(run_dir / "summary.json", result)
    return result


def spread(values, scale=1, prefix=""):
    value = mean_known(values)
    if value is None:
        return "unknown"
    deviation = f" ± {statistics.stdev(values) * scale:.2f}" if len(values) > 1 else ""
    return f"{prefix}{value * scale:.2f}{deviation}"


def markdown(summary: dict) -> str:
    """One row per team size. Accuracy is the mean over repeats of each repeat's resolved share; it is
    unknown while any attempt of a repeat is ungraded, and failed attempts are errors, not zeros."""
    lines = ["| Agents | Resolved / graded | Ungraded | Failed | Accuracy (%) | Latency (min) | Cost / submission |",
             "|---:|---:|---:|---:|---:|---:|---:|"]
    for condition in summary["conditions"]:
        repeats = condition["repeats"]
        lines.append("| " + " | ".join([
            str(condition["workers"]), f"{condition['resolved']} / {condition['graded']}", str(condition["ungraded"]),
            str(condition["inference_errors"]),
            spread([r["accuracy"] for r in repeats], 100),
            spread([r["latency_seconds"] for r in repeats], 1 / 60),
            spread([r["cost_usd"] for r in repeats], prefix="$")]) + " |")
    return "\n".join(lines) + "\n"
