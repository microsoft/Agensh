"""The skills, one per file, each with its own texts at the end of its file. A skill is task-agnostic: it
declares its own parameters, state and prompts and registers its hooks on a task's SkillConfig. What is the
task's comes from the task's skill pack (tasks/<task>/skill_pack.py): its prompts, which take the place of
a skill's text of the same name or fill the parts a skill's text leaves to the task (${WORKER_<NAME>},
${TESTER_<NAME>}), the defaults that differ, as keyword arguments, and, for the tester, functions that do
the task's part. A parameter the pack declared before registering a skill keeps the pack's value.

    worker            what a worker's session begins with: its role and the kickoff
    deadline          pinned landing and final reminders on the board
    publish_nudge     one question to a worker whose turn ended without a board note
    idle_watchdog     a nudge for a worker that has been idle with nothing queued
    silence_watchdog  an interrupt and a notice for a turn that has been silent too long
    tester            independent testers write a growing suite, and the workers are told how main stands
    backlog_sync      a live board claim of #<n> makes its author an assignee of Gitea issue #<n>
    token_budget      a warning near the team's token limit, and a stop request when it is spent
    issue_guard       closing issue #1 ends the run, unless someone other than the human owner closed it
    progress_digest   a periodic summary of the run for its human owner
    ci_gate           main keeps passing its full suite: alerts, and only fix-main PRs merge while it fails
    peer_review       PRs that touch given paths merge only after a peer approves them
    adaptive_n_agent  a worker whose CLAIM largely repeats another's is terminated, and nobody replaces it
"""

from . import (adaptive_n_agent, backlog_sync, ci_gate, deadline, idle_watchdog, issue_guard, peer_review,
               progress_digest, publish_nudge, silence_watchdog, tester, token_budget, worker)
from .adaptive_n_agent import register_adaptive_n_agent
from .backlog_sync import register_backlog_sync
from .ci_gate import register_ci_gate
from .deadline import register_deadline
from .idle_watchdog import register_idle_watchdog
from .issue_guard import register_issue_guard
from .peer_review import register_peer_review
from .progress_digest import register_progress_digest
from .publish_nudge import register_publish_nudge
from .silence_watchdog import register_silence_watchdog
from .tester import register_tester
from .token_budget import register_token_budget
from .worker import register_worker

# Every skill by its name: its module, with `register_<name>` and its texts (`PROMPTS`).
SKILLS = {module.__name__.rsplit('.', 1)[1]: module for module in (
    adaptive_n_agent, backlog_sync, ci_gate, deadline, idle_watchdog, issue_guard, peer_review, progress_digest,
    publish_nudge, silence_watchdog, tester, token_budget, worker)}

__all__ = [
    'SKILLS',
    'register_adaptive_n_agent',
    'register_backlog_sync',
    'register_ci_gate',
    'register_deadline',
    'register_idle_watchdog',
    'register_issue_guard',
    'register_peer_review',
    'register_progress_digest',
    'register_publish_nudge',
    'register_silence_watchdog',
    'register_tester',
    'register_token_budget',
    'register_worker',
]
