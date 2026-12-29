"""What the workers of every benchmark run with: the agensh skill's own pack (agensh/skill/skill_pack.py), and what an
experiment has otherwise, which is all here.

A benchmark's team works as a user's team does: the same role and kickoff, with the task's description as the request;
the same board, whose notes the workers change and delete; the same messages; no skill but `worker`; four workers unless
the run names another number; and the same end, when every worker has retired or the ones that are left have been idle for
three minutes (tasks/common/entry.py starts it with the launcher's own defaults). What the skill's pack changes, changes here.

A benchmark's pack (tasks/<benchmark>/skill_pack.py) builds on this one with what is its task's alone: its length, the
testers it can be given, and the texts beside it.
"""

from __future__ import annotations

from agensh.paths import DEFAULT_CONFIG
from agensh.skill.skill_pack import config
from skills.infra.config import SkillConfig

config.setup(
    # Of the harness's own tools a worker has a fixed set, whatever its release brings: no sub-agents, no memory kept.
    harness_tools='reduced',
    # The reduced set leaves Codex's newer sub-agents on, and the apps it has a user connect: off as well. (A file that
    # gives a `codex_config` of its own gives these too.)
    codex_config={'agents.enabled': False, 'features.apps': False, 'features.tool_suggest': False},
    # What a team finds on the web is no measure of it.
    disable_web_search=True,
    workers=DEFAULT_CONFIG['default_workers'],
)


def without(config: SkillConfig, skill: str) -> SkillConfig:
    """The pack without the library's version of `skill`, for a benchmark that registers its own under that name."""
    config.hooks[:] = [hook for hook in config.hooks if hook.group != skill]
    config._briefs[:] = [brief for brief in config._briefs if brief.name != skill]
    for name in [name for name in config._param_specs if name.startswith(f'{skill}_')]:
        del config._param_specs[name], config.params[name]
    return config
