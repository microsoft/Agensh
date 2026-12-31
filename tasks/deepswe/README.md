# Agensh on DeepSWE

DeepSWE (v1.1, Harbor's `datacurve/deep-swe-1-1`) integration for Agensh teams of any size; a one-agent
run is a team of one (`--workers 1`). A task is a real repository at a base commit and an instruction;
the team's whole submission is one patch, its `main` against the base commit, which the benchmark's own
verifier grades on hidden tests. For prerequisites and a walkthrough, see the
[guide](../../agensh/README.md#4-deepswe).

## Layout

| Path | Responsibility |
|---|---|
| `runner.py` | On the host: fetches the pinned tasks (`download`), builds a task's team image (`image`), runs a team on the task in one container beside the model proxy (`run`), grades the frozen submission with the benchmark's verifier (`eval`) and prints the scores (`report`); `all` does the last four for a task, `suite` for every task at every team size |
| `task.py` | A task as its Harbor package defines it (`task.toml`, `instruction.md`), and what this runner needs of one: a prebuilt image with the repository at `/app`, no network, the separate verifier |
| `docker/Dockerfile` | The team image: the task's own image with the agensh skill installed under `/opt/agensh` and one harness's command; the team's own user (uid 10000), to whom the image's home, toolchains and caches are handed; `/app` kept as it is, and not the team's to change |
| `docker/workspace_python.py` | At image build: what the task's image installed from `/app` in development mode (`pip install -e`) is made to follow a session's own checkout; the build checks that it does |
| `team_entry.py` | The image's entry point, in the container: starts the team's repository from `/app`'s history at the base commit, runs the team for the task's budget with every worker's checkout a copy of `/app` (`agensh start --workspace-from /app`, `agensh wait`), and freezes its `main` |
| `submission.py` | Freezes a commit as `model.patch` (`git diff --binary --full-index <base> <head>`) and `submission.json` (the base and head commits, the head's tree, the patch's hash) |
| `grading.py` | In the pinned Harbor environment: `download` resolves the suite's dataset and exports its tasks; `grade` replays an attempt's patch in the task's image (`PatchReplayAgent`, no model call) and has Harbor run the task's official verifier |
| `report.py` | The scores of attempts: resolved over graded, accuracy, pass@k for the one-agent team, latency, tokens, and cost when prices are given |
| `skill_pack.py` | DeepSWE's pack: every benchmark's ([`tasks/common/skill_pack.py`](../common/skill_pack.py)) with testers of its own (off unless a run names them) |
| `task_description.txt` | What the team is asked, which is every worker's kickoff: the task's instruction with the repository, the base commit and the budget, what there is in the container, and what is graded |
| `prompts/` | What its testers are told in other words than the skill's (`tester/`, `tester_coverage.txt`) |
| `configs/deepswe-hard.yaml` | The suite: the ten DeepSWE-Hard tasks, at the dataset's pinned ref |
| `pyproject.toml`, `uv.lock` | The pinned environment `grading.py` runs in: Harbor 0.24.0 |

## Quick start

From the repository root, with Python 3.11 or later, Docker and `uv`:

```bash
python3 tasks/deepswe/runner.py download        # the ten tasks, into .deepswe/tasks (no model call)

export UPSTREAM_AUTH_TOKEN=...        # the model gateway's credential: it goes to the proxy alone
python3 tasks/deepswe/runner.py all --task termenv-preserve-ansi-resets --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --workers 4
```

or step by step:

```bash
python3 tasks/deepswe/runner.py image  --task termenv-preserve-ansi-resets --harness claude
python3 tasks/deepswe/runner.py run    --task termenv-preserve-ansi-resets --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --workers 4 --out out/deepswe/termenv-w4
python3 tasks/deepswe/runner.py eval   --out out/deepswe/termenv-w4
python3 tasks/deepswe/runner.py report --out out/deepswe/termenv-w4
```

and the suite, every task at every team size:

```bash
python3 tasks/deepswe/runner.py suite --harness claude --upstream https://gateway.example \
    --model claude-opus-5.5 --team-sizes 1 2 4 --trials 3 --single-trials 5 --jobs 4 \
    --out out/deepswe/hard
```

`runner.py <command> --help` lists the options: the team's size and the run's budget, the workers' model
and reasoning effort, the skills and their parameters (`--skills`, `--param`), a file that builds on the
pack (`--skill-config`), a token budget (`--max-tokens`), and the container's limits (`--memory`,
`--cpus`, `--pids`, `--docker-arg`).

## What a run does

1. `image` pulls the task's image when it is not on this host and builds
   `agensh-deepswe:<task>-<harness>` on it. Its first stage (the skill's downloads and the harness) is
   the same for every task, and the same as ProgramBench's: it is built once. The build then checks, in
   a container of the image, that the team's user is not root and cannot become it, that `/app` is at
   the task's base commit with no change and is not the team's to change, that the skill is installed,
   that what the image installed in development mode follows a session's checkout, and that the harness takes
   the settings of the run's pack.
2. `run` asks the gateway for one short answer, creates a Docker network with no route out, starts the model proxy on it (and on the network
   that reaches the gateway, `--upstream-network`), and starts the team's container, with the task's own
   allowance of CPUs and memory for each worker and a share for the team's services. In it,
   `team_entry.py` starts the team's repository from the history of `/app` and runs the team for the
   task's budget at most (`--budget` names another): `task_description.txt` is the request, which every worker gets as
   its kickoff; every worker's checkout starts as a copy of `/app`; each worker's model calls carry its
   own placeholder key (`local-proxy-<worker>`, with the run's key), which the proxy replaces with the
   gateway's credential and meters by.
3. When every worker has retired, the ones that are left have been idle for three minutes, or the budget is over (or the
   token budget is spent, with `--max-tokens`), the team's `main` is taken as it is at that moment, the team is stopped,
   and the container ends. The runner copies its output to `<out>/`: `model.patch` and
   `submission.json`; the run's own records in `team/` (`result.json`, `result.md`, `chat.json`,
   `board.sqlite`, `logs/`, `skills/`, and `trajectories/`, every worker session's archive);
   `new_test.patch`, when the workers pushed tests of their own to the branch `new_test`; the proxy's
   token ledger in `usage/`; `team.log` and `proxy.log`. It writes `attempt.json` (how the run went, and
   its tokens), and removes the containers and the network (`--keep` leaves them; so does an output that
   could not be copied, for the team's container). Interrupted, the runner stops the team first, which
   freezes what it had merged; an attempt whose model gateway had stopped serving it (its last twenty or
   more model calls were all refused, over five minutes or more) is recorded as failed.
4. `eval` grades the submission once, in the pinned Harbor environment
   (`uv run --project tasks/deepswe`): Harbor starts the task's own image, `PatchReplayAgent` applies
   the patch to `/app` at the base commit and checks that the tree is the one the team had, and Harbor
   runs the task's official verifier on it, in the verifier's own container. `<out>/evaluation.json` has
   the grade (the reward, 0 or 1) and `<out>/harbor/` Harbor's own records. A grading that ended in an
   error is repeated by the next `eval`. Nothing here calls a model.
5. `report` prints one row for each team size and a line for each attempt, and writes
   `<out>/summary.json`.

A worker retires as in any run, and says whether anything is left to do: a worker that names something is
replaced by a new one on the current `main`, but for the run's last 15 minutes.

## The task's checkout and the workers'

A task's image has the task's repository at `/app`, at the base commit, with its dependencies installed
and whatever its build left there (`node_modules`, `target`, ...), none of which is in Git. The team works
in one container, so its workers cannot each have `/app`:

- **The team's repository** starts from a clone of `/app`: the task's history up to the base commit, as
  the image has it. The submission is the difference from the base commit to the team's `main`.
- **Every worker's checkout** starts as a copy of `/app` itself, with everything in it
  (`agensh start --workspace-from /app`), and is then taken to the team's `main`. What Git ignores in it
  stays when a worker retires and another takes its slot.
- **`/app` stays as the image has it.** It is root's, and the team cannot change it.
- **Python packages installed from `/app` in development mode** (`pip install -e`, which the Python
  tasks' images do) name `/app` in the image's `site-packages`: unchanged, a worker's tests would import
  the code in `/app` and not the code it is changing. The image build rewrites the two forms such an
  install takes, a `.pth` line that is a directory under `/app` and setuptools' `__editable__` finder,
  so that a process of a worker's session takes the package from that worker's checkout
  (`AGENT_WORKSPACE`, or the checkout the process runs in), and any other process from `/app` as before
  ([`docker/workspace_python.py`](docker/workspace_python.py)). `runner.py image` fails when a rewritten
  install does not resolve into a copy of the checkout; what else in the image points into `/app` is
  listed in the build's output and left as it is.
- **What a worker installs for itself with pip is its own.** The image's Python packages are root's, so
  a `pip install` by a worker falls back to the user's directory, which the workers would share: a
  project installed there in development mode would take every worker's imports to one worker's
  checkout. Each worker's sessions have a user directory of their own, beside the checkout
  (`PYTHONUSERBASE`), unless the image has packages in the home's own.
- **The home, the toolchains and their caches are the team's, and shared.** The task's image works as
  root in `/root`, where its toolchains and caches are (`~/.cargo`, `~/go`, `~/.cache`, ...); the team
  image hands that home to the team's user, so that the team builds and tests with what the image
  installed. The workers are processes of that one user: they share the home, the caches and the
  container's ports. A build in a worker's checkout starts from what the image built in `/app`; where
  the build system's cache goes by the checkout's path, it compiles the repository's own code once more
  (Go does, Cargo does not), and the dependencies stay built.

## The testers

`--skills tester` adds independent testers to a run: sessions of the run's harness beside the team, with no
account in it, whose tokens are counted with the team's (`team` in the ledger). They have the task and the repository
at the base commit, with what the task's image installed, and not the team's work, and write cases of the
[skill's own kind](../../skills/library/tester.py): a command, the test files it needs and its grounds in the task. Every 25
minutes until 10 minutes before the end the suite is run on `main`, the failing cases a second time and on the base commit,
and every worker gets each failing case with its grounds and output by direct message. A release that `main` fails brings back as many
workers as have left (`tester_reopen_on_fail`), but for the last 15 minutes. The testers and the
runs of their cases work in the team's container and share its CPUs and memory (`--cpus` and `--memory` give it more).

## What a run is given

| | Default |
|---|---|
| Tasks | The ten of [`configs/deepswe-hard.yaml`](configs/deepswe-hard.yaml), from `datacurve/deep-swe-1-1` at its pinned ref |
| Budget | The task's own (`[agent] timeout_sec`: 5,400 seconds for these tasks); the clock starts when the team's services and the workers' checkouts are ready |
| Resources | One container for the team: the task's own allowance for each worker (2 CPUs and 8,192 MiB for these tasks) and 2 CPUs and 4,096 MiB for the team's services; no more than 80 % of the host's memory; `--cpus` and `--memory` name others (`0`: no limit) |
| Network | None but the model proxy; no web tools in the workers' sessions |
| Start | The workers are woken one after another, 30 seconds apart (`--wake-schedule`), inside the budget |
| Skills | None but `worker`, as for a user's team ([tasks/README.md](../README.md#how-a-benchmark-runs-a-team)) |
| The end | When every worker has retired, when the ones that are left have been idle for 3 minutes, or when the budget is over; after an hour without a sign of life the run has failed |
| Submission | One patch for a run: the committed difference from the base commit to the team's `main` at the end of the budget, binary changes included; nothing is committed on a worker's behalf |
| Verifier | The task's own, through Harbor 0.24.0, in its separate container |

## Scores

`runner.py report --out <directory>` reads the attempts under the directory: itself (`run`, `all`), or a
suite's `<task>/n<N>/trial-<k>/`.

- Only an attempt that finished (`attempt.json`: `exported`, its run came to its end: every worker
  left, its time was over, or its token budget was spent) and was graded has a result, the verifier's
  reward of 0 or 1. An attempt that failed (its run could not go on, or was stopped from outside) is an
  error, not a zero: what it had merged is kept (`model.patch`), is graded only with `eval
  --include-failed`, and is never its result.
- For each team size: the resolved attempts over the graded ones; the **accuracy**, the mean over the
  trials of each trial's resolved share (unknown while an attempt of a trial is ungraded); the mean
  latency and tokens per submission, and with `--prices input=..,cached_input=..,cache_write=..,output=..`
  (US dollars per million tokens) their cost. `summary.json` also has each task's accuracy, the
  attempts, and for the one-agent team **pass@k** over its trials of a task.
- The last column and each attempt's line give the skills the run was asked for (`--skills`, and
  `token_budget` with `--max-tokens`; `none` if there are none) and, for a file given with
  `--skill-config`, the first eight hex digits of its SHA-256 (`unknown` if the attempt has no copy of
  it). `mixed` marks a team size whose attempts differed in either, as when a `suite` is resumed with
  other `--skills`. Its scores, latency and tokens still cover all its attempts. `not recorded` means
  an attempt has no readable record; `possibly mixed` means the records do not tell whether the requests
  differed. A skill that was asked for may not have run. Parameters (`--param`) are not compared.
- `suite` and `all` exit with 1 when a grading ended in an error, and `all`, as `run`, when the attempt
  failed; a failed attempt of a `suite` is counted in its report and is no error of the suite.
- `suite` leaves an attempt that is there alone, whatever became of it: to run one again, remove its
  directory. An attempt that was interrupted, whose runner was stopped before it recorded the attempt
  (no `attempt.json`), is run anew by the next `suite` on the same directory: what it left is kept
  beside it as `trial-<k>.interrupted-<time>`, and its containers and network are removed. An attempt
  that another runner is running is left to it.
