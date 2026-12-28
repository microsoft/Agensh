"""Terminal-Bench-Science's and Terminal-Bench's skill pack: every benchmark's (tasks/common/skill_pack.py).

A run lasts the task's own budget at most. The task's description, which every worker gets as its kickoff, is
task_description.txt with what team_entry.py says of the graded outputs. There is no tester: the outputs are graded by a
verifier that nobody of the team may see. The library's other skills are on when a run names them (`runner.py run --skills
deadline`). The tasks have the Internet, for their commands; the harness's own web tools stay off in every harness.

Steer a run with a file of your own that builds on this one (`from tasks.tbscience.skill_pack import config`, then
`runner.py run --skill-config <file>`).
"""

from __future__ import annotations

from tasks.common.skill_pack import config, without

config.name = 'tbscience'
without(config, 'tester')
