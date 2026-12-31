"""The agensh skill's own pack: what a team runs with when the skill launches it for a user's task.

Only the worker skill is on: every worker's session begins with its role and the kickoff, which carries the
user's request (skills/library/worker.py). The other skills of the library are here to be asked for by name
(`agensh start --skills deadline,...`):

    recruit           a worker asks for a teammate on the board, and one is added, up to `recruit_max_workers`
    deadline          a reminder to every worker as a run with a time limit (--hours) nears its end
    publish_nudge     one question to a worker whose turn ended without a board note
    silence_watchdog  an interrupt and a notice for a turn that has been silent too long
    idle_watchdog     a nudge for a worker that has been idle for ten minutes while the team goes on
    token_budget      a warning near a token limit, and the end of the run when it is spent, where a model
                      proxy counts the tokens (--usage-url)
    backlog_sync      a board claim of #<n> makes its author an assignee of that Gitea issue
    peer_review       PRs that touch the paths in `review_paths` merge only after a peer approves them
    ci_gate           `main` keeps passing the commands in `main_checks`, and a PR those in `pr_checks`
    issue_guard       the request is an issue, and closing it ends the run
    tester            independent testers, beside the team, write cases that `main` is run on
    progress_digest   a periodic summary of the run in the task channel

The role's parts that are the task's by nature are in prompts/worker/ (work cycle, delivery); it has no
requirements of its own, which are the user's, in the request.
A file that builds on this pack changes any of it: `from agensh.skill.skill_pack import config`, then
`agensh start --skill-config <file>`.
"""

from __future__ import annotations

from pathlib import Path

from skills.infra.config import SkillConfig
from skills.library import (register_adaptive_n_agent, register_backlog_sync, register_ci_gate, register_deadline,
                            register_idle_watchdog, register_issue_guard, register_peer_review,
                            register_progress_digest, register_publish_nudge, register_recruit,
                            register_silence_watchdog, register_tester, register_token_budget, register_worker)

config = SkillConfig('agensh', prompt_dirs=[Path(__file__).resolve().parent / 'prompts'])
# The worker skill is in every run; nothing else is, unless the launcher is told so. A worker is the user's own
# harness, with all of its tools; a peer's direct message interrupts it, as `agensh tell` does, and so does a post
# that mentions it; and the team keeps its board in order: notes can be changed and deleted.
config.setup(skills=[], harness_tools='all', direct_messages='interrupt', board_edits=True)

register_worker(config)
# What a user's task requires is in the request: the role's place for a task's standing requirements is empty.
config.prompt('worker/requirements', '')
register_adaptive_n_agent(config, enabled=False)        # experimental: skills/README.md
register_recruit(config, enabled=False)                 # experimental: skills/README.md
register_deadline(config, enabled=False)
register_publish_nudge(config, enabled=False)
register_silence_watchdog(config, enabled=False)
register_idle_watchdog(config, enabled=False)
register_token_budget(config, enabled=False, stop='finalize')
register_backlog_sync(config, enabled=False)
register_peer_review(config, enabled=False)
register_ci_gate(config, enabled=False)
register_issue_guard(config, enabled=False)
register_tester(config, enabled=False)
register_progress_digest(config, enabled=False)
