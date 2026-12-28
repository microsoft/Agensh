# Tasks

| Benchmark | Guide |
|---|---|
| [ProgramBench](programbench/README.md) | Rebuild a program from its compiled binary and its documentation |
| [DeepSWE](deepswe/README.md) | Implement a change in a real repository; one patch, graded on hidden tests by the benchmark's verifier |
| [Terminal-Bench-Science and Terminal-Bench](tbscience/README.md) | Solve a research or engineering task in its own environment; what it names, graded by the task's verifier |

## How a benchmark runs a team

A benchmark's task comes as an image (its files, its toolchain, what the team may and may not reach), so
its team works inside a container. A script there ([`common/entry.py`](common/entry.py)) calls the launcher: `agensh start` starts Gitea,
Mattermost and the board, launches the workers as processes of one unprivileged user and sends them the task as their
kickoff, and `agensh wait` returns when the run has ended.

- **One image for a task, built outside the team.** The team image is the task's image with the skill
  and one harness's command installed (`install.sh`, then the harness from its npm package). It is built
  once for a task and a harness, whatever the team's size: no worker has an image or a container of its
  own, and nothing is built while a team runs.
- **One container for a run.** The whole team, and the services it runs on, are in it. The container is
  on a network of its own. Beside it on that network is the
  model proxy ([`core/proxy/`](../core/proxy/README.md)), which holds the gateway's credential, forwards only the calls
  that carry the run's own key and meters the team's tokens, each worker under its own name.
- **The team works as the skill's does.** The difference is listed here:

  | | Agensh team skill | Agensh team in benchmarks |
  |---|---|---|
  | Main agent | Writes the request, starts the team, watches it and reports | None: a script starts the team |
  | Request | What the user asked for | The task's description (`<benchmark>/task_description.txt`), sent to every worker as it is |
  | Harness's tools | All, but for the ones that wait for a user | A fixed set: no sub-agents, no web tools |
  | Time limit | None, unless the user sets one | The run's length |
  | End | Every worker has retired, or the ones left are idle for 3 minutes; an hour without a sign of life is a failure | The same, or the time is over |
  | Earlier work | A task can be continued | Always a new task |
  | Where it runs | The user's system, with their settings and the Internet | A container without a user's settings; no Internet in ProgramBench and DeepSWE, Internet in Terminal-Bench-Science and Terminal-Bench |

- **The result leaves as files.** The benchmark's entry point in the image exports the team's `main` in
  the form its evaluator takes, before it keeps the run's result, logs and worker archives beside it
  (a record that cannot be copied is said and left out); the runner copies them out when the container
  ends and evaluates on the host.
- **Tasks and results are kept out of the images.** `--tasks-dir` and `--out` are refused inside the directories of this tree
  that every team image is built with: a team would find a task's hidden tests, or another team's result, in its container.

What the benchmarks share is in `common/`:

| Path | Responsibility |
|---|---|
| [`common/skill_pack.py`](common/skill_pack.py) | What the workers of every benchmark run with: the skill's own pack, and the few differences |
| [`common/host.py`](common/host.py) | On the host: builds a team image, and runs a team's container with the model proxy beside it |
| [`common/entry.py`](common/entry.py) | In the container: starts the team with the task's description, waits for its end and keeps the records |
| [`common/docker/install_harness.sh`](common/docker/install_harness.sh) | In an image's build: installs one harness at an exact release |
| [`common/docker/check_harness.py`](common/docker/check_harness.py) | In a new image: checks that the harness takes the pack's settings |

## What a pack sets of the harness

`config.setup(...)` of a pack, or of a file that builds on one (`--skill-config`), may name the workers' `model`,
`reasoning_effort` and budgets; what it leaves out is the harness's own. `image` takes `--skill-config` too: the image
gets the file's harness and release, and is checked with its settings. In a benchmark each harness has the budgets, and
so has the proxy:

| | Claude Code | Codex | Copilot | Pi |
|---|---|---|---|---|
| `prompt_tokens` | the window it compacts in, with `compact_fraction`; alone it counts for a model that Claude Code does not know | the model's context window | the model's prompt limit | the context window, a twentieth of it kept free |
| `compact_fraction` | compacts at this share of it | the same | the same | the same |
| `output_tokens` | its output limit | the proxy's | its output limit; for the Messages API, where it asks for 48,000 whatever it is told, the proxy's | the proxy's |
| `tool_output_bytes` | a command's output, up to 128,000 characters, and the team's tools' | every tool's; Code Mode's through the proxy | a command's output | the team's tools' alone |

`codex_config={'<dotted key>': <value>}` gives the workers' sessions any other setting of Codex's; it takes the place of the
benchmarks' own, which switches its sub-agents off ([`common/skill_pack.py`](common/skill_pack.py)): name that too. And
`agent_models={'worker1': '<model>'}` gives a worker a model of its own.

## Adding a benchmark

Give it a directory here with

- a `skill_pack.py` that builds on [`common/skill_pack.py`](common/skill_pack.py) with what is its task's alone: a run's
  length, settings that its runner reads, testers of its own ([skills/README.md](../skills/README.md#writing-a-pack));
- a `task_description.txt`: the request, which every worker gets as its kickoff. It says what a user would say: what is to
  be done, what is there and what may not be reached or changed, and what is graded and how. How to work in a team is the
  skill's to say, and is not in it;
- a `docker/Dockerfile` for its team image and an entry point for it, and a runner for the host, on `common/host.py` and
  `common/entry.py`. ProgramBench's and DeepSWE's (`docker/Dockerfile`, `team_entry.py`, `runner.py`) are the ones to start
  from. What is a benchmark's own in them is what the team may and may not reach in the image (ProgramBench's reference
  program), what the team's repository and the workers' checkouts start from (a cleanroom's documents; a task's repository
  with its dependencies installed), and the form of the submission (a tree to build; a patch).
