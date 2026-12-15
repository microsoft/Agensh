# Agensh on ProgramBench

ProgramBench v6 cleanroom integration for Agensh teams of any size; a one-agent
run is a team of one (`WORKERS=1`). For full prerequisites, image builds,
multi-harness launch commands, monitoring, and scoring instructions, see the root
[reproduction guide](../../REPRODUCE.md#3-part-i-programbench-experiments).

## Layout

| Path | Responsibility |
|---|---|
| `compose_profile.py` | ProgramBench's part of the team stack rendered by [`core/tools/gen_compose_prod.py`](../../core/tools/README.md): the reference executable mounted at `/opt/pbench/executable`, ProgramBench's brief, fixed subnets, the CI runner, and the model proxy's upstream, credential, limits and token ledger |
| `skill_pack.py` | ProgramBench's skill pack: the run's setup, the skills its runs use (`worker`, `deadline`, `idle_watchdog` and `publish_nudge`; `silence_watchdog`, `tester`, `token_budget` and `adaptive_n_agent` are in the pack and off unless a run names them) with their defaults, the tester's containers, and how a suite gets the reference program's results and the team's `main` is built and compared with them. The skills themselves are task-agnostic ([skills/README.md](../../skills/README.md)) |
| `prompts/` | ProgramBench's own texts: its version of the worker role (`agents.txt`, which speaks of the reference program, in place of the worker skill's), its work cycle and what it delivers (`worker/`), its parts of the tester's texts (`tester/`), the briefs, and its own wording of the idle nudge, the deadline reminders and the testers' assignments (`tester_coverage.txt`, and `tester_gaps.txt` for testers that probe the team's build). The skills' own texts are in their files ([skills/README.md](../../skills/README.md#prompts)) |
| `tester/` | What the tester's containers run: `pbench_test_runner.py` records what the reference program does for each case of a suite and compares a program with it (released to the workers with every suite, with `run.sh` to start it and `run-cases`, with which a worker reruns the suite on its build: `bash <suite>/run-cases` from its repository root), and `pbench_compiled_main.py` packages the team's compiled `main` for the testers to probe |
| `docker/pbench.slice` | Host systemd cgroup slice capping aggregate team memory (80% RAM, no swap) and `TasksMax >= 120000` |
| `docker/pbench_reboot_guard.service` | Host systemd unit that runs `scripts/pbench_reboot_guard.sh` on boot to stop leftover `agensh-*` stacks without deleting data |
| `scripts/Makefile` | Lifecycle commands for one profile's stack: `make -C tasks/programbench/scripts <target> PROFILE=pbench-single-node-<task>` (`help` lists them). The stack is rendered from `.env.<profile>` into `out/compose/<profile>.yml`; `up` first writes what the profile's skills begin a worker's session with, if no run has (`prep-role`), so its workers can start |
| `scripts/lib_setup.sh` | Shared by every entry point: the task table, the defaults of a launch, `pmake`, and the resolution of `--skill-config` and the harness flags |
| `scripts/pbench_gen_env.sh`, `scripts/pbench_profile.py` | Generate mode-600 `.env.pbench-single-node-<task-slug>` profiles with derived ports, subnets, image names, harness settings and every stack or run setting of the skill config; say what a launch expects of a profile |
| `scripts/pbench_build_pertask_images.sh` | Build per-task worker images (`agensh-agent-<task-slug>-<harness>:<tag>`) from `core/agent/Dockerfile` and verify installed tools |
| `scripts/lib_pbench_images.sh` | Resolves the reference cleanroom tag (it must be `task_cleanroom_v6`) for the launcher's preflight and `pbench_run.sh` |
| `scripts/launch_single_node.sh`, `scripts/lib_launch.sh` | Preflight checks (host slice/guard, live model probe of the URL the harness will request, image/prompt verification) and single-node team launch |
| `scripts/pbench_chain.sh`, `scripts/lib_eval_slots.sh`, `scripts/pbench_docker_sudo.sh` | One task's run, archive verification, trajectory copy (without the stack's tokens and the reference executable), cleanup and evaluation (bounded by host-wide evaluation slots, in `pbench.slice`), with the chain summary |
| `scripts/pbench_run.sh`, `scripts/git_askpass.sh` | Single-task stack bring-up, repository seeding (Git signs in through the askpass helper, so no password is in a URL or a clone), prompt export, wake ramp with kickoffs, skills runtime lifecycle, submission export, lifecycle dump, and shutdown |
| `scripts/pbench_skills.py` | Validates the selected `SKILL_CONFIG` (`--check`: its hooks, briefs, the workers' role and kickoff, and the wake schedule) and writes `<data>/control/run.json` and `<data>/skills/run.json`; `--export DIR` writes what the run's skills begin a worker's session with (`prompts/agents.md`, `prompts/kickoff.txt`, `briefs.md`) |
| `scripts/team_status.py` | Read-only status summary for a running team (containers, native activity, event queue, token usage, board entries, PRs): `team_status.py <profile>` |
| `scripts/pbench_reboot_guard.sh` | Boot-time guard script stopping running `agensh-*` Compose projects |
| `scripts/pbench_submission.py` | Exports final committed `main` HEAD into a ProgramBench `submission.tar.gz` archive |
| `scripts/pbench_score_report.py` | Computes canonical-kept scores from `<task-id>.eval.json` using ProgramBench's official helpers |

## Quick start (single-file skill config)

Run all commands from the repository root. Default skill steering lives in
ProgramBench's pack, [`skill_pack.py`](skill_pack.py) (see
[REPRODUCE.md](../../REPRODUCE.md#35-single-file-skill-config--steering) for
custom single-file configs that build on it):

```bash
bash tasks/programbench/scripts/pbench_build_pertask_images.sh --skill-config my_task.py
bash tasks/programbench/scripts/pbench_gen_env.sh --skill-config my_task.py
PREFLIGHT_ONLY=1 bash tasks/programbench/scripts/launch_single_node.sh --skill-config my_task.py
bash tasks/programbench/scripts/launch_single_node.sh --skill-config my_task.py
```

Lifecycle operations for a generated profile use the [Makefile](scripts/Makefile) in `scripts/`:

```bash
make -C tasks/programbench/scripts ps PROFILE="$PROFILE"
make -C tasks/programbench/scripts down PROFILE="$PROFILE"
make -C tasks/programbench/scripts clean PROFILE="$PROFILE"
```

## Profiles

A profile is the only source of a stack's settings: Compose is run without the
caller's environment (`core/scripts/compose.py`), apart from the run's own
variables. Settings come, lowest precedence first, from
`core/agent/config/harness.json` (or the file given with `--harness-config` in
its place), the skill config (`setup()`, then `for_task()`), the caller's
environment at generation, and `--agent-harness` / `--harness-version`. Regenerating
a profile keeps its passwords, a path appended to `ANTHROPIC_BASE_URL`, and every
line below its `# Local additions` marker (those lines replace the generated keys
they name, and until the profile is generated again every script reads a key's
last line, as Compose does); everything else is rewritten, so do not edit the
generated part. A value that Compose would read apart from the scripts (with `$`,
` #`, quotes around it or a line break) is refused at generation.

A chain that finds one of the profile's edge ports taken rewrites them for its
run and puts the profile back when it ends; `.env.<profile>.chain-orig` is its
backup meanwhile. A backup left by a chain that died is put back by the next
chain when it starts, if it is that same profile apart from its ports (otherwise
the chain refuses to start until one of the two is removed), and is removed when
the profile is generated again.

In a run with the tester (`SKILL_PARAMS=tester_enabled=true`, or `tester` among
its `SKILLS`), the testers probe a copy of the team's build that holds no source: Python runs
from bytecode under `runtime/`, and source files (`.sh` and `.js` among them) are
left out, so a program that reads them at run time behaves differently there.
Releases compare the cases on the build of `main` itself, made as the evaluator
makes it (an emptied workspace with a Git repository of it, then `./compile.sh`).

## What a launch reports

`out/single-node.driver.log` reports `ALL DONE`, `ALL DONE (n evaluation(s)
skipped on request)` or `FINISHED WITH ERRORS: ...`, then a closing
`=== single-node launch single-node.<RUN_ID> complete ===` or `... finished with errors ===`
line (exit status 1). Each task's `out/chain-<profile>.summary` has `LAUNCH`,
`RUN`, `EVAL`, `NOTE` and `SCORE` lines (`SCORE` is a quick check over every row of the
evaluation, not its score: `scripts/pbench_score_report.py` gives that), and marker files in the run's output
name what went wrong (`RUN_FAILED`, `RUN_PAUSED`, `EXPORT_FAILED`, `ARCHIVES_INCOMPLETE`,
`SKILLS_RUNTIME_DIED`, `WAKE_INCOMPLETE`). An evaluation that ended in an error
(a compile step that failed or timed out) is an `EVAL ... FAILED` line, not a
score, and its submission is left to be evaluated again. The output is `out/<profile>/<task>/`
during the run and after a pause, `out/<profile>/<task>.<suffix>.aborted/` after a failed run or
export, `out/<profile>/<task>.<suffix>.archived/` after an evaluation, and it is
copied to `<trajectory>/out/`. Nothing is salvaged automatically after an interruption; the
[reproduction guide](../../REPRODUCE.md#stopping-cleanup-and-recovery) has the
steps to keep or discard the interrupted work.
