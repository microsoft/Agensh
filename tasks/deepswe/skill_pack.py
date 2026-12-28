"""DeepSWE's skill pack: every benchmark's (tasks/common/skill_pack.py), and what is this one's own.

A run lasts the task's own budget at most, which the runner reads from the task. The task's description, which every worker
gets as its kickoff, is task_description.txt. In the pack and off unless a run names it (`runner.py run --skills tester`):
independent testers write cases from the task, beside the team and without its code, and every 25 minutes main is run on
them. The library's other skills are named the same way (`deadline`, `idle_watchdog`, ...).

Steer a run from this file, or give the runner a file of your own that builds on it
(`from tasks.deepswe.skill_pack import config`, then `runner.py run --skill-config <file>`).
"""

from __future__ import annotations

from skills.infra.config import minutes
from skills.infra.host import ROOT, EnvSpec
from skills.library import register_tester
from tasks.common.skill_pack import config, without

config.name = 'deepswe'
config.add_prompt_dir(ROOT / 'tasks/deepswe/prompts')
# One worker's share of the team's container, when it is not the task's own allowance (runner.py, run_attempt).
config.setup_key('worker_memory_mb', 'DEEPSWE_WORKER_MEMORY_MB', 'positive')
# The testers' checkout is the repository at the base commit, with what the task's image installed there: they write
# from the task, and their cases are run on main without them.
config.env('lab')(lambda host: EnvSpec('lab', agent=True, setup=lambda env: env.checkout(host.config.base)))
register_tester(
    without(config, 'tester'),
    enabled=False,
    interval=minutes(25),
    # No assignment and no release in the last minutes of a run.
    cutoff=minutes(10),
    angles=[
        'the behavior the task states, sentence by sentence',
        "the repository's existing behavior that the task must keep",
        'inputs at the edges of what the task covers: empty, minimal, malformed, combined',
    ],
    judge_limit=minutes(6),
    # A release is run on main at every interval, also when the testers added nothing to the suite.
    rerelease=True,
    # Workers leave early: main failing a release brings back as many as have left.
    reopen_on_fail=True,
)
