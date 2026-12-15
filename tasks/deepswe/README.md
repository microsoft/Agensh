# Agensh on DeepSWE-Hard

This runner keeps Agensh's Gitea, Mattermost, shared context, and equal-peer
collaboration. One team submits one integrated patch from Gitea `main`; nothing
is committed on a worker's behalf. The patch and its Git tree are frozen before
shutdown. One worker is a team of one: it runs on the same stack as a larger
team, and there is no other way to run a single agent.

Default DeepSWE-Hard benchmark profile and task controls (see also the
end-to-end walkthrough in [REPRODUCE.md](../../REPRODUCE.md#4-part-ii-deepswe-hard-experiments)):

| Setting | Default |
| --- | --- |
| Dataset | `datacurve/deep-swe-1-1` at `sha256:5affcd534fd90ac85d202d4c63f8b35ddc942140afdd5d60014a21365440a2f5` |
| Tasks | Exact ten names in [deepswe-hard.yaml](configs/deepswe-hard.yaml) |
| CLI/model | Copilot CLI, its latest release when the plan is made (`copilot_version` names another); `gpt-6.2-sol` |
| Provider/context | OpenAI-compatible BYOK (Responses API); high; 272,000 prompt tokens; web tools disabled |
| Team sizes | 1, 2, 4 |
| Repeats | Five attempts of the one-agent team (`single_trials`), three per larger team size (`team_trials`) |
| Load | At most 16 active agent workers: 16 teams of one, eight pairs, or four teams of four |
| Budget/resources | From each pinned task: 5,400 seconds, two CPUs, 8,192 MiB per worker |
| Start | The clock starts with the services ready; workers then start on the wake-up ramp |
| Verifier | Harbor 0.24.0, official separate verifier; task limit 1,800 seconds |
| Submission | One committed patch per run, including binary changes |

Once the services are ready, the runner opens Gitea issue #1 with the task brief,
starts the clock and writes the run's clock and Mattermost IDs to
`data/control/run.json`. It then starts each worker and its router in turn,
waits for both to be healthy and sends that worker the kickoff (`New task. ` and
the brief) by direct message, at least the run's stagger (`wake_schedule`, below)
after the previous worker's start, so the ramp is inside the budget. A worker that
retires is replaced by a new session on a new account, whose first message is the
same kickoff with the brief the runner recorded (issue #1's body only when there is no record); no session is replaced in the last 15 minutes, and a replacement that
retires within 10 minutes of its kickoff is not replaced again. With the tester
skill (below), a test release that `main` fails reopens every slot closed that
way at once, each with a new session and the kickoff, so the team is back to
its size; none is reopened in the last 15 minutes. A dropped connection or a
harness failure keeps the session.

A team gets no idle nudges or continuation prompts and does not stop early: it
idles between event-driven turns until the deadline. Reminders at 15 and 5
minutes remaining are pinned on the shared board by the `deadline` skill and
start a turn for any idle worker. Mattermost notices reach agents untruncated.
These policies are recorded in `runtime.json`. Agent and model settings are
identical across team sizes, and every team has its task channel
(`deepswe-task`), whatever its size.

### Options (off by default)

- `subnet_pool: "<CIDR>"` names where the stacks' networks come from: every attempt of a
  `run` or a campaign takes three /24 networks from it (default `10.240.0.0/12`), clear of
  Docker's existing networks and the host's routes; planning refuses a pool smaller than a
  /22. A campaign with a pool of its own also gets its own inference lock: campaigns with
  disjoint pools (and port ranges) can then run at the same time. Without it, one campaign
  runs at a time. An attempt's /24 holds a team of at most 122 workers: planning refuses a
  larger one.
- `deadline_seconds` replaces every task's own budget; the task brief then states
  the budget exactly when it is an hour or less.
- `wake_schedule` spaces the workers' wakes: seconds apart, by the minute of the ramp
  each range holds for (an end left out is open), such as the default
  `{"30": [null, 60], "3": [61, null]}`, 30 seconds apart in the first hour and 3
  after it ([`core/common/wake_schedule.py`](../../core/common/wake_schedule.py)). The
  ranges must cover every minute from 1 on; planning refuses one that does not.
- `worker_memory_mb: <MiB>` caps the memory of each worker and of each skill's agent,
  which is otherwise the task's own allowance (8 GiB for the DeepSWE tasks). It is for
  a host that cannot give every active worker that much: a build or a test that needs
  more than the cap is killed inside its worker, so results under a cap are not those
  of the task's own conditions. `runtime.json` records the limit in use. In an
  8-worker run of 12 tasks, `2048` was too little for effect's project type-check
  (`tsc -b`) and for oxvg's release build; `4096` was enough for both.

### Harness skills

A team is its workers and nothing else that takes part in the work. What the
harness does around their loop is a set of
[harness skills](../../skills/README.md), which `skills` in the run
configuration names. The skills are the same for every task, each with its own
texts; DeepSWE's defaults for them are in its pack, [`skill_pack.py`](skill_pack.py),
and its parts of their texts in [`prompts/`](prompts/). Without the key a team
has the main method's:

| Skill | In a run |
|---|---|
| `deadline` | Pins the reminders at 15 and 5 minutes remaining on the shared board; an idle worker gets a turn to read them |
| `publish_nudge` | Asks a worker whose turn left nothing on the board, once and as its next prompt, whether it has something to publish |

`"skills": []` runs the workers alone: they still begin with the worker skill's
role and kickoff, which every run has and `skills` does not select. A
configuration can name others, each by its name, with the parameters it changes
(by the parameter's own name, such as `landing_left` or `tester_racers`, or
without the skill's name in front of it, such as `racers` for `tester`):

```json
"skills": ["deadline", "publish_nudge", {"name": "tester", "params": {"racers": 2}}]
```

| Skill | In a run |
|---|---|
| `tester` | Independent testers write cases from the task; each release runs them on `main` and sends every worker a review of the failing ones (below) |
| `silence_watchdog` | Ends a turn that has shown no activity for 30 minutes and tells the worker why |
| `idle_watchdog` | Asks a worker that has been idle for 30 minutes with nothing queued to look for more work |
| `adaptive_n_agent` | Checks each worker's CLAIM against the others' earlier claims with a one-shot agent, and terminates, without a replacement, a worker whose claim largely repeats one of them |

As ProgramBench's scripts do, `download` and `plan` also take the skill settings
from the caller: `--skill-config FILE` or `SKILL_CONFIG` (relative to the checkout),
`SKILL_PARAMS`, `SKILLS` and `SKILL_DISABLE`, which the configuration can name as
`skill_config`, `skill_params`, `skills` and `skill_disable`. A setting named in
both places must agree, and `prepare`, `run` and `campaign` refuse ones the plan
does not have. A run that names no selection has the skills its skill config has
on, so `tester_enabled=true` among the parameters adds the tester.

Skills run for every team size, a team of one included. Planning loads and
validates the skill config (DeepSWE's pack `tasks/deepswe/skill_pack.py`, or the file `skill_config`,
`--skill-config` or `SKILL_CONFIG` names), records the selection in the plan, and records in each attempt's `worker/`
what a worker's session begins with, as the attempt's skills write it: the role
(`prompts/agents.md`), the kickoff (`prompts/kickoff.txt`) and what the skills tell
the workers about themselves (`briefs.md`), hashed with the briefs. The runner
copies these where each worker's entrypoint reads them (`data/skills/shared/`,
mounted at `/opt/skills`), starts the skill
runtime when the clock starts (`python3 -m skills run --config
data/skills/run.json`, its output in the attempt's `skills.log`), reads `main` at
the deadline and then stops the runtime. A skill runtime that dies during a run is
recorded in `status.json` (`skills_exits`) and started again once; it resumes
from its saved schedule.

**The tester skill.** The skill is the one every task uses (`skills/library/tester.py`); what a case is and
how `main` is checked is DeepSWE's, in [`skill_pack.py`](skill_pack.py). DeepSWE has no
reference program, so its testers write cases from the task: a case is a
directory `cases/<area>/<name>/` with `case.json` (a command and the grounds it
rests on in the task or in what the repository already does) and `files/`, the
test files it needs. A tester is an agent of the skill: one harness session in a
container of its own, with the task's repository at the base commit in `/app`,
the task's text, and a network on which the model proxy is the only service. It
has no account, cannot reach the team's repository, board or chat, and never
sees the workers' `main`. Its texts are the tester skill's, with DeepSWE's parts
of them in [`prompts/tester/`](prompts/tester/). With `racers` above 1, that many testers
write at the same time, each from its own angle, and a judge makes one suite of
what they wrote.

| Parameter | Default | Meaning |
|---|---|---|
| `interval` | `25min` | A release this often, from the clock's start; an assignment lasts until the next one |
| `cutoff` | `10min` | No release this close to the end |
| `racers` | `1` | Testers writing at the same time |
| `case_limit`, `suite_limit` | `3min`, `10min` | How long one case and the whole suite may take |
| `judge_limit` | `6min` | The judge's share of an assignment when testers race |
| `recheck` | `10min` | How long a check of `main` serves the workers that start after it |
| `on_push` | `false` | Also check `main` when it moves, for the worker whose commit moved it |

**Releases.** At each release time when the suite has a case, the cases run on
`main` at its commit, in a networkless container of the worker image with the
task's limits ([`tester/run_cases.py`](tester/run_cases.py): each case's
files are put in place without replacing a file the repository has, its command
runs from the repository root, and it passes when the command exits 0). The
failing cases run a second time, and once on the base commit. Every worker then
gets a message with the suite's place (`/opt/skills/tester/release-<n>`, which
it reruns with `bash <suite>/run-cases` from its repository root) and a
review of every failing case: its grounds, command and output, whether it failed
both times, and whether it fails on the base commit too
([`tester/review.py`](tester/review.py); also saved as
`/opt/skills/tester/report-<n>-<commit>/REVIEW.md`). The review is not
reviewed: each case is its tester's reading of the task. A release that `main`
fails reopens the slots closed by quick retirement. A worker session that starts
after a release gets the review of `main` as it stands by then; a check of the
same commit is shared.

**Records.** `data/skills/` keeps the runtime's state and schedule
(`state.json`, `schedule.json`), each run's presented texts and each agent's
prompt, reply, ACP transcript and saved sessions (`runs/`), the released suites
and reports (`shared/`), and the agents' files (`artifacts/`); the runtime's
log is the attempt's `skills.log`. The status records how the runtime ended and
how often each skill ran. The sessions of the skills' agents are a `skills`
usage entry; `summary.json` lists their cost per attempt as `skills_cost_usd`.

## Layout

| Path | Responsibility |
|---|---|
| `scripts/` | The runner, a Python package on pinned Harbor (`pyproject.toml`, `uv.lock`; `uv run agensh-deepswe <command>`); [below](#the-runner-scripts) |
| `skill_pack.py` | DeepSWE's skill pack: the skills its runs can use with their defaults, the tester's containers, and how a suite is released and run on `main` |
| `prompts/` | DeepSWE's own texts: its parts of the worker's role (`worker/`) and of the tester's texts (`tester/`), and its briefs |
| `tester/` | What the tester's containers run: `run_cases.py` runs a suite's cases on a repository (released with every suite, with `run-cases`, with which a worker reruns the suite: `bash <suite>/run-cases` from its repository root), and `review.py` writes the workers' review of a release |
| `compose_profile.py` | DeepSWE's part of the team stack rendered by [`core/tools/gen_compose_prod.py`](../../core/tools/README.md) |
| `docker/` | The worker image layer over a task's image (`Dockerfile`, `deepswe_entrypoint.sh`) |
| `configs/` | The suite (`deepswe-hard.yaml`) and an example run configuration |

### The runner (`scripts/`)

| Module | Responsibility |
|---|---|
| `cli.py` | The commands: `download`, `plan`, `prepare`, `run`, `evaluate`, `report`, `campaign` |
| `tasks.py` | Reading the run configuration and the pinned tasks, freezing the inputs in `plan.json` and rendering each attempt's prompts; no model calls |
| `settings.py` | Reading and validating a run configuration, the skills selection, harness settings, plan sealing and verification |
| `prepare.py`, `images.py` | Building the shared service images and each task's worker image, and pinning their identities |
| `runner.py` | DeepSWE's `Attempt`: how a task is named, seeded and turned into a submission; runs the attempts |
| `attempt.py` | `TeamAttempt`: one team on one task. Renders the stack from the compose profile, brings up the services, seeds the repository, starts the clock and the skill runtime, wakes the workers on the ramp, pins the submission at the deadline, collects usage and tears down. One worker is a team of one |
| `campaign.py` | Staggered chains of attempts, with grading overlapping inference |
| `networks.py` | Private subnets for the stacks that run side by side |
| `services.py` | A minimal JSON client for the team's Gitea and Mattermost, with diagnostics that never hold a credential |
| `evaluate.py`, `grading.py`, `harbor.py` | Grading one frozen patch per attempt through pinned Harbor (`harbor.py` replays it to the official verifier, with no model calls): once per submission, one grading at a time, errored gradings repeated |
| `state.py` | An attempt's state (`pending`, `running`, `exported`, `failed`, `interrupted`) and the rows a report is made of: only an attempt that finished and was graded has a result |
| `usage.py` | Token usage and cost from the harnesses' session logs and the model proxy's log |
| `report.py` | The summary: one submission per team, ungraded attempts kept explicitly |
| `util.py` | Hashing, atomic JSON, prompt rendering, and the scrubbed environments for Compose, the skill runtime and the runner's own Git |

Planning, preparation, inference, grading and reporting are separate commands; every input is frozen in
`plan.json` before any model call, and no attempt is retried or reused.

## Prepare inputs and review prompts

Use the Linux Docker host and memory slice described in [REPRODUCE.md](../../REPRODUCE.md).
The runner uses the existing `pbench.slice` for the whole stack while applying the
DeepSWE task's smaller per-worker limits. Docker Compose v2 and `uv` are required.
Run the commands below from this folder, `tasks/deepswe`; `uv sync` installs the project in
editable mode and needs Python 3.13 or later. Shared harness code is read
from the repository root.

```bash
uv sync --frozen
cp configs/deepswe-run.example.json configs/deepswe-run.local.json
```

Edit the local JSON's absolute `tasks_dir`, fresh `run_dir`, and `model_env_file`.
Other relative paths resolve against that JSON's directory (a `.json` file is read
as JSON, anything else as YAML). Keep downloaded tasks and run state under
`.deepswe/` or outside the checkout: `.deepswe/` and `configs/*.local.*` are
ignored by Git and kept out of every image build's context by the repository's
`.dockerignore`. A checkout that is not a Git repository (a release archive) can
plan too: the plan records the sources' hashes, and no commit.
Default image tags include content hashes and do not replace existing Agensh
image tags.

The experiment model environment file must be mode 600 and contain:

```dotenv
UPSTREAM=http://docker-reachable-host:EXPERIMENT_PORT
UPSTREAM_AUTH_TOKEN=your-experiment-credential
UPSTREAM_AUTH_STYLE=bearer
```

`UPSTREAM` is the gateway's base URL, and containers must be able to reach it.
The harness's request path is appended to it: `/responses` for Copilot with the
`openai` provider (end `UPSTREAM` with `/v1` if the gateway serves
`/v1/responses`), `/v1/responses` for Codex, and `/v1/messages` for Claude Code
and for Copilot with the `anthropic` provider. Use
`UPSTREAM_AUTH_STYLE=x-api-key` when the endpoint requires Anthropic API-key
authentication; `bearer` is the default gateway style. The model proxy holds the
upstream credential; workers receive a local placeholder. Benchmark inference
requires an explicitly configured credential file and never discovers or reuses
ambient GitHub or debug tokens.

Download and verify the pinned task definitions, then create a plan:

```bash
uv run agensh-deepswe download --config configs/deepswe-run.local.json
uv run agensh-deepswe plan --config configs/deepswe-run.local.json
```

Both commands make **no model calls**. Download records package refs and file
hashes in `tasks_dir/dataset-lock.json`. Planning checks this lock, renders prompts
for every attempt, and writes a private `plan.json`. It can also inspect local
tasks without a download lock, but inference requires the verified lock.

DeepSWE's own texts live in [`tasks/deepswe/prompts/`](prompts/): its parts of the
worker's role (`worker/`: its requirements, its work cycle and what it delivers) and
of the tester's texts (`tester/`), and its briefs; the rest are the skills' own,
in their files ([skills/README.md](../../skills/README.md#prompts)). Rendered
copies are in `run_dir/<task>/n<N>/trial-<repeat>/`: in `prompts/` the task's
briefs with the attempt's values (`task_brief.txt`, and `benchmark_brief.txt`, the
brief the role carries), in `worker/` what the attempt's skills begin a worker's
session with (the role with DeepSWE's parts in it, `prompts/agents.md`, the
kickoff, `prompts/kickoff.txt`, and the skills' briefs, `briefs.md`). Review them
before inference. The runner puts `worker/` where the attempt's skills share their
files (`/opt/skills/prompts/agents.md` in a worker), each worker's container
mounts the brief, its entrypoint puts the two together, and the bridge fills the
Mattermost team and channel IDs into it.
The kickoff is the worker skill's `New task. ${TASK_BRIEF}`, unless the skill
config changes it, and reaches each worker only by direct message. Planned copies
remain unchanged; the run checks them against the plan's hashes before it starts,
and records the brief's and kickoff's hashes in status. A plan made before
`worker/` was recorded cannot be run: make a fresh one.
The task instruction uses Harbor's normal leading-canary removal and otherwise
stays verbatim. Hidden tests and `solution/` are never mounted in agent containers.

Source, task, and prompt changes invalidate the plan. After reviewing or changing
templates, use a fresh run directory and generate another plan. This prevents a
run from silently mixing prompt versions.

Build shared services and per-task workers:

```bash
uv run agensh-deepswe prepare --run-dir /absolute/path/to/new/deepswe-run
```

Preparation makes **no model calls**. It checks each official image's base commit
and tracked files, builds the harness and MCP tooling on that image, verifies the
CLI version and supported CLI flags without network access, and records resolved
image IDs in `prepared.json`. Dependencies and toolchains from the task image
remain available to Agensh's non-root worker.
Build logs are private run artifacts. This phase may download images and packages.

## Inference and official evaluation

After prompt review, inference is an explicit separate command:

```bash
uv run agensh-deepswe run --run-dir /absolute/path/to/new/deepswe-run
```

`--workers 1`, `--workers 2`, or `--workers 4` selects preplanned team sizes.
Use `--workers 1 2 --paired` to run a team of one and a two-agent team together
for each task/repeat. Set both trial counts to the same value when pairing. Both
teams wait for their counterpart's setup and share one start time and deadline.
The worker cap applies to their combined size, so a cap of 16 permits five
concurrent pairs (15 agent workers).
Only one new Agensh DeepSWE inference job runs at a time. Team sizes run separately
with the same active-worker cap unless `--paired` is selected. There are no automatic trial retries or reused
attempt directories. Task setup and image installation precede the inference
clock; model initialization and queueing are inside it. The clock starts before
worker 1 starts and later workers follow one at a time, each once the one before
it and its router are healthy and at least the wake schedule's stagger after its
start (by default 30 seconds in the first hour of the ramp, 3 after it), so the
ramp is charged to the shared budget and later
workers start with earlier workers' claims on the board. Each team's coordination services
(Gitea, Mattermost, MySQL, board, identity service, model proxy) consume host
resources besides its workers', also for a team of one. Each job shares one
external network for its model proxies, while every attempt has separate private
networks.

### Campaigns

`campaign` runs chains of tasks side by side and grades while it infers. For two
five-task groups with eight repeats of the one-agent team and one run of each
2-, 4- and 8-agent team per task, plan with `workers: [1, 2, 4, 8]`,
`single_trials: 8`, `team_trials: 1`, and `max_active_workers: 44`, then launch:

```bash
uv run agensh-deepswe campaign --run-dir /absolute/path/to/run --stagger-seconds 300 --evaluation-workers 4
```

This creates 22 independent chains covering 110 submissions. Each chain runs its
five tasks sequentially, submits a finished task for background grading, and
starts its next inference task without waiting for grading. Starts are spaced
five minutes apart. The suite's tasks are split into groups of five consecutive
tasks (two for ten tasks, four for twenty), and each team size gets one chain per
group and repeat; `--chain-length N` makes groups of N instead (the last group has
the tasks left over when N does not divide the suite), so fewer chains
run at once (for a model endpoint with a low request rate limit). With
`--rotate-repeats` each repeat runs its group from one task later than the repeat
before (the second from the group's second task, the third from its third), so the
repeats of a task do not run it at the same time. **Every chain
is active at once**, so `max_active_workers` must cover the sum of all chains'
team sizes: with groups of five on the ten-task suite that is twice the sum of
`workers` weighted by their trial counts (for the defaults `workers: [1, 2, 4]`,
`single_trials: 5`, `team_trials: 3`: 2 × (5×1 + 3×2 + 3×4) = 46). The campaign
manifest records the task groups, chain order, scheduled start times, and private
subnet allocations. Chain state is in `chains/<id>/status.json` and aggregate
progress in `campaign-status.json`. There are no automatic inference retries, and
no campaign restart into existing attempt state.

To replace attempts that failed before their inference started (a stack that did
not come up) while the campaign's other chains continue, create a fresh checkout
and plan with exactly the team sizes to replace, the same tasks, model settings,
budgets and prompts, and new run paths and ports. After preparing it, run
`campaign --run-dir NEW_RUN --recover-from ORIGINAL_RUN`. Every original attempt
of those team sizes must have failed with no inference started, no submission
and no recorded usage; the chains being replaced must have stopped; and the
recovery may not exceed the original peak worker cap together with the chains
still running. Recovery has its own lock and manifest (`recovery.json` in the
original run); the original failure records remain intact. A campaign can have
only one recorded recovery.

### What a run does around the workers

The model proxy forwards server-sent events as they arrive. Consecutive text,
thinking or tool-input fragments of one content block that arrive together are
merged into one event, which loses nothing, and bursts are paced: after 500
events it forwards at most 2,000 per second (`SSE_EVENTS_PER_SECOND`,
`SSE_EVENT_BURST`). A slow gateway can release a whole answer at once, and a
burst of that size overflows Copilot's ACP event stream and loses the turn; a
stream arriving at model speed is never delayed. Copilot sends `max_tokens:
32000` on every Messages request whatever it is configured with, so the proxy
raises it to `max_output_tokens` (128,000, the model's limit). If the gateway
refuses the raised value with a 400 naming `max_tokens`, the request is resent
with Copilot's own value. The proxy also logs the usage the gateway reports for
each call: a `usage` line for a Messages call, a `usage-responses` line for a
Responses call (its input count includes the tokens read from cache, so the two
are kept apart). Every proxy log line is written whole and stamped with UTC
time, and each streamed call records its time to response headers, time to
first byte, duration and longest wait on the upstream (`max_gap`), so stalls can
be timed from the proxy log alone. The ACP bridge uses buffered
pipe reads and watches Copilot's native log with Linux inotify. If Copilot reports
an ACP event-stream overflow or a session-lock timeout, the bridge immediately
disconnects that session so its router reconnects; historical error logs do not
trigger another reset. A router resumes a turn the agent had already
started with a recovery notice instead of replaying its events. DeepSWE runs have
no silence watchdog by default: the routers set no limit on a quiet turn, and
`silence_watchdog` is not among the main method's skills. A silent tool run or a
stalled model stream is not a hung session. Copilot returns from a shell command
after 600 s on its own, and the model proxy closes a stalled stream so Copilot
retries it. All recovery time is inside the task budget.

Workers' Git setup in `/app` runs as root, once per container, and is handed back
to the worker user, so agents fetch and commit in the task workspace; a container
that restarts keeps its checkout. Sessions start in `/app`, so they see the
repository's own instructions. The team instructions stay in `/work/AGENTS.md`,
and for each worker account the bridge installs them where the harness reads
instructions in any directory (Copilot: `/opt/agensh-instructions`, loaded through
`COPILOT_CUSTOM_INSTRUCTIONS_DIRS`; given `/work` instead, Copilot also listed
`/work/AGENTS.md` as a file to read, and nearly every worker read the
instructions a second time). When a worker retires, its successor starts on
current `main` in the same `/app`; files the task image installed there as
ignored files, such as `node_modules` or `target`, are kept. Workers start their
harness through the shared entrypoint (`core/agent/entrypoint.sh`) with the
configuration's settings: for Copilot, the provider and wire model, the effort
flag and `--no-remote` as the prepared CLI names them, `--model`, and web tools
denied. A Gitea merge refused with
HTTP 405 while Gitea re-checks the PR after `main` moves is retried after 2, 4
and 8 seconds before the agent sees an error. A PR create for a branch Gitea
does not have, and a merge refused with HTTP 409, come back with the next step
appended to Gitea's error.

Worker images disable Cargo's automatic cache cleanup
(`CARGO_CACHE_AUTO_CLEAN_FREQUENCY=never`). Workers are offline, and the cleanup
would delete every crate the task image fetched but had not used for months.

At the deadline the runner pins the team's `main` (before it stops the skill
runtime) and exports `git diff --binary --full-index BASE HEAD` as `model.patch`,
with its record in `submission.json`. The runner's own Git ignores the
operator's global and system configuration. Later commits and shutdown work do
not enter that submission. It then saves each worker's uncommitted `/app` state
under `worktrees/<service>/`: the working tree including untracked files as
`worktree.patch` against the base, each stash as `stash-N.patch`, and Git status.
These are diagnostics and are never graded; the worker's repository is not
written. It then stops routers/workers, verifies shutdown
archives, and retains native session logs. The stack is then removed with its
anonymous volumes, whatever those steps found; their errors are in the status.

An attempt ends as `exported` or `failed` (`status.json`). Reading `main` at
the deadline is tried four times, over about 50 seconds (`export_retries` in the
status counts the retries). One that fails after its clock started, or whose
export failed every time, keeps what the team had merged as a partial submission
(`partial_submission` in the status); it stays `failed` and is not silently
retried. An attempt whose runner was killed stays in an unfinished status; its
status records the runner process, so `evaluate` and `report` see that it is
`interrupted` and will never finish. An attempt whose submission was pinned at
the deadline stays `exported` when only its teardown failed; the teardown error
is in its status and the runner exits non-zero.

Grade the frozen submissions through Harbor:

```bash
uv run agensh-deepswe evaluate --run-dir /absolute/path/to/new/deepswe-run
uv run agensh-deepswe report --run-dir /absolute/path/to/new/deepswe-run
```

The evaluator's `PatchReplayAgent` makes no model calls. It checks the source
patch checksum, applies it to the official base in a fresh Harbor environment,
checks that the Git tree matches the frozen submission, and commits it for the
task's official collect hook. Harbor then runs the official separate verifier
with its original limits, tests, and grading logic. Evaluation is sequential and
does not overlap inference unless invoked separately by the operator. Harbor's
process must itself have Docker access: the configurable Agensh `docker` command
prefix (`sudo -n docker` by default) does not change Harbor's Docker executable,
so the user who runs `evaluate` or `campaign` needs to be able to run `docker`.

Only `exported` attempts are graded. A failed or interrupted attempt's partial
submission is graded only with `evaluate --include-failed`, as a diagnostic: it
never counts as that attempt's result. A grading that ended in an error, or that
a killed evaluator left running, is put aside (`evaluation.<status>-<time>.json`,
with the status `error` or `running`) and repeated by the next `evaluate`; a
graded result is final.

Harbor trial artifacts are under each attempt's `harbor/evaluation/`. These are
patch-replay trials. Actual agent trajectories are the per-session records and
verified HOME/workspace shutdown archives under `data/trajectories/<worker>/`.
Shutdown archives leave out `/app`'s Git-ignored files, the task image's
dependencies and build output such as Rust's `target/`, which would otherwise
add gigabytes per worker.
`runtime.json` (settings and policies), `status.json` (lifecycle, clock and
usage), `submission.json`, `evaluation.json`, and the run's `summary.json`
connect the two phases and record the submission unit.
The board writes its notes to `data/board-lifecycle/<board>.jsonl` once the workers have stopped (`status.json`
`board_lifecycle` names the file, or says why there is none). `data/` also keeps the accounts the stack issued,
readable by root only
(`data/tokens/`, `data/identities/`): they stopped working with the stack, and
no file of an attempt holds the gateway credential. Look through an attempt
directory before publishing it.

Reporting counts one reward per Agensh run and sums every worker's usage/cost.
It deduplicates usage IDs and uses the locked local LiteLLM price map (a model
it lists under a provider prefix, such as `anthropic.claude-opus-5-5`, is found
too); missing usage/prices remain unknown. A model the map does not list (the
default `gpt-6.2-sol`, in the locked release) is priced by the run
configuration's `prices`, US dollars per million tokens of each class
(`{"input": 2, "cached_input": 0.2, "cache_write": 2.5, "output": 10}`, say),
and is unknown without them. Costs are estimates from recorded model
calls. A harness records no usage for a call whose stream failed part-way and was
retried; such Messages calls are added from the proxy's log as a separate
`egress-proxy` usage entry, with the output the gateway had counted before the
failure. Raw official partial-test diagnostics are retained. Negative grader
sentinels, missing results, and errors stay ungraded; failed and interrupted
attempts are errors, not zeros; incomplete repeats do not receive a complete
accuracy estimate. `report` prints one row per team size (resolved, ungraded and
failed counts, accuracy, latency and cost per submission); `summary.json` also
holds every planned attempt, per-task accuracy, repeat statistics, and pass@k
over the one-agent team's trials.
