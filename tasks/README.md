# Tasks

`tasks/` holds what belongs to one task (a benchmark, or a project of your
own), one directory each: its skill pack, its own prompts, the tools its skills
run, its runner, its part of the team stack (`compose_profile.py`), its task
definitions, and its evaluator. Every task builds on the shared multi-agent
infrastructure in [`core/`](../core/README.md) and on the task-agnostic skills
in [`skills/`](../skills/README.md).

## What a task's directory holds

| Path | What it is |
|---|---|
| `prompts/` | The task's own texts: its briefs, the parts of the skills' texts left to the task (`worker/`, `tester/`), and its own wording of any skill's text ([skills/README.md](../skills/README.md#prompts)) |
| `scripts/` | The task's runner, which launches, runs and scores its runs (shell scripts and a `Makefile` for ProgramBench, `uv run agensh-deepswe` for DeepSWE) |
| `skill_pack.py` | The task's skill pack: one Python file that picks the skills its runs use and sets their defaults, containers and task-specific functions ([skills/README.md](../skills/README.md#writing-a-pack)) |
| the rest | Image layers, host units and configurations, listed in each task's guide ([ProgramBench](programbench/README.md), [DeepSWE-Hard](deepswe/README.md), [software project example](software_project_example/README.md)) |

## Adding a task

Give it a directory here with

- a `skill_pack.py` that registers the skills its runs use
  ([skills/README.md](../skills/README.md#writing-a-pack));
- its prompts in `prompts/`: a `benchmark_brief.txt`, the parts of the worker
  skill's role (`worker/requirements.txt`, `worker/work_cycle.txt`, `worker/delivery.txt`),
  the tester's parts (`tester/<name>.txt`) if its runs have testers, and a file
  for each text its skills render that no skill has, or that it words its own way;
- a `compose_profile.py` (the fields are listed in `DEFAULT_PROFILE` of
  [`core/tools/gen_compose_prod.py`](../core/tools/gen_compose_prod.py)): it
  names its brief;
- a runner in `scripts/`. DeepSWE's (`tasks/deepswe/scripts/`) is the one to start
  from for a Harbor-graded benchmark: its `TeamAttempt` (`attempt.py`) is what an
  attempt does whatever the task, and its `Attempt` (`runner.py`) what is DeepSWE's.

## The software project example

`tasks/software_project_example/skill_pack.py` is an example pack for an
open-ended, repository-backed software project rather than a benchmark: see
[software_project_example/README.md](software_project_example/README.md).
