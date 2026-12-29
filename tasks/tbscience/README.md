# Agensh on Terminal-Bench-Science and Terminal-Bench

Integration of Terminal-Bench-Science (Harbor's `terminal-bench-science/terminal-bench-science`) and of Terminal-Bench
(`terminal-bench/terminal-bench`) for Agensh teams of any size; a one-agent run is a team of one (`--workers 1`). A task
is a working directory in an image, an instruction and what it names to be graded; the team's submission is that as its
`main` has it, which the task's own verifier grades in a separate container.

## Layout

| Path | Responsibility |
|---|---|
| `runner.py` | On the host: fetches the pinned tasks (`download`), builds a task's images (`image`), runs a team on the task in one container beside the model proxy (`run`), grades the frozen outputs with the task's verifier (`eval`), prints the scores (`report`); `suite` does all of it for every task at every team size |
| `task.py` | A task as its Harbor package defines it, and what this runner needs of one: its images (the ones it names, or built from `environment/` and `tests/`), a separate verifier, and what is graded |
| `services.py` | The services a task has beside its environment (`environment/docker-compose.yaml`), one set for a run's team: started by Docker Compose on the run's network, and what is graded of them taken out when the team has ended. The team is where the task has its `main`: on that network by this name, or in the network of a service |
| `docker/Dockerfile` | The team image: the task's environment image with the agensh skill and one harness's command, and the team's own user, who has `sudo` |
| `docker/make_workspace.sh` | At image build: the Git repository that the team's `main` and every worker's checkout start from, made of the task's working directory |
| `team_entry.py` | The image's entry point, in the container: runs the team for the task's budget and freezes its outputs |
| `submission.py` | Freezes a commit's graded outputs as `artifacts.tar` and `submission.json` (the commits, each output's files and bytes, the archive's hash) |
| `grading.py` | In DeepSWE's pinned Harbor environment: `download` exports the suite's tasks; `grade` puts an attempt's outputs, and what its services had recorded, in the task's environment (`ArtifactReplayAgent`, no model call), and has Harbor run the task's verifier |
| `skill_pack.py` | The pack: every benchmark's ([`tasks/common/skill_pack.py`](../common/skill_pack.py)), without testers |
| `task_description.txt` | What the team is asked, which is every worker's kickoff: the task's instruction, what there is in the container, and what is graded (`team_entry.py` says that for each task) |
| `configs/tbscience.yaml`, `configs/terminal-bench.yaml` | The suites: ten tasks of Terminal-Bench-Science and 57 of Terminal-Bench, at the dataset's pinned ref |

The scores are made by [DeepSWE's `report.py`](../deepswe/report.py), and what a run does otherwise is as in
[DeepSWE's guide](../deepswe/README.md#what-a-run-does).

## Quick start

From the repository root, with Python 3.11 or later, Docker and `uv`:

```bash
python3 tasks/tbscience/runner.py download      # the ten tasks, into .deepswe/tbscience (no model call)

export UPSTREAM_AUTH_TOKEN=...        # the model gateway's credential: it goes to the proxy alone
python3 tasks/tbscience/runner.py image --task symbolic-regression --harness claude
python3 tasks/tbscience/runner.py run   --task symbolic-regression --harness claude --workers 4 \
    --upstream https://gateway.example --model claude-opus-5.5 --out out/tbscience/symbolic-w4
python3 tasks/tbscience/runner.py eval  --out out/tbscience/symbolic-w4
```

and the suite, two tasks at a time, each with its four teams side by side:

```bash
python3 tasks/tbscience/runner.py suite --harness claude --upstream https://gateway.example \
    --model claude-opus-5.5 --team-sizes 1 2 4 8 --tasks-at-once 2 --out out/tbscience/suite
```

`--trials 3` runs all of it three times, one after another. Terminal-Bench's tasks are fetched with `download --suite tasks/tbscience/configs/terminal-bench.yaml --tasks-dir
.deepswe/terminal-bench`, and `image`, `run` and `suite` take `--tasks-dir .deepswe/terminal-bench`. A suite can be stopped and run again on the same
directory, also with more trials: it goes on with the attempts that are missing.

## What a run is given

| | Default |
|---|---|
| Budget | The task's own (`[agent] timeout_sec`: 8 hours for these tasks); a run ends earlier once every worker has left or the ones that are left have been idle for 3 minutes |
| Resources | One container for the team: the task's own allowance for each worker, and 2 CPUs and 4,096 MiB for the team's services; no more than 80 % of the host's memory. The teams of a suite may be allowed more together than the host has: when its memory runs out, a team's process is ended first |
| Network | The Internet, when the task has it, for the workers' commands; the model gateway through the proxy alone; no web tools in the workers' sessions |
| Rights | The team's user is not root and has `sudo` without a password, as Harbor's agents are root. Where the task's image has its agent be another user, it keeps something from it (a program that may be run and not read): there the team has no `sudo` either, and its checkouts have a link in the place of what that user may not read |
| Submission | What the task names (`artifacts`), as `main` has it at the end: files, a file that is not there being graded as missing; the whole working directory; or its difference from the first commit, which the task's own command takes. What a service has recorded is graded as the service has it |
| Services | One set for the team, whatever its size: every worker reaches the same ones, and the description says so. They have no way out of the run's network, but for one whose network the team shares |
| The task's own program | What a task's image starts beside its agent runs in the team's container, on the original files: the live system that the task is about. The description says that changes of it are made there, and are to be on `main` too. A command that the task has run in that container before the grading is run there; what one would write there as a graded output is not taken (no task of the suites has such a one) |
| Tool servers | The MCP servers that a task gives its agent are every worker's (Copilot alone) |
| Verifier | The task's own, through Harbor 0.24.0, in its separate container |

## The task's working directory and the workers' checkouts

The task's working directory stays as the image has it. The team's repository and every worker's checkout start from
what the image build makes of it:

- its files are the repository's first commit, but for its hidden entries and the files over 10 MiB, which every
  checkout has as links to the task's own (gigabytes of data are shared, and not in Git);
- a Lean project's `.lake` is in every checkout, its packages as a link (they are the team's, since a build writes
  into them): a worker's `lake build` compiles the project's own modules and nothing of Mathlib;
- a graded output outside the working directory is at `_outside/<its path>` in the repository, and the description says so;
- a working directory that is a Git repository of its own is the team's repository, with its history; what it keeps out
  of Git (`node_modules`) is in every checkout as a copy.

A worker's packages installed with pip are its own (`PYTHONUSERBASE`). What the team installs is not in the verifier's
container, which has the graded outputs and nothing else of the run.
