"""ProgramBench's skill pack: every benchmark's (tasks/common/skill_pack.py), and what is this one's own.

A run lasts six hours at most unless the runner is told otherwise. The task's description, which every worker gets as its
kickoff, is task_description.txt. In the pack and off unless a run names it (`runner.py run --skills tester`): independent
testers write cases beside the team, and every 30 minutes the build of main is compared in them with the reference program
(tester.py). The library's other skills are named the same way (`deadline`, `idle_watchdog`, ...).

Steer a run from this file, or give the runner a file of your own that builds on it
(`from tasks.programbench.skill_pack import config`, then `runner.py run --skill-config <file>`).
"""

from __future__ import annotations

from skills.infra.host import ROOT
from tasks.common.skill_pack import config, without
from tasks.programbench import tester

config.name = 'programbench'
config.add_prompt_dir(ROOT / 'tasks/programbench/prompts')
config.setup(hours=6)
tester.register(without(config, 'tester'))
