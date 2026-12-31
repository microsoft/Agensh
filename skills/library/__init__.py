"""The skills, one per file, each with its own texts at the end of its file. A skill is task-agnostic: it
declares its own parameters, state and prompts and registers its hooks on a pack's SkillConfig. What is the
task's comes from its skill pack (agensh/skill/skill_pack.py for the agensh skill itself, tasks/<task>/skill_pack.py
for a benchmark): its prompts, which take the place of a skill's text of the same name or fill the parts a
skill's text leaves to the task (${WORKER_<NAME>}), and the defaults that differ, as keyword arguments. A
parameter the pack declared before registering a skill keeps the pack's value.

    worker            what a worker's session begins with: its role and the kickoff; in every run
    adaptive_n_agent  every worker that retires is replaced, and one whose CLAIM largely repeats another's is
                      terminated, and nobody replaces it
    recruit           a worker asks for a teammate on the board, and one is added to the team, up to a limit
    deadline          a landing reminder and a final one to every worker, in a run with a time limit
    publish_nudge     one question to a worker whose turn ended without a board note
    idle_watchdog     a nudge for a worker that has been idle with nothing queued
    silence_watchdog  an interrupt and a notice for a turn that has been silent too long
    backlog_sync      a live board claim of #<n> makes its author an assignee of Gitea issue #<n>
    token_budget      a warning near the team's token limit, and a stop request when it is spent
    progress_digest   a periodic summary of the run for its human owner
    peer_review       PRs that touch given paths merge only after a peer approves them
    ci_gate           main keeps passing its full suite: alerts, and only fix-main PRs merge while it fails
    issue_guard       the goal is an issue, and closing it ends the run, when the right person closes it
    tester            independent testers write a growing suite, and the workers are told how main stands on it
"""

from . import (adaptive_n_agent, backlog_sync, ci_gate, deadline, idle_watchdog, issue_guard, peer_review,
               progress_digest, publish_nudge, recruit, silence_watchdog, tester, token_budget, worker)
from .adaptive_n_agent import register_adaptive_n_agent
from .backlog_sync import register_backlog_sync
from .ci_gate import register_ci_gate
from .deadline import register_deadline
from .idle_watchdog import register_idle_watchdog
from .issue_guard import register_issue_guard
from .peer_review import register_peer_review
from .progress_digest import register_progress_digest
from .publish_nudge import register_publish_nudge
from .recruit import register_recruit
from .silence_watchdog import register_silence_watchdog
from .tester import register_tester
from .token_budget import register_token_budget
from .worker import register_worker

# Every skill by its name: its module, with `register_<name>` and its texts (`PROMPTS`).
SKILLS = {module.__name__.rsplit('.', 1)[1]: module for module in (
    adaptive_n_agent, backlog_sync, ci_gate, deadline, idle_watchdog, issue_guard, peer_review, progress_digest,
    publish_nudge, recruit, silence_watchdog, tester, token_budget, worker)}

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
    'register_recruit',
    'register_silence_watchdog',
    'register_tester',
    'register_token_budget',
    'register_worker',
]
