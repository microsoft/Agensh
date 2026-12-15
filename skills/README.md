# Skills

We extend the [classic definition of a skill](https://www.anthropic.com/research/equipping-agents-for-the-real-world-with-agent-skills) to multi-agent organizations: an
organization skill is a reusable specification of how to perform a class of tasks
with multiple agents. It consists of organization-wide agent instructions, scripts,
and protocols, together with shared and private resources.

Users can steer the Agensh 1.5 organization through an event-trigger-based skill
interface. Agent-side event triggers fire on agent activity, including the start or
end of an agent session, turn, or tool call. Server-side event triggers fire on
infrastructure events, such as a merge into the Git main branch, a message delivered
on the message interface, or a new entry in the shared context. Currently, Agensh
1.5's reusable instructions, hooks, and helper functions are expressed as skill
functions.

![Organization skills: agent-side events (the start or end of a session, turn or tool call) and server-side events (a merge into Git main, a delivered message, a new shared-context entry) trigger an organization plugin of organization-wide instructions, programmatic functions and additional custom agents, whose output goes to each agent's context and to the Agensh core infrastructure: the shared workspace, message interface and shared context](../demo/skills.svg)

## Directory map

| Path | Responsibility |
|---|---|
| `skills/infra/` | The `SkillConfig` API (`config.py`), the context every hook gets (`context.py`), the event and schedule loop (`runtime.py`), the Docker host that runs skills beside a team's stack (`docker_host.py`, `relay.py`, `acp.py`), an in-memory host for tests (`testing.py`), and the CLI, `python3 -m skills` (`cli.py`) |
| `skills/library/worker.py` | What every worker's session begins with: its role, which the harness reads as its instructions, and its kickoff message |
| `skills/library/deadline.py`, `publish_nudge.py`, `idle_watchdog.py`, `silence_watchdog.py` | Keep workers moving: deadline reminders pinned on the board, a nudge when a turn ends without a board note, a nudge for an idle worker, and an interrupt for a turn silent too long |
| `skills/library/tester.py` | Independent tester agents in containers of their own write a growing test suite; each release runs on `main`, and every worker gets the result |
| `skills/library/ci_gate.py`, `peer_review.py`, `backlog_sync.py`, `issue_guard.py`, `progress_digest.py` | For a team on a real repository with a human owner, as in the software project example: `main` kept passing its CI, peer review before merging, board claims synced to Gitea issues, the run ended when the owner closes issue #1, and a periodic progress digest |
| `skills/library/token_budget.py`, `adaptive_n_agent.py` | Cost control: warnings as the token budget runs low and a stop when it is spent, and a team that shrinks to the work there is: a worker whose claim largely repeats another's is stopped and not replaced |

## Prompts

A skill's texts are at the end of its file (`PROMPTS`). A text is looked up
first in the configuration (`config.prompt(name, text)`), then in the task's
`tasks/<task>/prompts/<name>.txt`, then in the skill. A skill's text can leave
parts to the task: `${WORKER_<NAME>}` in the worker's role is the task's
`worker/<name>.txt`, and `${TESTER_<NAME>}` in the tester's texts its `tester/<name>.txt`.

## Writing a pack

A pack is one Python file that defines `config = SkillConfig(...)`, registers
the skills its runs use with the task's defaults (`register_<skill>(config, ...)`),
defines the containers they work in (`@config.env`), and may add hooks of its
own (`@config.on`, `@config.every`, `@config.at`); start from a pack in `tasks/`.
A file can also build on a pack (`from tasks.programbench.skill_pack import config`)
to change a run's setup, parameters, texts and hooks. ProgramBench's and DeepSWE's
runners both take it from `--skill-config` or `SKILL_CONFIG`, with `SKILL_PARAMS`,
`SKILLS` and `SKILL_DISABLE` for its parameters and selection; a DeepSWE run
configuration can name them too.
`python3 -m skills check --skill-config FILE` validates a pack or such a file,
and `describe` lists its parameters, hooks, prompts and environments.
