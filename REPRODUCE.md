# Reproducing Agensh Experiments

> **Version used for reproduction:** Agensh 1.5, tag [`v1.5`](https://github.com/microsoft/Agensh/tree/v1.5), commit
> [`b1b4a11e67d5dae759240b56c2babbbbf1344f73`](https://github.com/microsoft/Agensh/commit/b1b4a11e67d5dae759240b56c2babbbbf1344f73).
> This guide is for that version: later ones do not have all of its scripts and settings. Check it out first:
>
> ```bash
> git clone --branch v1.5 https://github.com/microsoft/Agensh
> cd Agensh
> ```

This single document provides complete, self-contained instructions to reproduce
the **ProgramBench** and **DeepSWE-Hard** experiments with
Agensh teams of any size. A one-agent run is a team of one on the same stack as a
larger team; there is no separate single-agent mode. It includes quick end-to-end
smoke walkthroughs and full benchmark protocols so you can reproduce every step
without consulting any other document.

Run commands from the repository root unless a step explicitly changes into
`tasks/deepswe`. Record the repository revision, benchmark
evaluator revision, Docker image digests, and configuration files for every experiment.

## Contents

1. [Architecture & Repository Layout](#1-architecture--repository-layout)
2. [Shared Host Prerequisites](#2-shared-host-prerequisites)
3. [Part I: ProgramBench Experiments](#3-part-i-programbench-experiments)
   - [Install ProgramBench](#31-install-programbench)
   - [Credentials & Model Proxy Routes](#32-credentials--model-proxy-routes)
   - [Build Shared & Per-Task Images](#33-build-shared--per-task-images)
   - [Quick Smoke Walkthrough (4 Workers, 1 Hour on Pandoc)](#34-quick-smoke-walkthrough-4-workers-1-hour-on-pandoc)
   - [Single-File Skill Config & Steering](#35-single-file-skill-config--steering)
   - [Full Multi-Task Team Run & Multi-Harness Runs](#36-full-multi-task-team-run--multi-harness-runs)
   - [One-Agent Runs](#37-one-agent-runs)
   - [Monitoring, Canonical Scoring & Recovery](#38-monitoring-canonical-scoring--recovery)
   - [Reference Runs: Team Sizes at 96 Worker-Hours with Claude Opus 5.5 (xhigh) and GPT 6.1 Sol (high)](#39-reference-runs-team-sizes-at-96-worker-hours-with-claude-opus-55-xhigh-and-gpt-61-sol-high)
4. [Part II: DeepSWE-Hard Experiments](#4-part-ii-deepswe-hard-experiments)
   - [Install DeepSWE Runner & Credentials](#41-install-deepswe-runner--credentials)
   - [Quick Smoke Walkthrough (Single-Task or Batch Team Smoke)](#42-quick-smoke-walkthrough-single-task-or-batch-team-smoke)
   - [Full DeepSWE-Hard Comparison Across Team Sizes](#43-full-deepswe-hard-comparison-across-team-sizes)
   - [Steering DeepSWE via Skills & Options](#44-steering-deepswe-via-skills--options)
   - [Official Harbor Evaluation & Reporting](#45-official-harbor-evaluation--reporting)
   - [Reference Runs: Team Sizes 1-8 on 20 Tasks with Claude Opus 5.5 (xhigh)](#46-reference-runs-team-sizes-1-8-on-20-tasks-with-claude-opus-55-xhigh)
5. [Experimental Conditions & Reference Notes](#5-experimental-conditions--reference-notes)
6. [Security, Support & Contributing](#6-security-support--contributing)

---

## 1. Architecture & Repository Layout

Agensh is organized into three levels, one top-level directory each:

| Directory | Role |
|---|---|
| `core/` | Shared multi-agent infrastructure: worker runtimes & ACP adapters for Copilot, Pi, Codex, and Claude Code (`core/agent/`), shared context board (`core/board-service/`), per-worker event router (`core/mini-router/`), identity service (`core/secret-service/`), model proxy and egress filter (`core/proxy/`), Compose project directory (`core/docker/`), and stack/prompt generators (`core/tools/`) |
| `skills/` | Task-agnostic steering: the building infrastructure (`skills/infra/`: the single-file Python skills config handler `config.py`, the runtime `runtime.py`, the Docker host backend `docker_host.py`), and the skills built on it, one per file with its own texts (`skills/library/`: `worker.py` for what a worker's session begins with: the role that has the instructions for the infrastructure's tools, and the kickoff; `deadline.py`, `publish_nudge.py`, `idle_watchdog.py`, `silence_watchdog.py`, `tester.py` for independent testers, `adaptive_n_agent.py`, which stops a worker whose CLAIM repeats another's, and `ci_gate.py`, `peer_review.py`, `backlog_sync.py`, `token_budget.py`, `issue_guard.py`, `progress_digest.py`, which the software project example uses). It holds no benchmark's files |
| `tasks/` | What belongs to one task, one directory each: ProgramBench (`tasks/programbench/`), DeepSWE-Hard (`tasks/deepswe/`) and a software project example (`tasks/software_project_example/`). A task's directory has its skill pack (`skill_pack.py`: which skills its runs use, their defaults, and the task's part of the tester), its own prompts (`prompts/`: its parts of the worker role in `prompts/worker/` and of the tester's texts in `prompts/tester/`, its briefs, and its own wording of any skill's text), the tools its skills run (`tester/`), its runner (`scripts/`), stack profile, and evaluator |

Terminology: a **team** is a group of collaborating **agents** (peers); **worker**
refers to one agent's runtime container and router pair. Workers communicate
through Gitea (repository & PRs), Mattermost (messaging: a task channel and
direct messages, for every team size), and the shared context board
(`board-service`). All harness behavior around the workers' loop —
prompts, deadline reminders, watchdogs, and sidecar tester agents — is steered
by a single Python skills configuration file.

---

## 2. Shared Host Prerequisites

Both benchmarks require a Linux host with:

- **Docker Engine** and **Docker Compose v2**
- **systemd** with **cgroup v2**
- Host tools: `bash`, `make`, `python3` (3.11.4 or later for ProgramBench and the skills runtime, whose suite collection uses tar's extraction filters; DeepSWE's Harbor runner uses a `uv`-managed Python 3.13), `git`, `curl`, `jq`, `envsubst` (`gettext-base`), `flock`, and [`uv`](https://docs.astral.sh/uv/)
- **Passwordless `sudo`** (`sudo -n`) for Docker and container-owned data directories. For DeepSWE, the user who runs the evaluation also needs Docker access without `sudo` (membership of the `docker` group): Harbor calls `docker` itself.

### Install host memory slice and reboot guard (once per host)

Install the cgroup memory cap (`pbench.slice`, 80% RAM, no swap, `TasksMax >= 120000`)
and boot-time cleanup unit (`pbench-reboot-guard.service`), replacing `/path/to/agensh`
with this repository's absolute path:

```bash
sudo cp tasks/programbench/docker/pbench.slice /etc/systemd/system/
sed "s|/path/to/agensh|$PWD|g" tasks/programbench/docker/pbench_reboot_guard.service \
  | sudo tee /etc/systemd/system/pbench-reboot-guard.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable pbench-reboot-guard.service
```

Verify both units before running experiments:

```bash
systemctl show -p TasksMax pbench.slice          # must be >= 120000 (or infinity)
systemctl is-enabled pbench-reboot-guard.service # must print enabled
```

On a shared host, keep a guard that is already installed only if it is this
release's: `systemctl cat pbench-reboot-guard.service` names the script it runs,
and the launcher's preflight warns when that script predates the `agensh` names
(a guard from an earlier revision stops only its `omcgitea-*` stacks). Otherwise
install it from this checkout as above; neither step restarts Docker or stops
other experiments. The reboot guard stops running `agensh-*` Compose projects on
boot while retaining their data (`PBENCH_GUARD_DRY_RUN=1` previews its scope).
Every benchmark's stack runs in `pbench.slice`.

### Host-loopback model APIs (only if your gateway listens on `127.0.0.1`)

Containers cannot reach a host loopback listener through their own `127.0.0.1`.
If your model gateway listens only on `127.0.0.1`, start the model proxy
on the Docker bridge address (`ip -4 addr show docker0`) as a forwarding relay:

```bash
UPSTREAM=http://127.0.0.1:8000 LISTEN_HOST=172.17.0.1 LISTEN_PORT=8000 \
UPSTREAM_RETRY_ATTEMPTS=1 python3 core/proxy/model_proxy.py
```

Leave `UPSTREAM_AUTH_TOKEN` unset on this relay so the experiment's own egress
proxy supplies the credential. Point your experiment's upstream URL to
`http://172.17.0.1:8000`.

---
## 3. Part I: ProgramBench Experiments

ProgramBench experiments run on ProgramBench's `task_cleanroom_v6` images and
support four single-agent backends: **Copilot** (the default), **Pi**, **Codex**
and **Claude Code**. Each runs its latest release unless you name one
(`--harness-version` or `HARNESS_VERSION`): the latest is looked up when images
are built and when a profile is generated, which records the exact version, and
a launch runs its profile's release. This tree was last run with Copilot
`1.0.124`, Pi `1.8.0`, Codex `0.174.0` and Claude Code `2.1.341`; if a newer
release fails an image's harness check, name one of these. Every run is a team
on one Compose stack; a one-agent run is `WORKERS=1` ([3.7](#37-one-agent-runs)).

### 3.1 Install ProgramBench

Install ProgramBench separately (release validation used v1.2.5 at the pinned commit below):

```bash
git clone https://github.com/facebookresearch/ProgramBench.git /path/to/programbench
git -C /path/to/programbench checkout 27f02157c785f8da3647aa6dbbe6b9137f99f10e
uv sync --project /path/to/programbench --frozen
export PROGRAMBENCH_REPO=/path/to/programbench
```

Sync blobs for every task you plan to run (and pull its `task_cleanroom_v6`
image, mapping `__` to `_1776_`):

```bash
uv run --project "$PROGRAMBENCH_REPO" programbench blob sync jgm__pandoc.5caad90
sudo docker pull programbench/jgm_1776_pandoc.5caad90:task_cleanroom_v6
```

Supported task IDs (`PBENCH_TASK_TABLE` in `tasks/programbench/scripts/lib_setup.sh`):
`jgm__pandoc.5caad90`, `gromacs__gromacs.665ea4c`, `universal-ctags__ctags.243595e`,
`php__php-src.c891263`, `ffmpeg__ffmpeg.360a402`, `typst__typst.88356d0`,
`bellard__quickjs.d7ae12a`, `danmar__cppcheck.0a5b103`, `alecthomas__chroma.8d04def`,
`ast-grep__ast-grep.dde0fe0`, `duckdb__duckdb.bdb65ec`, `johnkerl__miller.8d85b46`,
`nukesor__pueue.8b9d6fe`, `osgeo__gdal.0847f12`, `osgeo__proj.75d455c`,
`samtools__samtools.aa823b5`, `stathissideris__ditaa.f2286c4`, `tinycc__tinycc.9b8765d`,
`tstack__lnav.ee34494`, `doxygen__doxygen.966d98e`. Without `TASKS`, image builds,
profile generation and the launcher all use the five tasks of the paper
configuration ([3.6](#36-full-multi-task-team-run--multi-harness-runs)), and
`HOURS` defaults to 6. `HOURS` is a number of hours (`6`, `0.5`) or a duration as
the skill config's `hours` takes one (`90m`, `1h`); the launcher refuses anything else
before it starts a stack.

### 3.2 Credentials & Model Proxy Routes

Store your model gateway credentials in `~/.pbench-upstream.env` (mode `600`):

```bash
cat > ~/.pbench-upstream.env <<'EOF'
LLM_UPSTREAM=https://your-gateway.example
LLM_UPSTREAM_TOKEN=replace-with-your-bearer-token
EOF
chmod 600 ~/.pbench-upstream.env
```

`LLM_UPSTREAM` is the gateway's base URL. The per-stack `egress-proxy` container
injects `LLM_UPSTREAM_TOKEN`; workers receive only a local placeholder and cannot
access external networks. Export `UPSTREAM_AUTH_STYLE=x-api-key` (or `api-key`)
before profile generation for a gateway that does not take `Authorization: Bearer`.

Model API route mapping (the harness's request path is appended to `LLM_UPSTREAM`):

| Harness | Request path |
|---|---|
| Copilot (OpenAI Responses, the default) | `/responses` |
| Pi, Codex | `/v1/responses` |
| Claude Code, and Copilot with `COPILOT_PROVIDER_TYPE=anthropic` | `/v1/messages` |

If your Responses gateway serves only `/v1/responses`, Copilot needs `/v1` in its
base URL: change the profile's line to
`ANTHROPIC_BASE_URL=http://egress-proxy:4180/v1` after generating it (this path
is kept when the profile is regenerated). The launcher's preflight probes the
exact URL the profile's harness will request and logs it.

For Claude Code when the gateway expects a different wire model name, export
`UPSTREAM_ANTHROPIC_MODEL` and optionally `MESSAGES_MAX_TOKENS` before profile
generation. For Copilot against an Anthropic Messages gateway, export
`COPILOT_PROVIDER_TYPE=anthropic`, `COPILOT_PROVIDER_WIRE_MODEL`,
`COPILOT_EFFORT_FLAG` (`--effort` or `--reasoning-effort`), and
`COPILOT_NO_REMOTE_FLAG_ENABLED` before profile generation.

### 3.3 Build Shared & Per-Task Images

Build the five shared infrastructure images from the repository root (the identity
service is built from `core/`, the others from their own directories):

```bash
sudo docker build -f core/agent/Dockerfile.base        -t agensh-agent-base:pbench     core/agent/
sudo docker build -f core/mini-router/Dockerfile       -t agensh-mini-router:local     core/mini-router/
sudo docker build -f core/board-service/Dockerfile     -t agensh-board:local           core/board-service/
sudo docker build -f core/secret-service/Dockerfile    -t agensh-secret-service:local  core/
sudo docker build -f core/docker/bootstrap/Dockerfile  -t agensh-bootstrap:local       core/docker/bootstrap/
```

Every launch builds the bootstrap and identity-service images again from the
checkout (the stack's Compose file has their build contexts, and the launch
runs `docker compose up --build`), so a stack always runs this checkout's
versions of those two. The others are used as built here: the preflight checks
that the router's and the board's images were built from this checkout's
sources as they are now (each image records the sources it was built from, so
a rebuild that Docker serves from its cache passes, and an image built before
images recorded them is judged by its creation time).

Revisions before this release called the images, the Compose projects, the
database and the paths inside the containers `omcgitea`; images built from one
of them are not this release's, so build them again under the new names. The
reboot guard also stops the `omcgitea-*` stacks such a revision left running.

Then build the per-task worker image(s) for your chosen harness (example for
Pandoc with Copilot's latest release, found once and used for every step; name
an exact release instead to pin one):

```bash
export TASKS="jgm__pandoc.5caad90"
export AGENT_HARNESS=copilot
export HARNESS_VERSION=$(python3 core/agent/harness_config.py --agent-harness "$AGENT_HARNESS" --harness-version latest \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')

JOBS=1 bash tasks/programbench/scripts/pbench_build_pertask_images.sh \
  --agent-harness "$AGENT_HARNESS" \
  --harness-version "$HARNESS_VERSION"
```

Inspect `out/pertask-build/summary.txt` and verify every task line shows
`OK   agensh-agent-<slug>-<harness>:<tag>  ... board=True harness=<harness>`.
Set `AGENT_IMAGE_TAG=<custom-tag>` (and `MINI_ROUTER_IMAGE`, `BOARD_IMAGE`,
`BOOTSTRAP_IMAGE`, `SECRET_SERVICE_IMAGE`) for image builds and profile
generation alike when isolating private image tags on a shared host, with the
shared images built under those names; `AGENT_BASE_IMAGE` names the base image
the worker images are built from (`agensh-agent-base:pbench` by default). Rebuild the
shared and worker images after updating this checkout.

### 3.4 Quick Smoke Walkthrough (4 Workers, 1 Hour on Pandoc)

This is the 4-worker, 1-hour Pandoc smoke run (with Copilot,
`gpt-6.1-sol`, `high` reasoning effort, and ProgramBench's default skills:
`deadline`, `idle_watchdog` and `publish_nudge`):

```bash
# 1. Configure the smoke parameters
export PROGRAMBENCH_REPO=/path/to/programbench
export TASKS="jgm__pandoc.5caad90"
export WORKERS=4
export HOURS=1
export AGENT_HARNESS=copilot              # with HARNESS_VERSION as in 3.3: the release the image was built with
export LLM_MODEL="gpt-6.1-sol"            # Or your gateway's model ID (e.g. openai/gpt-6.1-sol)
export REASONING_EFFORT=high
export PROFILE_SUFFIX="smoke-w4-1h"       # Isolates Compose state & data directory
export RUN_ID="smoke-pandoc-w4-1h-$(date -u +%Y%m%dT%H%M%SZ)"
export PBENCH_EVAL_PYTEST_ADDOPTS='--rootdir=.'

# Ensure credentials are in ~/.pbench-upstream.env (or export LLM_UPSTREAM & LLM_UPSTREAM_TOKEN)

# 2. Generate the isolated mode-600 profile (.env.pbench-single-node-pandoc-smoke-w4-1h)
bash tasks/programbench/scripts/pbench_gen_env.sh \
  --agent-harness "$AGENT_HARNESS" \
  --harness-version "$HARNESS_VERSION"

# 3. Run preflight checks (verifies pbench.slice, reboot guard, images, skills, live model probe)
PREFLIGHT_ONLY=1 bash tasks/programbench/scripts/launch_single_node.sh \
  --agent-harness "$AGENT_HARNESS" \
  --harness-version "$HARNESS_VERSION"

# 4. Launch detached so closing the terminal does not interrupt inference or evaluation
mkdir -p out
setsid nohup bash tasks/programbench/scripts/launch_single_node.sh \
  --agent-harness "$AGENT_HARNESS" \
  --harness-version "$HARNESS_VERSION" \
  > "out/launch-${RUN_ID}.log" 2>&1 < /dev/null &
```

Keep the same variables exported for all four steps. The pack's other skills
(`silence_watchdog`, `tester`, `token_budget` and `adaptive_n_agent`) are off
unless a run names them: for independent testers beside the default skills, export
`SKILL_PARAMS=tester_enabled=true` before generating the profile. The testers
write only for a release that comes before the end, and their first is due
`tester_interval` (30 minutes) after the start, so a run of 30 minutes or less
needs a shorter interval as well, such as
`SKILL_PARAMS=tester_enabled=true,tester_interval=15m`. The profile is what the
stack is rendered from: a stack setting exported only for the launch does not
reach it, and the launcher warns when one differs from the profile. A harness,
release, model, team size or skill setting (`SKILLS`, `SKILL_PARAMS`,
`SKILL_DISABLE`, `SKILL_CONFIG`) other than the profile's stops the launch; regenerate
the profile to change any of them.

What happens automatically during the run:
1. `pbench_run.sh` renders the stack from the profile, brings up MySQL, Gitea, Mattermost, `board-service`, `secret-service`, `egress-proxy`, and `nginx-edge`, seeds the task repository, exports `/opt/skills/briefs.md` from `SKILL_CONFIG`, starts `python3 -m skills run`, and wakes workers 1..4 on a 30-second stagger, each with the kickoff by direct message. The cleanroom's reference binary is not in the repository: every worker mounts it at `/opt/pbench/executable` (mode `0111`), so it can run it but not read it.
2. During the 1-hour budget, workers coordinate via Gitea PRs, Mattermost, and the board while the skills runtime pins T-15m/T-5m deadline reminders and nudges idle workers. In a run that names the `tester`, it also releases the independent testers' suite every 30 minutes (`release-1`, published read-only under `/opt/skills/tester/`).
3. At the deadline, `pbench_run.sh` dumps the board lifecycle log, freezes `main` HEAD into `submission.tar.gz`, and gracefully shuts down the workers (sealing their shutdown archives). `pbench_chain.sh` then copies the trajectory into `${TRAJ_ROOT:-~/pbench-trajectories}/jgm__pandoc.5caad90.single-node.${RUN_ID}/`, verifies the archives of the source and of the copy, cleans the live Compose state, and evaluates `submission.tar.gz`. Evaluation containers run in `pbench.slice` when it is installed.

The launch reports in `out/single-node.driver.log` (one log for every launch
from the checkout): `ALL DONE`, `ALL DONE (n evaluation(s) skipped on request)`,
or `FINISHED WITH ERRORS: ...`, followed by a closing
`=== single-node launch single-node.<RUN_ID> complete ===` or `... finished with errors ===`
line (exit status 1; `out/chain-<profile>.summary` says which run or evaluation
failed). A launch stopped by its checks launches nothing and logs a `FATAL: ...` line
for each reason; when the checks ran to their end, it closes with
`preflight FAILED — nothing launched` (exit status 1).
After `ALL DONE`, compute the official **canonical-kept** score:

```bash
TRAJ="${TRAJ_ROOT:-$HOME/pbench-trajectories}/jgm__pandoc.5caad90.single-node.${RUN_ID}"
mkdir -p "/tmp/pbench-score-${RUN_ID}/jgm__pandoc.5caad90"
cp "$TRAJ/out/jgm__pandoc.5caad90.eval.json" "/tmp/pbench-score-${RUN_ID}/jgm__pandoc.5caad90/"
uv run --project "$PROGRAMBENCH_REPO" \
  python tasks/programbench/scripts/pbench_score_report.py \
  "/tmp/pbench-score-${RUN_ID}" jgm__pandoc.5caad90
```

### 3.5 Single-File Skill Config & Steering

Instead of exporting many environment variables, you can define task setup,
harness/model settings, skill parameters, prompt overrides, hooks, and custom
workflows in **one Python file** (`SKILL_CONFIG`, defaulting to ProgramBench's
pack, `tasks/programbench/skill_pack.py`) that builds on the pack:

```python
# smoke_pandoc.py
from tasks.programbench.skill_pack import config

config.setup(
    tasks=["jgm__pandoc.5caad90"],
    workers=4,
    hours="1h",
    profile_suffix="smoke-w4-1h",
    harness="copilot",
    harness_version="1.0.122",     # optional: the latest release when left out
    model="gpt-6.1-sol",
    reasoning_effort="high",
)

# Optional skill parameter tuning (also configurable via SKILL_PARAMS="idle_after=15m,...")
config.apply_params({
    "idle_after": "10m",
    "landing_left": "15m",
})
```

Validate, build, generate profiles, preflight, and launch directly from that file:

```bash
python3 -m skills check --skill-config smoke_pandoc.py
JOBS=1 bash tasks/programbench/scripts/pbench_build_pertask_images.sh --skill-config smoke_pandoc.py
bash tasks/programbench/scripts/pbench_gen_env.sh --skill-config smoke_pandoc.py
PREFLIGHT_ONLY=1 bash tasks/programbench/scripts/launch_single_node.sh --skill-config smoke_pandoc.py
bash tasks/programbench/scripts/launch_single_node.sh --skill-config smoke_pandoc.py
```

`config.for_task("<task>", workers=4, hours="2h", model=...)` overrides the setup
for one task. `skills check` validates the file as a run would use it, including
`SKILL_PARAMS`, `SKILLS`, `SKILL_DISABLE` and `setup(skills=..., disable_skills=...)`.

Key skill controls (usable in `SKILL_CONFIG` or environment):
- `SKILL_CONFIG`: path to your Python config file (default `tasks/programbench/skill_pack.py`, whose `setup()` applies as well when you edit it in place)
- `SKILL_PARAMS`: parameter overrides (`key=val,...` or JSON), e.g. `idle_after=15m,landing_left=20m`. `<skill>_enabled=true` adds a skill the pack has off by default to the run's: `tester_enabled=true,tester_racers=2,tester_interval=20m,tester_on_push=true`
- `SKILLS`: the run's skill groups by name, the ones that are off by default included (unset: the skills `SKILL_CONFIG` has on, which for ProgramBench's pack are `deadline`, `idle_watchdog` and `publish_nudge`; `SKILLS=none` runs workers alone)
- `SKILL_DISABLE`: disable specific skill groups (e.g. `SKILL_DISABLE=idle_watchdog`)

Precedence from lowest to highest: `core/agent/config/harness.json` defaults
(or the file given with `--harness-config` in their place) < `SKILL_CONFIG`
(`setup()` < `for_task()`) < caller environment variables <
`--agent-harness` / `--harness-version`.

The stack and run settings of `config.setup()` (`network`, `worker_memory`,
`worker_cpus`, `board_id`, `channel`, `human`, `event_context`, `ci_gate` with
`required_checks`, `labels`, `extra_mounts`, `import_history`, `model_route`,
`skip_eval`, `eval_slots`, ...) are written into the profile by
`pbench_gen_env.sh`, and the stack is rendered from the profile.

### 3.6 Full Multi-Task Team Run & Multi-Harness Runs

#### Five-task 6-hour team benchmark (the paper's tasks)

Shared defaults in `core/agent/config/harness.json` are `copilot` at its latest
release, `gpt-5.6-sol`, `high` reasoning effort, `272000` prompt tokens, `1048576` tool
output bytes (1 MiB), and `0.8` compact fraction. Replace these defaults with
`--harness-config /path/to/harness.json`, or override a field with an env var
(`LLM_MODEL`, `REASONING_EFFORT`, `PROMPT_TOKENS`, `OUTPUT_TOKENS`,
`TOOL_OUTPUT_BYTES`, `COMPACT_FRACTION`); an exported variable outranks the
file. No other variable selects the model: an `ANTHROPIC_MODEL` left in a shell
is ignored.

The tasks, team size and hours are the paper's; the rest is this release's
defaults, which differ from the paper's runs: the landing reminder comes at
T-15 instead of T-45, and no output-token cap is set. A skill config of your own
([3.5](#35-single-file-skill-config--steering)) sets them otherwise;
[3.9](#39-reference-runs-team-sizes-at-96-worker-hours-with-claude-opus-55-xhigh-and-gpt-61-sol-high) gives the
settings of this release's reference runs.

```bash
# The smoke's settings (3.4) would carry over: start from a new shell, or unset them.
unset LLM_MODEL REASONING_EFFORT PROFILE_SUFFIX RUN_ID
export PROGRAMBENCH_REPO=/path/to/programbench
export TASKS="\
jgm__pandoc.5caad90 \
gromacs__gromacs.665ea4c \
universal-ctags__ctags.243595e \
php__php-src.c891263 \
ffmpeg__ffmpeg.360a402"
export WORKERS=8 HOURS=6
export AGENT_HARNESS=copilot
# The latest release, used for every step; to repeat an earlier run, name the release its profiles recorded.
export HARNESS_VERSION=$(python3 core/agent/harness_config.py --agent-harness "$AGENT_HARNESS" --harness-version latest \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')
export RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)"
export PBENCH_EVAL_PYTEST_ADDOPTS='--rootdir=.'

# Sync blobs and pull cleanroom_v6 images for all 5 tasks
for t in $TASKS; do
  uv run --project "$PROGRAMBENCH_REPO" programbench blob sync "$t"
  sudo docker pull "programbench/${t/__/_1776_}:task_cleanroom_v6"
done

# Build per-task worker images, generate profiles, preflight, and launch
JOBS=1 bash tasks/programbench/scripts/pbench_build_pertask_images.sh \
  --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
bash tasks/programbench/scripts/pbench_gen_env.sh \
  --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
PREFLIGHT_ONLY=1 bash tasks/programbench/scripts/launch_single_node.sh \
  --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
mkdir -p out
setsid nohup bash tasks/programbench/scripts/launch_single_node.sh \
  --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION" \
  > "out/launch-${RUN_ID}.log" 2>&1 < /dev/null &
```

Tasks run sequentially, each for the launch's `HOURS` (or, when the launch sets
none, for its profile's); each completed task's evaluation is detached to run in
parallel with the next task. `PBENCH_EVAL_SLOTS=<n>` (setup key `eval_slots`)
bounds how many evaluations run at a time on the host, across launches and users.
`PBENCH_EVAL_PYTEST_ADDOPTS`, `PBENCH_EVAL_MEM_CAP`, `PBENCH_EVAL_NETWORK` and
`PBENCH_EVAL_CGROUP_PARENT` are passed on to the evaluation. `SKIP_EVAL=1` leaves
each submission in `out/<profile>/<task>/` for a later evaluation.

#### Running with Pi, Codex, or Claude Code

Pass `--agent-harness` and `--harness-version` identically to profile generation,
worker image builds, preflight, and launch:

```bash
AGENT_HARNESS=pi      # or codex, or claude
# Its latest release, found once and reused across all steps (or name an exact release)
HARNESS_VERSION=$(python3 core/agent/harness_config.py --agent-harness "$AGENT_HARNESS" --harness-version latest \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')
bash tasks/programbench/scripts/pbench_gen_env.sh --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
JOBS=1 bash tasks/programbench/scripts/pbench_build_pertask_images.sh --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
PREFLIGHT_ONLY=1 bash tasks/programbench/scripts/launch_single_node.sh --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
bash tasks/programbench/scripts/launch_single_node.sh --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
```

#### Concurrent runs & large teams

To run multiple ProgramBench experiments concurrently on one host, give each run
a unique `PROFILE_SUFFIX` (lowercase letters/digits/hyphens; the default `RUN_ID`
ends in it), disjoint `PORT_BASE` (e.g. `24400`, `24800`), and disjoint
`SUBNET_OCTET` (e.g. `249`, `250`) before running `pbench_gen_env.sh`. A run ID
holds one trajectory per task: a launch whose trajectory directory already exists
is refused.

A stack puts every worker and every router on one Docker bridge network, and a
Linux bridge holds 1,023 containers: one stack holds about 500 workers, and the
stack generator refuses a larger team (it says how many fit). DeepSWE gives each
attempt /24 networks, which hold 122 workers; planning refuses a larger team.
Above about 250 workers in one stack, raise the kernel's neighbour-table sizes
first (the launcher's preflight warns): at the default `gc_thresh3` of 1024 the
table overflows ("neighbor table overflow" in the kernel log) and connections
between containers time out at random while every service is idle.
2048/4096/8192 sufficed for 256 workers; for a full stack:

```bash
sudo sysctl -w net.ipv4.neigh.default.gc_thresh1=4096 \
  net.ipv4.neigh.default.gc_thresh2=8192 net.ipv4.neigh.default.gc_thresh3=16384
```

(put the same settings in a file under `/etc/sysctl.d/` to keep them after a
reboot). For teams over ~180 workers, also export `MM_MAX_USERS_PER_TEAM`
(default `200`) and `MYSQL_MAX_CONNECTIONS` (default `1000`, ~4 connections per
router) before generating the profile. Do not edit the generated part of a `.env.*` profile:
regeneration rewrites it. Lines you add below the profile's
`# Local additions` marker are kept and replace the generated keys they name.
`EDGE_BIND=0.0.0.0`, exported before generation, publishes the stack's Gitea and
Mattermost ports on all interfaces instead of `127.0.0.1` (see
[Networking](#networking-resource-caps--proxy-reliability)).

### 3.7 One-Agent Runs

A one-agent run is a team of one: the same stack (Gitea, Mattermost with its task
channel, shared board, router, model proxy), the same role prompt and the same
skills as a larger team, with one worker. Use the steps above with `WORKERS=1`
and a suffix of its own:

```bash
export TASKS="jgm__pandoc.5caad90" WORKERS=1 HOURS=6 PROFILE_SUFFIX="w1" RUN_ID="w1-$(date -u +%Y%m%dT%H%M%SZ)"
export AGENT_HARNESS=copilot              # with HARNESS_VERSION as in 3.3: the release the image was built with
bash tasks/programbench/scripts/pbench_gen_env.sh --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
PREFLIGHT_ONLY=1 bash tasks/programbench/scripts/launch_single_node.sh --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION"
setsid nohup bash tasks/programbench/scripts/launch_single_node.sh --agent-harness "$AGENT_HARNESS" --harness-version "$HARNESS_VERSION" \
  > "out/launch-w1.log" 2>&1 < /dev/null &
```

The worker image is the one built in [3.3](#33-build-shared--per-task-images);
the submission, trajectory archive, evaluation and scoring are those of any team
run, so results across team sizes come from one method. This release has no
separate standalone single-agent launcher.

### 3.8 Monitoring, Canonical Scoring & Recovery

| Artifact | Location |
|---|---|
| Driver log | `out/single-node.driver.log` |
| Per-task chain log & summary | `out/chain-<profile>.{log,summary}` |
| Rollout log | `out/pbench-<task-id>-single-node.<RUN_ID>.log` |
| Skill runtime log | `out/<profile>/<task-id>/skills.log` (and archived under `<trajectory>/out/skills.log`) |
| Archived trajectory | `${TRAJ_ROOT:-~/pbench-trajectories}/<task-id>.single-node.<RUN_ID>/` |

Quick live status checks:

```bash
make -C tasks/programbench/scripts ps PROFILE="pbench-single-node-pandoc-smoke-w4-1h"
python3 tasks/programbench/scripts/team_status.py "pbench-single-node-pandoc-smoke-w4-1h"
```

The chain summary has one line per step: `LAUNCH <suffix>`, then
`RUN <task>: FAILED|PAUSED|ARCHIVES INCOMPLETE|DATA KEPT|SNAPSHOT FAILED (...)`,
`EVAL <task>: FAILED|SKIPPED (...)`, `NOTE <task>: ...` and `SCORE <task>: ...`.
The `SCORE` line is a quick check over every row of the evaluation's
`test_results`, ignored tests and inactive test branches included: it is
neither the raw nor the canonical-kept score
([below](#canonical-kept-scoring-vs-raw-cli-score)), and differs a little from
both (for pandoc it counts 5,467 rows against their 5,214).
Marker files in a run's output directory say what went wrong: `RUN_FAILED`,
`RUN_PAUSED` (a skill asked for a pause), `EXPORT_FAILED`, `ARCHIVES_INCOMPLETE`,
`SKILLS_RUNTIME_DIED` (the skill runtime died; it is restarted once), and
`WAKE_INCOMPLETE` (some workers did not get their kickoff). A run whose
submission was exported but whose worker archives did not verify is still
evaluated; its data and containers are kept and the launch ends with errors.

#### Canonical-kept scoring vs. raw CLI score

`programbench eval` prints a **raw attempt-row** score (`_summary_from_existing`),
whereas the ProgramBench leaderboard uses **canonical-kept** scoring
(`score_instance`), which deduplicates repeated `<branch>/<test_name>` entries.
Always use `tasks/programbench/scripts/pbench_score_report.py` when comparing runs,
and check that `RUN_FAILED`, `EXPORT_FAILED`, `error_code`, and
`test_branch_errors` are absent. A run that failed, or left no
`submission.tar.gz`, is not evaluated: its summary line is `EVAL <task>: FAILED
(...)` and its output moves to `out/<profile>/<task>.<suffix>.aborted`.

#### Stopping, cleanup, and recovery

```bash
PROFILE=pbench-single-node-pandoc-smoke-w4-1h                  # The profile's name: its .env.<name> file
make -C tasks/programbench/scripts down  PROFILE="$PROFILE"   # Stop containers and preserve data
make -C tasks/programbench/scripts clean PROFILE="$PROFILE"   # Stop containers and DELETE this profile's data
```

Team trajectories keep per-session records in `trajectories/<worker>/<session>/`
and verified full shutdown archives in
`trajectories/<worker>/shutdown/<boot-id>/state.tar.gz`. `pbench_chain.sh` verifies
both source and copied archives with `core/agent/archive.py check` before calling
`make clean`.

A trajectory is the stack's data directory and the run's output, without the
stack's service tokens (`tokens/`) and the reference executable
(`out/<profile>/<task>/bin/`, extracted from the task image again by every run).
It still holds the team's Gitea and Mattermost data and every worker's home,
with the accounts those services issued for this run; they stopped working when
`make clean` removed the stack. The gateway credential is not part of it, since
workers only ever reach the proxy. Look through a trajectory before publishing it.

Nothing is salvaged automatically after an interruption: a new launch of a
profile whose data directory or `out/<profile>/<task>/` is left over is refused.
A run whose submission could not be exported at its deadline keeps its data in
the same way (`RUN <task>: DATA KEPT` in the summary, and `EXPORT_FAILED` in the
run's output with the command below filled in). So does a run that a skill paused
with `ctx.request_stop(mode='pause')`, which no benchmark pack does: its stack is
stopped, the summary has `RUN <task>: PAUSED`, the run's output has `RUN_PAUSED`,
and nothing is exported, copied to the trajectory directory or evaluated. Nothing
resumes a paused run; the launch ends with errors, as for a failed run. To keep
the team's work in either case, export its `main` and evaluate it, then clean up:

```bash
python3 tasks/programbench/scripts/pbench_submission.py export \
  --from-gitea "file://<data-root>/<profile>/gitea/git/repositories/<org>/<repo>.git" \
  --task <task-id> --out-dir "out/<profile>"
SKIP_EVAL=0 PHASE=eval PROFILE=<profile> TASKS_ENV=<task-id> SUFFIX=<suffix> TRAJ_ROOT=<dir> \
  bash tasks/programbench/scripts/pbench_chain.sh
make -C tasks/programbench/scripts clean PROFILE=<profile>
```

To discard it instead, run `make -C tasks/programbench/scripts clean PROFILE=<profile>`
and move `out/<profile>/<task-id>` away. The same `PHASE=eval` command evaluates
a submission that a `SKIP_EVAL=1` launch left behind, or again one whose
evaluation ended in an error (a mirror that failed during a test branch's
setup, say). The chain summary is appended to: the earlier `EVAL ...: FAILED`
line stays, and the task's last line is the one that counts.

### 3.9 Reference Runs: Team Sizes at 96 Worker-Hours with Claude Opus 5.5 (xhigh) and GPT 6.1 Sol (high)

The two reference runs compare team sizes at a fixed 96 worker-hours per run,
one with Claude Opus 5.5 (xhigh) and one with GPT 6.1 Sol (high): the
paper's five tasks, each with 1, 2, 4, 8 and 16 workers for 96, 48, 24, 12 and 6
hours. The teams have the skills `deadline`, `idle_watchdog` and
`publish_nudge` (ProgramBench's default skills),
and every worker that retires before T-15 is replaced (ProgramBench's default).
The two runs differ in the model and the harness only:

| | Claude Opus 5.5 (xhigh) | GPT 6.1 Sol (high) |
|---|---|---|
| Harness | Claude Code `2.1.328` | Codex `0.164.0` |
| Model, reasoning effort | `claude-opus-5.5`, `xhigh` | `gpt-6.1-sol`, `high` |
| Prompt tokens, compaction | 936,000, the harness's own | 272,000, at 0.8 |
| Tool output | 1 MiB | 1 MiB |

They were evaluated with ProgramBench v1.2.5 ([3.1](#31-install-programbench)), scored
canonical-kept ([3.8](#38-monitoring-canonical-scoring--recovery)).

Each run's settings are a harness file. The Claude Opus 5.5 (xhigh) run's (with
the gateway set up as in [3.2](#32-credentials--model-proxy-routes); its Claude
Code requests take the Messages route):

```bash
mkdir -p out
cat > out/harness-claude-opus-5.5.json <<'EOF'
{"harness": "claude", "version": "2.1.328", "model": "claude-opus-5.5", "reasoning_effort": "xhigh",
 "prompt_tokens": 936000, "output_tokens": null, "tool_output_bytes": 1048576, "compact_fraction": null}
EOF
ARGS=(--harness-config "$PWD/out/harness-claude-opus-5.5.json" --agent-harness claude --harness-version 2.1.328)
RUN=opus BASE=24000 OCTET=180
```

or the GPT 6.1 Sol (high) run's:

```bash
mkdir -p out
cat > out/harness-gpt-6.1-sol.json <<'EOF'
{"harness": "codex", "version": "0.164.0", "model": "gpt-6.1-sol", "reasoning_effort": "high",
 "prompt_tokens": 272000, "output_tokens": null, "tool_output_bytes": 1048576, "compact_fraction": 0.8}
EOF
ARGS=(--harness-config "$PWD/out/harness-gpt-6.1-sol.json" --agent-harness codex --harness-version 0.164.0)
RUN=sol BASE=26000 OCTET=150
```

Then build the images and generate one profile per task and team size, with
ports and subnets of their own ([Concurrent runs](#concurrent-runs--large-teams)):

```bash
unset HARNESS_VERSION LLM_MODEL REASONING_EFFORT PROFILE_SUFFIX RUN_ID
export SKILLS=deadline,idle_watchdog,publish_nudge PBENCH_EVAL_PYTEST_ADDOPTS='--rootdir=.'
export TASKS="ffmpeg__ffmpeg.360a402 universal-ctags__ctags.243595e jgm__pandoc.5caad90 \
gromacs__gromacs.665ea4c php__php-src.c891263"
JOBS=1 bash tasks/programbench/scripts/pbench_build_pertask_images.sh "${ARGS[@]}"
for n in 1 2 4 8 16; do
  WORKERS=$n PROFILE_SUFFIX=$RUN-w$n PORT_BASE=$((BASE + 100 * n)) SUBNET_OCTET=$((OCTET + n)) \
    bash tasks/programbench/scripts/pbench_gen_env.sh "${ARGS[@]}"
done
```

Preflight each team size as in [3.4](#34-quick-smoke-walkthrough-4-workers-1-hour-on-pandoc)
(`PREFLIGHT_ONLY=1` with the same variables), then launch. Up to 8 workers, the
five tasks run at the same time, one launch each; the 16-worker team runs them
one after another, 6 hours each:

```bash
day=$(date -u +%Y%m%d)
for n in 1 2 4 8; do
  for task in $TASKS; do
    TASKS=$task WORKERS=$n PROFILE_SUFFIX=$RUN-w$n RUN_ID=$RUN-w$n-$day HOURS=$((96 / n)) \
      setsid nohup bash tasks/programbench/scripts/launch_single_node.sh "${ARGS[@]}" \
      > "out/launch-$RUN-w$n-${task%%__*}.log" 2>&1 < /dev/null &
    sleep 60
  done
done
WORKERS=16 PROFILE_SUFFIX=$RUN-w16 RUN_ID=$RUN-w16-$day HOURS=6 \
  setsid nohup bash tasks/programbench/scripts/launch_single_node.sh "${ARGS[@]}" \
  > "out/launch-$RUN-w16.log" 2>&1 < /dev/null &
```

That is 20 stacks with 75 workers, and the 16-worker chain, at once. The
reference runs started in groups as the host and the gateway allowed (the 1-, 2-
and 4-worker runs of both, then the 16-worker chains, then the 8-worker runs),
with two evaluations at a time on the host (`PBENCH_EVAL_SLOTS=2`). Score each
task as in [3.4](#34-quick-smoke-walkthrough-4-workers-1-hour-on-pandoc).

---

## 4. Part II: DeepSWE-Hard Experiments

Agensh's DeepSWE-Hard runner (`tasks/deepswe/`) runs teams of any size (`n=1, 2, 4, 8, ...`) on
pinned Harbor DeepSWE v1.1 tasks, grading each attempt's single frozen Git patch in Harbor's
official separate verifier container (`harbor==0.24.0`). A one-agent run is a team of one on the
same stack (Gitea, Mattermost, board, router, skills) as larger teams.

Supported harnesses in DeepSWE: **Copilot** (the default), **Claude Code**
(Anthropic Messages API) and **Codex** (OpenAI Responses API). Each runs its
latest release unless the configuration names one (`copilot_version` for
Copilot, `harness_version` for the others); planning looks the latest up and
records the exact release in `plan.json`.

### 4.1 Install DeepSWE Runner & Credentials

1. Sync the isolated environment (Python 3.13 or later, Harbor 0.24.0) inside `tasks/deepswe/`:

```bash
cd tasks/deepswe
uv sync --frozen
```

2. Create a private mode-600 model credential file outside the task directory
   (for example `~/.deepswe-upstream.env`):

```bash
cat > ~/.deepswe-upstream.env <<'EOF'
UPSTREAM=https://your-gateway.example
UPSTREAM_AUTH_TOKEN=replace-with-your-bearer-token
UPSTREAM_AUTH_STYLE=bearer
EOF
chmod 600 ~/.deepswe-upstream.env
```

- `UPSTREAM` is the gateway's base URL and must be reachable from Docker containers. The harness's
  request path is appended to it:

  | Harness | Request path appended to `UPSTREAM` |
  |---|---|
  | Copilot with `"provider": "openai"` | `/responses` (end `UPSTREAM` with `/v1` if the gateway serves `/v1/responses`) |
  | Codex | `/v1/responses` |
  | Claude Code, and Copilot with `"provider": "anthropic"` | `/v1/messages` |

- Use `UPSTREAM_AUTH_STYLE=x-api-key` if your Anthropic gateway expects an
  `x-api-key` header instead of `Authorization: Bearer`.
- Harbor runs `docker` itself during evaluation, whatever the `docker` setting of the run
  configuration: the user who runs `evaluate` or `campaign` needs Docker access without `sudo`.

### 4.2 Quick Smoke Walkthrough (Single-Task or Batch Team Smoke)

This walkthrough reproduces a DeepSWE multi-agent smoke experiment — e.g. the
12-task DeepSWE smoke with **8 Claude Opus 5.5 (`xhigh`) agents**, running **4
tasks in parallel** (32 active workers cap) for **1.5 hours (`5400s`) per task**,
or a single-task smoke by listing just one task in the suite YAML.

#### Step 1: Write a suite YAML

Create `configs/smoke-12.local.yaml` under `tasks/deepswe/` (keep 1 task for a
quick 1-task smoke, or all 12 tasks for the 12-task batch smoke):

```yaml
datasets:
  - name: datacurve/deep-swe-1-1
    ref: sha256:5affcd534fd90ac85d202d4c63f8b35ddc942140afdd5d60014a21365440a2f5
    task_names:
      - datacurve/bandit-structured-nosec-directives
      - datacurve/effect-sse-httpapi-streaming
      - datacurve/happy-dom-deterministic-intersectionobserver
      - datacurve/helm-array-merge-strategies
      - datacurve/koota-query-predicates
      - datacurve/obsidian-linter-auto-table-of-contents
      - datacurve/obsidian-linter-link-format-conversion
      - datacurve/oxvg-structural-selector-preservation
      - datacurve/pest-character-class-coalescing
      - datacurve/termenv-preserve-ansi-resets
      - datacurve/updo-policy-alerting
      - datacurve/vulture-persistent-analysis-cache
```

(The official 10-task DeepSWE-Hard benchmark suite is already checked in at
`tasks/deepswe/configs/deepswe-hard.yaml`.)

#### Step 2: Write a run configuration JSON

Create `configs/smoke-12.local.json` under `tasks/deepswe/`:

```json
{
  "suite": "smoke-12.local.yaml",
  "tasks_dir": "/absolute/path/to/.deepswe/tasks",
  "run_dir": "/absolute/path/to/.deepswe/runs/smoke-opus-w8",
  "model_env_file": "/home/youruser/.deepswe-upstream.env",
  "harness": "claude",
  "harness_version": "latest",
  "provider": "anthropic",
  "model": "claude-opus-5.5",
  "wire_model": "",
  "reasoning_effort": "xhigh",
  "max_prompt_tokens": 936000,
  "max_output_tokens": 128000,
  "deadline_seconds": 5400,
  "workers": [8],
  "single_trials": 1,
  "team_trials": 1,
  "max_active_workers": 32,
  "port_base": 62000,
  "skills": ["deadline", "publish_nudge"],
  "docker": ["sudo", "-n", "docker"],
  "harbor": ["uv", "run", "harbor"],
  "images": {}
}
```

Configuration notes:
- **Parallelism**: `max_active_workers: 32` with `workers: [8]` runs **4 tasks in parallel** (`32 / 8 = 4`). For a single-task smoke with 4 workers, set `"workers": [4]` and `"max_active_workers": 4`.
- **One agent**: `"workers": [1]` runs a team of one on the same stack; `single_trials` is the number of its attempts per task, `team_trials` that of every larger team size.
- **Memory**: every worker and every skill agent gets the task's own allowance (8 GiB for these tasks), so the 32 active workers of this walkthrough may use up to 256 GiB. On a host without that much, `"worker_memory_mb": 4096` (for example) caps each of them; a build or a test that needs more is then killed inside its worker (under `2048`, effect's type-check and oxvg's release build were), so results under a cap are not those of the task's own conditions, and `runtime.json` records the limit in use.
- **Copilot or Codex instead of Claude**:
  - Copilot (OpenAI Responses): `"harness": "copilot"`, `"copilot_version": "latest"`, `"harness_version": ""`, `"provider": "openai"`, `"model": "gpt-6.2-sol"`, `"reasoning_effort": "high"`, `"max_prompt_tokens": 272000`.
  - Copilot (Anthropic Messages): `"harness": "copilot"`, `"copilot_version": "latest"`, `"harness_version": ""`, `"provider": "anthropic"`, `"model": "claude-opus-5.5"`, `"wire_model": "<gateway-model-if-different>"`, `"reasoning_effort": "xhigh"`, `"max_prompt_tokens": 936000`.
  - Codex: `"harness": "codex"`, `"harness_version": "latest"`, `"provider": "openai"`, `"model": "gpt-6.2-sol"`, `"reasoning_effort": "high"`, `"max_prompt_tokens": 272000`.
- **Releases**: `"latest"` (the default) is the harness's newest release when the plan is made; `plan.json` records the exact version, and `prepare` builds it. Name an exact release (such as `"1.0.122"`) to repeat an earlier run, or when a release newer than those this tree was last run with (Copilot `1.0.124`, Codex `0.174.0`, Claude Code `2.1.341`) does not start.
- Keep `tasks_dir` and `run_dir` under `.deepswe/` or outside the checkout (`.deepswe/` and `configs/*.local.*` are ignored by Git and excluded from Docker build contexts), and never place `run_dir` or `model_env_file` inside `tasks_dir`.
- `wire_model`: the model's ID at the gateway when it differs from `model` (e.g. a provider-prefixed alias). It applies to Claude Code and Copilot; Codex sends `model` as it is, so give `model` the gateway's ID there.

#### Step 3: Download, plan, and prepare images (no model calls)

From `tasks/deepswe/`:

```bash
# Skill settings left in the shell from Part I would carry over (4.4): start from a new shell, or unset them.
unset SKILL_CONFIG SKILL_PARAMS SKILLS SKILL_DISABLE

# 1. Download pinned Harbor tasks into a new tasks_dir and record dataset-lock.json
#    (a tasks_dir holds one suite's tasks: download refuses a directory that exists)
uv run agensh-deepswe download --config configs/smoke-12.local.json

# 2. Freeze inputs, validate skills, and render prompts into run_dir/plan.json
uv run agensh-deepswe plan --config configs/smoke-12.local.json

# 3. Build shared services and per-task worker images (adjust --jobs to host capacity)
uv run agensh-deepswe prepare --run-dir /absolute/path/to/.deepswe/runs/smoke-opus-w8 --jobs 2
```

Before starting inference, you may inspect the rendered prompts in
`<run_dir>/<task>/n<N>/trial-<repeat>/prompts/`. Source, task, or prompt edits
invalidate `plan.json` (use a fresh `run_dir` if you change anything). Leave the
checkout as it is while attempts run: a run checks it against the plan when it
starts, and the skills read their templates from it for as long as it lasts.

#### Step 4: Run inference, evaluate with Harbor, and generate report

Launch inference detached (or inside a persistent terminal / `systemd-run --user`):

```bash
RUN_DIR=/absolute/path/to/.deepswe/runs/smoke-opus-w8

setsid nohup uv run agensh-deepswe run --run-dir "$RUN_DIR" \
  > "$RUN_DIR/run.log" 2>&1 < /dev/null &
```

When inference finishes, run official Harbor grading and print the Markdown summary:

```bash
uv run agensh-deepswe evaluate --run-dir "$RUN_DIR"
uv run agensh-deepswe report   --run-dir "$RUN_DIR"
```

### 4.3 Full DeepSWE-Hard Comparison Across Team Sizes

To run the full DeepSWE-Hard comparison across team sizes (the one-agent team
`n=1` and teams `n=2, 4`, or `n=1, 2, 4, 8`):

1. Copy `tasks/deepswe/configs/deepswe-run.example.json` to
   `configs/deepswe-hard-full.local.json` and edit its paths. It uses the checked-in
   10-task `suite: "deepswe-hard.yaml"`:

```json
{
  "suite": "deepswe-hard.yaml",
  "tasks_dir": "/absolute/path/to/.deepswe/tasks-hard",
  "run_dir": "/absolute/path/to/.deepswe/runs/deepswe-hard-full",
  "model_env_file": "/home/youruser/.deepswe-upstream.env",
  "model": "gpt-6.2-sol",
  "provider": "openai",
  "wire_model": "",
  "copilot_version": "latest",
  "reasoning_effort": "high",
  "max_prompt_tokens": 272000,
  "max_output_tokens": 128000,
  "workers": [1, 2, 4],
  "single_trials": 5,
  "team_trials": 3,
  "max_active_workers": 16,
  "port_base": 62000,
  "skills": ["deadline", "publish_nudge"],
  "docker": ["sudo", "-n", "docker"],
  "harbor": ["uv", "run", "harbor"],
  "images": {}
}
```

2. Download, plan, and prepare (from `tasks/deepswe/`):

```bash
uv run agensh-deepswe download --config configs/deepswe-hard-full.local.json
uv run agensh-deepswe plan     --config configs/deepswe-hard-full.local.json
uv run agensh-deepswe prepare  --run-dir /absolute/path/to/.deepswe/runs/deepswe-hard-full --jobs 2
```

3. Choose an execution mode:

- **Bounded batch (`run` + `evaluate`)**: team sizes run one after another, as many
  teams at a time as `max_active_workers` allows.
  ```bash
  uv run agensh-deepswe run --run-dir /absolute/path/to/.deepswe/runs/deepswe-hard-full
  # Optional subset: --workers 1  |  --workers 2 4  |  --workers 2 4 --paired
  uv run agensh-deepswe evaluate --run-dir /absolute/path/to/.deepswe/runs/deepswe-hard-full
  uv run agensh-deepswe report   --run-dir /absolute/path/to/.deepswe/runs/deepswe-hard-full
  ```
  `--paired` starts matching task/repeat conditions (e.g. `n=2` and `n=4`) on the
  same start clock and deadline. Paired sizes need the same number of trials, so
  `1` pairs with a larger size only when `single_trials` equals `team_trials`.

- **Overlapped multi-chain campaign (`campaign`)**:
  Splits the suite into groups of `--chain-length` consecutive tasks (default `5`;
  the last group has the tasks left over; `--rotate-repeats` starts each repeat's
  chain one task later in its group, so that no two repeats run a task at once) and
  runs one chain per group, team size and
  repeat. Every chain runs its tasks one after another; chain starts are staggered
  by `--stagger-seconds` (default `300`), and Harbor grading runs in up to
  `--evaluation-workers` background slots while later tasks run inference.
  **All chains are active at once**, so the plan's `max_active_workers` must be at
  least the sum of all chains' team sizes. For the configuration above that is
  `2 groups × (5×1 + 3×2 + 3×4) = 46`: plan a campaign with
  `"max_active_workers": 46` (or fewer trials or team sizes), not 16.
  ```bash
  setsid nohup uv run agensh-deepswe campaign \
    --run-dir /absolute/path/to/.deepswe/runs/deepswe-hard-full \
    --stagger-seconds 300 --evaluation-workers 4 --chain-length 5 \
    > /absolute/path/to/.deepswe/runs/deepswe-hard-full/campaign.log 2>&1 < /dev/null &
  ```
  Monitor chain progress in `<run_dir>/campaign-status.json` and
  `<run_dir>/chains/<id>/status.json`. If attempts of some team sizes failed before
  their inference started (a stack that did not come up), you can replace exactly
  those team sizes from a new planned & prepared run directory with
  `uv run agensh-deepswe campaign --run-dir NEW_RUN --recover-from ORIGINAL_RUN`
  (see [tasks/deepswe/README.md](https://github.com/microsoft/Agensh/blob/v1.5/tasks/deepswe/README.md#campaigns)).

### 4.4 Steering DeepSWE via Skills & Options

DeepSWE teams use DeepSWE's pack, `tasks/deepswe/skill_pack.py`, by default.
As for ProgramBench, `download` and `plan` take the run's skill settings from the
caller: `--skill-config FILE` or `SKILL_CONFIG` names any single-file Python skill
config that builds on the pack (a relative path is relative to the checkout),
`SKILL_PARAMS` overrides its parameters, and `SKILLS` and `SKILL_DISABLE` select
its skills. The run configuration can name the same
settings (below); a setting named in both places must agree. They are read when
a run is planned: `prepare`, `run` and `campaign` refuse ones the plan does not
have. Variables left in the shell from a ProgramBench run count as well: start
from a new shell, or unset them.

| Config field | Default | Effect |
|---|---|---|
| `skills` | the skill config's own: `["deadline", "publish_nudge"]` | Active skill groups (`[]` runs workers alone; `SKILLS`). Unset, a run has the skills its skill config has on, so `tester_enabled=true` in `skill_params` adds the tester, as it does for ProgramBench. Add `"tester"` (or `{"name": "tester", "params": {"racers": 2}}`) for independent task-derived testers that publish runnable suites under `/opt/skills/tester` and reopen quickly-retired slots when `main` fails. Optional `"silence_watchdog"` / `"idle_watchdog"` can also be enabled. |
| `skill_config` | `tasks/deepswe/skill_pack.py` | Custom Python skill file overriding prompts, hooks, or workflows (`--skill-config` / `SKILL_CONFIG`) |
| `skill_params` | `{}` | Parameter dict passed to `skill_config` (e.g. `{"tester_interval": "25m", "tester_racers": 2}`; `SKILL_PARAMS`) |
| `skill_disable` | `[]` | Skill groups to leave out, e.g. `["publish_nudge"]` (`SKILL_DISABLE`) |
| `deadline_seconds` | each task's own | One budget for every task |
| `subnet_pool` | `10.240.0.0/12` | Where the stacks' networks come from: every attempt of a `run` or a campaign takes three /24 networks from it. A campaign with a pool of its own also gets its own inference lock, so disjoint campaigns can run simultaneously: the 110 attempts above need a /15 (e.g. `"10.208.0.0/15"`), outside the default pool |

Every team, whatever its size, has its Mattermost task channel and direct messages.

### 4.5 Official Harbor Evaluation & Reporting

Each DeepSWE attempt directory `<run_dir>/<task>/n<N>/trial-<repeat>/` records:

| File / Directory | Contents |
|---|---|
| `prompts/` | Frozen rendered prompts (their hashes are in `plan.json`) |
| `runtime.json` | Harness/CLI versions, limits, networks, active skills, and policies |
| `status.json` | Lifecycle status (`exported` or `failed`), stages, the clock's start and end, usage and cost |
| `model.patch` & `submission.json` | Single committed binary Git diff from the base commit to the team's frozen `main`; nothing is committed on a worker's behalf |
| `data/trajectories/` & `data/skills/` | Per-session records and verified HOME/workspace shutdown archives (excluding Git-ignored build caches such as `target/`), and the skill runtime's state, runs and releases |
| `data/board-lifecycle/` | The shared board's notes (`<board>.jsonl`), written by the board once the workers have stopped; `status.json` (`board_lifecycle`) names the file, or says why there is none |
| `harbor/evaluation/` & `evaluation.json` | Official Harbor 0.24.0 separate-verifier patch-replay results and partial-test diagnostics |

`data/` is the stack's data directory as the attempt left it, with the
accounts the stack issued, both readable by root only: `data/tokens/` (the
Gitea administrator's and the runner's tokens, and each worker account's Gitea
and Mattermost token and password; a ProgramBench trajectory leaves this
directory out) and `data/identities/`. They stopped working when the stack was
removed. The gateway credential is in none of an attempt's files: workers only
ever reach the proxy. Look through an attempt directory before publishing it.

`evaluate` grades the attempts that ended `exported`. An attempt that failed keeps
what its team had merged as a partial submission, which is not graded unless you
pass `--include-failed` and never counts as a result; a grading that ended in an
error is repeated by the next `evaluate`.

`uv run agensh-deepswe report --run-dir "$RUN_DIR"` writes `<run_dir>/summary.json`
and prints a Markdown table with one row per team size: resolved, ungraded and
failed counts, accuracy, latency, and cost per submission (deduplicating
usage IDs and including skill-agent costs and, for Messages calls, the
proxy-recorded output of failed streams). Per-task accuracy, per-attempt rows and
`pass@k` over the one-agent team's trials are in `summary.json`.

### 4.6 Reference Runs: Team Sizes 1-8 on 20 Tasks with Claude Opus 5.5 (xhigh)

The reference campaign compares team sizes on the 20 hardest DeepSWE 1.1 tasks
with Claude Opus 5.5 (xhigh) under Claude Code `2.1.328`, with DeepSWE's default
skills (`deadline` and `publish_nudge`). It runs
teams of 1, 2, 4 and 8 workers three times on every task (240 attempts of
5,400 s) as one campaign: for each team size and repeat,
four chains of 5 consecutive tasks, all 48 chains at once (180 workers
at the peak), started a minute apart, each repeat's chains one task later than
the one before (`--rotate-repeats`, so no two repeats of a team size run a task
at the same time), with Harbor grading eight attempts at a time alongside.

The suite, `configs/team-sizes-20.local.yaml` under `tasks/deepswe/`:

```yaml
datasets:
  - name: datacurve/deep-swe-1-1
    ref: sha256:5affcd534fd90ac85d202d4c63f8b35ddc942140afdd5d60014a21365440a2f5
    task_names:
      - datacurve/vulture-persistent-analysis-cache
      - datacurve/koota-query-predicates
      - datacurve/happy-dom-deterministic-intersectionobserver
      - datacurve/awilix-async-container-initialization
      - datacurve/ink-grid-box-layout
      - datacurve/obsidian-linter-link-format-conversion
      - datacurve/oxvg-structural-selector-preservation
      - datacurve/koota-pair-relation-tracking
      - datacurve/testem-bail-on-test-failure
      - datacurve/prometheus-transactional-reload-status
      - datacurve/meriyah-explicit-resource-declarations
      - datacurve/pest-character-class-coalescing
      - datacurve/helm-array-merge-strategies
      - datacurve/sqlfmt-create-table-ddl-formatting
      - datacurve/effect-sse-httpapi-streaming
      - datacurve/updo-policy-alerting
      - datacurve/termenv-preserve-ansi-resets
      - datacurve/bandit-structured-nosec-directives
      - datacurve/gql-incremental-graphql-delivery
      - datacurve/obsidian-linter-auto-table-of-contents
```

The run configuration, `configs/team-sizes-20.local.json`:

```json
{
  "suite": "team-sizes-20.local.yaml",
  "tasks_dir": "/absolute/path/to/.deepswe/tasks-team-sizes-20",
  "run_dir": "/absolute/path/to/.deepswe/runs/team-sizes-20",
  "model_env_file": "/home/youruser/.deepswe-upstream.env",
  "harness": "claude",
  "harness_version": "2.1.328",
  "provider": "anthropic",
  "model": "claude-opus-5.5",
  "wire_model": "",
  "reasoning_effort": "xhigh",
  "max_prompt_tokens": 936000,
  "max_output_tokens": 128000,
  "deadline_seconds": 5400,
  "workers": [1, 2, 4, 8],
  "single_trials": 3,
  "team_trials": 3,
  "max_active_workers": 180,
  "port_base": 62000,
  "subnet_pool": "10.244.0.0/14",
  "skills": ["deadline", "publish_nudge"],
  "worker_memory_mb": 4096,
  "docker": ["sudo", "-n", "docker"],
  "harbor": ["uv", "run", "harbor"],
  "images": {}
}
```

From `tasks/deepswe/`:

```bash
RUN_DIR=/absolute/path/to/.deepswe/runs/team-sizes-20
uv run agensh-deepswe download --config configs/team-sizes-20.local.json
uv run agensh-deepswe plan     --config configs/team-sizes-20.local.json
uv run agensh-deepswe prepare  --run-dir "$RUN_DIR" --jobs 2
setsid nohup uv run agensh-deepswe campaign --run-dir "$RUN_DIR" \
  --stagger-seconds 60 --evaluation-workers 8 --chain-length 5 --rotate-repeats \
  > "$RUN_DIR/campaign.log" 2>&1 < /dev/null &
# Once the campaign has ended:
uv run agensh-deepswe report --run-dir "$RUN_DIR"
```

Memory: the configuration caps every worker and skill agent at 4,096 MiB (the
tasks' own allowance is 8 GiB); raise a container's limit by hand if the kernel
kills a process in it for memory. On a host that can give
8 GiB to each of the 180 workers (about 1.4 TiB),
leave `worker_memory_mb` out instead.

---

## 5. Experimental Conditions & Reference Notes

### Wake ramp, retirement & deadline policy
- **Wake ramp**: Every benchmark starts the shared task clock once the services are
  ready, then wakes its workers one after another (charged to the shared budget).
  How far apart the wakes begin is the run's wake schedule, seconds apart by
  minute of the ramp ([`core/common/wake_schedule.py`](core/common/wake_schedule.py)):
  by default 30 seconds apart in the first hour and 3 seconds after it,
  `{30: [None, 60], 3: [61, None]}`. ProgramBench takes it from the skill config's
  `setup(wake_schedule=...)` or `AGENSH_WAKE_SCHEDULE` (written `30:-60,3:61-` in
  a profile; the settings it replaced, `PBENCH_WAKE_STAGGER_S`,
  `PBENCH_WAKE_FAST_STAGGER_S` and `PBENCH_WAKE_RAMP_SUBJ_S`, are refused, and the
  schedule is checked before anything is started), waits the planned stagger after
  each wake it begins, and starts each worker's containers when its turn comes
  (`PBENCH_STAGGERED_BRINGUP=0` starts every container first and sends the
  kickoffs on the same ramp). DeepSWE takes it from the run configuration's
  `wake_schedule` (`{"30": [null, 60], "3": [61, null]}`), starts one worker at a time
  and sends its kickoff once it and its router are healthy, so there the
  schedule's staggers are the smallest gaps between two wakes. A worker's first prompt is
  always its kickoff: its router holds whatever arrives earlier until the
  kickoff's direct message is delivered (for at most `KICKOFF_WAIT_MS`: five
  minutes by default in DeepSWE, 320 seconds as ProgramBench's
  runner sets it for a staggered bring-up).
- **Dynamic retirement**: Calling `retire` archives a worker's session, revokes
  its old account, and provisions a fresh replacement identity on current `main`
  with a full recent board snapshot. No replacement is admitted within the final
  15 minutes (`T-15`); in DeepSWE, a replacement that retires within
  10 minutes of kickoff is not replaced again unless a failing tester release
  reopens closed slots.
- **Deadline reminders & nudges**:
  - ProgramBench default skills (`tasks/programbench/skill_pack.py`): `deadline` (T-15m
    & T-5m board pins), `idle_watchdog` (10m idle) and `publish_nudge`. The pack's
    `silence_watchdog` (20m silent turn interruption), `tester` (30m
    reference suites), `token_budget` (it ends the run when a token limit, the
    setup field `max_model_tokens`, is spent) and `adaptive_n_agent` are off
    unless a run names them.
  - DeepSWE default skills (`tasks/deepswe/skill_pack.py`): `deadline` (T-15m & T-5m
    board pins) and `publish_nudge`; no idle or silence nudges unless explicitly
    enabled.
- **One agent**: a one-agent run uses the same stack, prompts, skills and policies
  as a larger team; only the number of workers differs.

### Networking, resource caps & proxy reliability
- **Isolation**: Default worker networking is `offline`: an internal Docker network
  with no route outside, shared by all of the stack's services. The host has no
  address on it either (`com.docker.network.bridge.inhibit_ipv4`; checked on
  Docker Engine 29.7), so the services it listens for on every interface (its
  SSH server, say) are out of the workers' reach; so is the network of the
  skills' agents. Workers use Gitea,
  Mattermost, `board-service` and `egress-proxy` on it; MySQL, the identity
  service and the routers are on it too and are protected by credentials the
  workers do not hold. Workers run as UID/GID `10000` with no external internet
  access. The edge proxy that publishes Gitea and Mattermost on the host listens
  on `127.0.0.1` only, unless the profile sets `EDGE_BIND` or, in ProgramBench,
  `PBENCH_PUBLIC_PORT` (a further Gitea port on every interface; see
  [core/docker/README.md](https://github.com/microsoft/Agensh/blob/v1.5/core/docker/README.md)).
- **Resource limits**: ProgramBench's and DeepSWE's stacks run in `pbench.slice`
  (80% host RAM, no swap, `TasksMax >= 120000`). ProgramBench caps each worker at
  64 GiB and each router at 8 GiB. DeepSWE preserves each pinned task's per-worker
  CPU/memory/time limits (typically 2 CPUs, 8,192 MiB, 5,400s inference, 1,800s
  separate verifier).
- **Proxy streaming & budgets**: All benchmarks share the model proxy
  (`core/proxy/model_proxy.py`, see [core/proxy/README.md](core/proxy/README.md)),
  which holds the gateway's credential and sends it to the gateway only, streams
  `text/event-stream` incrementally over HTTP/1.1 chunked encoding, enforces a 600s
  per-read timeout and a 15s pre-send connect timeout
  (`UPSTREAM_CONNECT_TIMEOUT_SECONDS`, retried via `UPSTREAM_RETRY_ATTEMPTS` without
  retrying post-connect reads), removes declarations of tools that ask a human,
  and logs usage. The 1 MiB tool-output budget (`tool_output_bytes`) is applied by
  each harness's own limits; the proxy additionally enforces it on Codex's
  Responses requests and, in ProgramBench, on Messages requests (in DeepSWE
  the harness alone bounds Messages requests).
- **Cleanroom version note**: This release uses `task_cleanroom_v6` consistently
  for ProgramBench reference extraction, worker builds, and evaluation. Earlier
  historical runs used `task_cleanroom`; always record your checkout revision,
  evaluator revision, and image digests when comparing across runs.

---

## 6. Security, Support & Contributing

### Security and support

Report security vulnerabilities privately as described in [SECURITY.md](SECURITY.md).
Never commit `.env.*`, `model.env`, `~/.pbench-upstream.env`, `~/.deepswe-upstream.env`,
or rendered Compose files containing secrets.

Use [GitHub Issues](https://github.com/microsoft/Agensh/issues) for bugs,
configuration questions, and feature requests. Include the commit SHA, benchmark
and harness used, steps to reproduce, and relevant logs with credentials removed.
This project is licensed under the [MIT License](LICENSE).

### Contributing

Python and shell sources use underscores between words. Service and data
directories (`board-service`, `mini-router`, `secret-service`, `nginx-edge`,
`mysql-init`), configuration files (`deepswe-hard.yaml`) and installed commands
(`run-cases`) are hyphenated, as are conventional tool-required names such as
`package-lock.json`. Harness-specific worker code lives in `core/agent/copilot`,
`core/agent/pi`, `core/agent/codex`, and `core/agent/claude`; shared runtime code
lives in `core/agent`.

Before sending a change, run the main checks CI runs. They need Python 3.11.4
or later, and Node.js 20.10 or later for the router:

```bash
for task in programbench deepswe software_project_example; do
  python3 -m skills check --skill-config "tasks/$task/skill_pack.py"
done
(cd core/mini-router && npm ci && npm run build)
```

Host scripts need Python 3.11.4 or later. What runs inside a worker's container
(`core/agent/`, `core/common/`, and the tester tools in
`tasks/programbench/tester/` and `tasks/deepswe/tester/`) runs on the
task image's own Python, which is 3.10 in ProgramBench's cleanroom images; CI
compiles it on 3.10.
`bash core/scripts/render_check.sh` shows what a change does to the rendered
prompts, profiles and Compose stacks.

Most contributions require agreeing to a Contributor License Agreement (CLA) at
[Contributor License Agreements](https://cla.opensource.microsoft.com). This
project has adopted the
[Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).

### Trademarks

This project may contain trademarks or logos for projects, products, or services.
Authorized use of Microsoft trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not
cause confusion or imply Microsoft sponsorship. Any use of third-party trademarks
or logos is subject to those third-party's policies.
