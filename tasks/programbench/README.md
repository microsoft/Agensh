# Agensh on ProgramBench

ProgramBench v6 cleanroom integration for Agensh teams of any size; a one-agent run is a team of one
(`--workers 1`). The team rebuilds a reference program that it can run and cannot read, from the
program's behavior and its documentation. For prerequisites and a walkthrough, see the
[guide](../../agensh/README.md#3-programbench).

## Layout

What every benchmark's runner and entry point do is in [`tasks/common/host.py`](../common/host.py) (the team image's
build, a run's network, model proxy and container) and [`tasks/common/entry.py`](../common/entry.py) (the harness
pointed at the proxy, the team started and waited for); what is ProgramBench's is here.

| Path | Responsibility |
|---|---|
| `runner.py` | On the host: builds a task's team image (`image`), runs a team on the task in one container beside the model proxy (`run`), evaluates the submission with ProgramBench's evaluator (`eval`) and prints its scores and how many of its model calls failed (`report`); `all` does the four, for one task or for several side by side |
| `docker/Dockerfile` | The team image: the task's cleanroom (`programbench/<task>:task_cleanroom_v6`) with the agensh skill installed under `/opt/agensh` and one harness's command ([`tasks/common/docker/install_harness.sh`](../common/docker/install_harness.sh): from its npm package, at an exact release); the reference program moved to `/opt/pbench/executable`, owned by root with mode 0111; the team's own user (uid 10000, in no sudo rule) |
| `docker/eval_docker.sh` | The evaluator's docker command: gives each of its containers a memory limit |
| `team_entry.py` | The image's entry point, in the container: starts the team's repository from the cleanroom's workspace, runs the team (`agensh start`, `agensh wait`), and exports its `main` |
| `submission.py` | Exports a repository's ref as `submission.tar.gz` the way the evaluator takes it: the committed tree, a root `compile.sh` (a default one is staged when the team has none), no root `executable` |
| `score_report.py` | Computes canonical-kept scores from `<task>.eval.json` using ProgramBench's own helpers |
| `skill_pack.py` | ProgramBench's pack: every benchmark's ([`tasks/common/skill_pack.py`](../common/skill_pack.py)) with 6 hours, and testers of its own (off unless a run names them) |
| `task_description.txt` | What the team is asked, which is every worker's kickoff: the reference program, what may be done with it, and how the rebuild is graded |
| `tester.py`, `compare_cases.py` | The testers (`--skills tester`): what ProgramBench gives the [skill](../../skills/library/tester.py), and the runner that records what the reference program does in a suite's cases and compares a build with it |
| `prompts/` | The testers' texts (`tester/`, `tester_coverage.txt`, `tester_gaps.txt`) |

## Quick start

From the repository root, with Python 3.11 or later, the task's cleanroom image on this host and ProgramBench checked out
(`~/programbench`, or `PROGRAMBENCH_REPO`):

```bash
export UPSTREAM_AUTH_TOKEN=...        # the model gateway's credential: it goes to the proxy alone
python3 tasks/programbench/runner.py all --task jgm__pandoc.5caad90 --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --workers 4 --hours 1 --pytest-addopts=--rootdir=.
```

or step by step:

```bash
python3 tasks/programbench/runner.py image  --task jgm__pandoc.5caad90 --harness claude
python3 tasks/programbench/runner.py run    --task jgm__pandoc.5caad90 --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --workers 4 --hours 1 --out out/pbench/pandoc-w4
python3 tasks/programbench/runner.py eval   --task jgm__pandoc.5caad90 --out out/pbench/pandoc-w4 --pytest-addopts=--rootdir=.
python3 tasks/programbench/runner.py report --out out/pbench/pandoc-w4
```

`runner.py <command> --help` lists the options: the team's size and hours, the workers' model and
reasoning effort, the skills and their parameters (`--skills`, `--param`), a file that builds on the pack
(`--skill-config`), a token budget (`--max-tokens`), and the container's limits (`--memory`, `--cpus`,
`--pids`, `--docker-arg`).

`all` takes several tasks and runs them side by side, `--jobs` at a time (default: all of them), each in a
directory of its own (`<out>/<task>`, or `out/pbench/<run>`):

```bash
python3 tasks/programbench/runner.py all --task jgm__pandoc.5caad90 --task php__php-src.c891263 --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --workers 8 --hours 2 --out out/pbench/two --pytest-addopts=--rootdir=.
```

## What a run does

1. `image` builds `agensh-pbench:<task id>-<harness>` from the task's cleanroom. Its first stage (the
   skill's downloads and the harness) is the same for every task and is built once. The build checks that
   the reference program is executable and unreadable for the team's user, and that the skill is installed.
2. `run` asks the gateway for one short answer, creates a Docker network with no route out, starts the model proxy on it (and on the network
   that reaches the gateway, `--upstream-network`), and starts the team's container. In it,
   `team_entry.py` runs the team for the run's hours at most: `task_description.txt` is the request, which every worker
   gets as its kickoff; each worker's model calls carry its own placeholder key (`local-proxy-<worker>`,
   with the run's key), which the proxy replaces with the gateway's credential and meters by.
3. When every worker has retired, the ones that are left have been idle for three minutes, or the run's hours are over (or
   its token budget is spent, with `--max-tokens`), the team is stopped, its `main` is exported, and the container ends.
   The runner copies its output to `<out>/`: `<task>/submission.tar.gz` with `result.json`, `result.md`,
   `chat.json`, `board.sqlite`, `logs/`, `trajectories/` (every worker session's archive) and `skills/`
   beside it; the proxy's token ledger in `usage/`; `team.log` and `proxy.log`. Then it removes the
   containers and the network (`--keep` leaves them; so does an output that could not be copied, for the
   team's container). Interrupted, the runner stops the team first, which exports what it had merged.
4. `eval` runs `programbench eval <out> --filter <task> --image-tag task_cleanroom_v6` in ProgramBench's
   checkout, which writes `<out>/<task>/<task>.eval.json`. Each of the evaluator's containers has at most 128 GiB of
   memory (`--eval-memory`), and as many evaluations run on the host at a time as fit into 80 % of its memory with
   that (`--eval-slots`), whichever runner began them: a rebuild that leaks is ended in its container.
   `--pytest-addopts=--rootdir=.` keeps the hidden tests' names what they are when the team's repository has a
   `pyproject.toml` or a `pytest.ini` ([guide, 3.7](../../agensh/README.md#37-scoring-and-what-a-run-leaves)). `report` prints the raw (CLI) score and the
   canonical-kept one (`score_report.py` says how they differ). Report the canonical-kept score for
   anything compared across runs.

A run that failed (its team could not go on: its workers could not be woken, a service of its kept
stopping, its supervisor was killed) is no result: `run` and `all` end with an error, and nothing is
evaluated. What the team's `main` held then is exported all the same, beside `<out>/<task>/RUN_FAILED`,
which says why; `eval --include-failed` evaluates it, and `report` marks its numbers as no result. A run
whose model gateway had stopped serving it (the last twenty or more model calls in its ledger were all
refused, over five minutes or more) is such a run too, whatever its state.

A worker retires as in any run ([tasks/README.md](../README.md#how-a-benchmark-runs-a-team)): when it can name work that no
peer has claimed, its slot gets a new worker, but for a run's last 15 minutes. So a run may end long before its hours are
over, when the team sees nothing more to do.

## The testers

`--skills tester` adds independent testers to a run: sessions of the run's harness beside the team, with no
account in it, whose tokens are counted with the team's (`team` in the ledger). Every 30 minutes
(`--param tester_interval=20m`)

1. `main` is built as the evaluator builds it, in a directory of its own;
2. a tester starts the next assignment: it runs the reference program and the team's build, which it is
   given without its history and the sources a compiled program does not need, and writes cases, each a script that
   runs the program on inputs of its own. With `--param tester_racers=3` three write at a time and a judge makes one
   suite of theirs;
3. the suite of the last assignment is released: what the reference program does in each case (its exit status, output
   and files) is recorded twice, a case that differs or runs out of time is left out, and the build of `main` is
   compared with the rest. Every worker gets the outcome by direct message, with the names of the cases that fail
   and where the suite is: `sh <suite>/run-cases` compares a worker's own build.

All of this works in the team's container, beside the workers: a run with testers needs room for one more
session for each of them, and for a build and up to eight cases at a time.

## The reference program

In the cleanroom image the reference program is `/workspace/executable`. The team image moves it to
`/opt/pbench/executable` (root, mode 0111) and the team's repository starts from what is left of the
workspace (the documentation and, where the cleanroom has one, the `compile.sh` template), so the
binary is never in the repository. The team runs as a user of its own (`team`, uid 10000): the
cleanroom's `agent` user may run package managers as root, which is a way to root and so to the
binary's bytes, and the team's user is in none of the image's sudo rules. The runner also starts the
container with `no-new-privileges`, so that nothing in it gains privileges, and `runner.py image` checks
both when it has built the image. A root `executable` that the team commits is stripped from the
submission: the evaluator builds it with `./compile.sh`.
