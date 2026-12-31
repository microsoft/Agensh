# Skills

We extend the [classic definition of a skill](https://www.anthropic.com/research/equipping-agents-for-the-real-world-with-agent-skills) to multi-agent organizations: an
organization skill is a reusable specification of how to perform a class of tasks
with multiple agents. It consists of organization-wide agent instructions, scripts,
and protocols, together with shared and private resources.

Users can steer the Agensh organization through an event-trigger-based skill
interface. Agent-side event triggers fire on agent activity, including the start or
end of an agent session, turn, or tool call. Server-side event triggers fire on
infrastructure events, such as a merge into the Git main branch, a message delivered
on the message interface, or a new entry in the shared context. Currently, Agensh's
reusable instructions, hooks, and helper functions are expressed as skill
functions.

![Organization skills: agent-side events (the start or end of a session, turn or tool call) and server-side events (a merge into Git main, a delivered message, a new shared-context entry) trigger an organization plugin of organization-wide instructions, programmatic functions and additional custom agents, whose output goes to each agent's context and to the Agensh core infrastructure: the shared workspace, message interface and shared context](../demo/skills.svg)

## Directory map

| Path | Responsibility |
|---|---|
| `skills/infra/` | The `SkillConfig` API (`config.py`), the context every hook gets (`context.py`), the event and schedule loop (`runtime.py`), the host of a team on this system (`native_host.py`, `acp.py`: the team's services, the workers' event files, and a skill's own agents as sessions of the run's harness), and the CLI, `python3 -m skills` (`cli.py`) |
| `skills/library/worker.py` | What every worker's session begins with: its role, which the harness reads as its instructions, and its kickoff message, which carries the user's request. In every run |
| `skills/library/adaptive_n_agent.py` | The adaptive team size (experimental, off unless a run names it): the team goes on with a fresh worker for every one that retires, whatever it said was left to do, and a worker whose claim largely repeats another's is stopped and not replaced. So a team is as large as there is different work to claim, up to the size it started with. A claim counts while its claimer is on it, and for good once something was finished under it; work that was claimed and given up is free. The last open slot closes when its worker names nothing left to do, and one whose replacement found nothing within ten minutes closes too; give such a run a time limit all the same (`--hours`) |
| `skills/library/recruit.py` | A team that grows as its workers find work (experimental, off unless a run names it and gives it a limit: `--skills recruit --param recruit_max_workers=8`). A worker that finds a piece of work nobody is on writes a board note that begins with `RECRUIT:`, with what a newcomer has to know in its detail. The launcher then adds one worker, as `agensh add` does, and that worker's kickoff points to the note. One is added while there are fewer workers than the limit, those of the start among them; one that has left makes room. In the last 15 minutes of a run with a time limit nobody is added. When nobody is added, or the one that was cannot be started, a note on the board says so. A note is answered once: to ask again, a worker writes another. The limit is for what is asked for so: `agensh add` and the testers' `tester_reopen_on_fail` add workers whatever it is. A benchmark's container has the memory for the team it starts with: give its runner `--memory` for the size the team may grow to |
| `skills/library/deadline.py`, `publish_nudge.py`, `idle_watchdog.py`, `silence_watchdog.py` | Keep workers moving: deadline reminders, which interrupt every worker as a message from the user does, in a run with a time limit (`landing_left`, 15 minutes, and `final_left`, 5 minutes, before its end; with `deadline_on_board=true` they are pinned on the board instead; with `tell_time=false` neither they nor the kickoff say when the run ends), a nudge when a turn ends without a board note, a nudge for an idle worker, and an interrupt for a turn silent too long |
| `skills/library/peer_review.py`, `backlog_sync.py`, `progress_digest.py` | For a team on a real repository: peer review before merging the paths a run names (globs, or a directory; a file that is moved counts under both of its names), board claims synced to Gitea issue assignees, and a periodic progress digest in the task channel (of the run's own work: a continued task's first digest begins at the run's start), which mentions the run's human owner when it has one (`--param human=<name>`) |
| `skills/library/ci_gate.py` | `main` keeps passing its full suite. The run names the commands that tell whether the repository is in order (tests, a build, a script that looks at documents or data): `main_checks` run on `main` whenever it moved, `pr_checks` on every pull request, which merges only once they pass. The skill runs them itself, on fresh checkouts, with bash and as you, and reports them as commit statuses. A run whose team has finished ends once the suite has run on the last `main`. While `main` fails, whoever broke it is told first and later everybody, and only pull requests titled `[fix-main] ...` merge, for an hour at most (`lift_after`) |
| `skills/library/issue_guard.py` | The goal as an issue: the skill opens `Goal: ...` with the request in it (in a run with `task_issue`, issue #1 is the goal), and closing it ends the run. With an owner (`--param human=agensh-admin` is you) only the owner's closing counts, and with `fixed_length=true` nobody's does. A run that goes on with a task closes the goal of the run before it |
| `skills/library/tester.py` | Independent testers beside the team, sessions of the run's harness with no account in it: every `tester_interval` (30 minutes) they get the request and a checkout of `main` and write cases, commands that check something of the repository (`skills/library/cases/`); the suite is then run on `main`, and every worker gets the failing cases, each with whether it failed on the commit the task started from too. `tester_racers=3` has three write at once and a judge make one suite of theirs. They use tokens of their own, beside the workers'. A team that has finished waits for them: they may write for `tester_last_limit` (10 minutes) more at most, and their last suite is run on `main` as the team left it; a note on the board, which the run's result has, says how it stands. If cases fail, workers that are still there get them, and with `tester_reopen_on_fail=true` as many new workers are brought in as have left (not in a run's last 15 minutes, once for a commit of `main`, three times in a run at most). In a run whose workers' checkouts began as copies of another (`agensh start --workspace-from`) a checkout of `main` has what is installed there too, for this skill and for `ci_gate`. A benchmark may have cases of its own kind: ProgramBench's compare the team's build with the reference program ([`tasks/programbench/tester.py`](../tasks/programbench/tester.py)) |
| `skills/library/token_budget.py` | Cost control for a run whose model calls pass the model proxy: warnings as the token budget runs low and the end of the run when it is spent |

## Which skills a run has

The agensh skill's own pack ([`agensh/skill/skill_pack.py`](../agensh/skill/skill_pack.py)) turns on the worker skill
alone, and a run names any other by its name:

```bash
agensh start --harness claude --task api-limits --request-file request.md --hours 4 --skills deadline,publish_nudge
agensh start ... --skills peer_review --param 'review_paths=["src/core/**"]'
agensh start ... --skills ci_gate,tester --param 'main_checks=["make test"]' --param 'pr_checks=["make lint"]' --param tester_interval=20m
```

A benchmark's pack turns on what its runs use ([`tasks/programbench/skill_pack.py`](../tasks/programbench/skill_pack.py),
[`tasks/deepswe/skill_pack.py`](../tasks/deepswe/skill_pack.py), [`tasks/tbscience/skill_pack.py`](../tasks/tbscience/skill_pack.py)).

In general a run's skills are its pack's own and the ones named for the run (`--skills`), without the
ones the pack leaves off:

- the pack's own are the ones its setup names, `config.setup(skills=[...])` (`skills=[]`: none, as the
  skill's own pack has it). A pack that names none in its setup has the skills it registers as on
  (`register_<skill>(config)` without `enabled=False`, and its own hooks);
- `config.setup(disable_skills=[...])` leaves skills off, whoever named them;
- `config.for_task('<task>', skills=..., ...)` sets any setup field for one task alone: the task of that
  name, or the id a run is given with `agensh start --task-id` (a benchmark's runner gives its own id of
  the task).

`agensh start` resolves this once and starts the run's skills with it (`<run>/skills/run.json`), and
`python3 -m skills check --skill-config FILE` lists what a pack's own selection comes to. A skill that
is named for a run (`--skills`) and would do nothing in it is refused at the start: one the pack leaves
off, one whose parameters turn every hook of it off, `deadline` in a run without a time limit, and `token_budget` in
one that names no model proxy's token count (`--usage-url`).
The run's skills are a process of their own beside the team (`python3 -m skills run`, which the launcher
starts): they read the workers' events and the team's services, and act through the board, the chat and
the identity service. A worker that is added to the team while it works (`agensh add`) is in `run.json` from
then on, and among a hook's `ctx.workers` at the process's next look.

## Prompts

A skill's texts are at the end of its file (`PROMPTS`). A text is looked up
first in the configuration (`config.prompt(name, text)`), then in the pack's
prompt directories (`agensh/skill/prompts/<name>.txt`, `tasks/<task>/prompts/<name>.txt`),
then in a run's own (`agensh start --prompts <dir>`), then in the skill. A skill's text can leave
parts to the task: `${WORKER_<NAME>}` in the worker's role is the pack's
`worker/<name>.txt` (its requirements, its work cycle, what it delivers).
`python3 -m skills prompt <name> --skill-config FILE --partial` renders one, with what a
run fills in left as `${NAME}`. A prompt
directory that is not there is an error, not an empty one: its texts would be
missing without a word.

## Writing a pack

A pack is one Python file that defines `config = SkillConfig(...)`, registers
the skills its runs use with the task's defaults (`register_<skill>(config, ...)`),
and may add hooks of its own (`@config.on`, `@config.every`, `@config.at`) and
the directories its own agents work in (`@config.env`); start from
[`agensh/skill/skill_pack.py`](../agensh/skill/skill_pack.py). A file can also build on a pack
(`from agensh.skill.skill_pack import config`) to change a run's setup, parameters,
texts and hooks: give it to a run with `agensh start --skill-config FILE`
(the benchmarks' runners take `--skill-config` too).
`config.setup(harness_tools='all')` gives the workers all of their harness's own tools, sub-agents included,
as the agensh skill's pack does; a pack that says nothing has the reduced set of the benchmarks.
`config.setup(direct_messages='interrupt')` has a direct message from a peer end its reader's turn, and a post
in the channel the turn of each worker it mentions with `@`, as that pack and the benchmarks' do; otherwise a direct message
is shown in the result of the reader's next call of a team tool, and a post waits for the turn's end. What a
skill posts itself (`ctx.chat`) ends no turn; what it tells the team (`ctx.tell`) ends every worker's, as `agensh tell` does. The role's parts
`worker/direct_messages` and `worker/mid_turn` say which it is.
`config.setup(agent_models={'worker1': '<model>'})` has the workers it names run a model of their own in the place of
the team's; whoever takes the slot of one that retires has it too. `codex_config={'agents.enabled': False}` adds settings of Codex's own
to the workers' sessions, by their dotted keys.
`board_edits=True` lets the workers change and delete notes on the shared context board, which else only grows
([core/board-service](../core/board-service/README.md)); the role says so in the parts `worker/board` and
`worker/board_edits`.
`task_issue='${TASK}'` (the issue's title; `${TASK}` is the task's id) has the launcher open issue #1 with the request in it
before any worker is woken, as 1.5 did, and the role then says that it is the task (`worker/gitea`). The kickoff carries
the request all the same. A pack's `benchmark_brief` may have the request in it, too (`${TASK_BRIEF}`): it is then in every
worker's instructions.
`replace_retired='always'` replaces every worker that retires before a run's last 15 minutes, as 1.5 did, and not only one
that names more work; with `quick_retirement_seconds=600` a replacement that retires within ten minutes of its kickoff is
not replaced again. The `retire` tool and the role (`worker/session_lifecycle`) then have 1.5's words by themselves:
`config.prompt_variant(name, variant, <field>=<value>)` gives a prompt another's text in a run with that setting.
[`agensh/skill/repository_example.py`](../agensh/skill/repository_example.py) builds on the agensh skill's pack so,
for a team on a real repository: `ci_gate`, `peer_review`, `issue_guard` and `backlog_sync` together, a human owner
who has the last word on the goal and on protected paths, and a rule of its own in the workers' role. Copy it and put
your project's commands and paths in.
`python3 -m skills check --skill-config FILE` validates a pack or such a file,
and `describe` lists its parameters, hooks, prompts and environments.

A hook can end the run: `ctx.request_stop(mode='finalize', reason=...)` ends it as `done`, with its
result, as a run that reached its time limit ends (the token budget does this when the budget is spent);
`mode='pause'` ends it as `stopped`, as a run its user stopped.

A hook can add a worker: `ctx.add_worker(kickoff, limit=<n>, once=<what for>)` adds one as `agensh add` does, while there are
fewer than `n` and before a run's last 15 minutes, and returns its name. The worker's kickoff ends with `kickoff`, and the same
`once` again adds no other. When none is added, the `SkillError` says why; when one is added and then cannot be started, the launcher says so on
the board.

A hook of `team.finished` (`@config.on('team.finished', within=<duration>)`) runs when the team has finished and the run
would end: every worker has retired, those that are left are idle, or the goal was closed (`request_stop(..., finished=True)`).
The run ends once the hook has run, or `within` has passed; one that returns `True` has given the team more to do (a direct
message, `ctx.reopen_workers()`), and the run goes on. A run that reaches its time limit, is stopped or has spent its
budget does not wait for it.
