# The software project example

[`skill_pack.py`](skill_pack.py) is an example of a pack for a team that works
on a real repository rather than a benchmark task: it imports the repository's
history, gates merges on CI, syncs a backlog and delivers a branch upstream.
It uses the task-agnostic
[skills](../../skills/README.md) `worker` (the workers' role and kickoff, with
this pack's parts of the role: its work cycle and what it delivers), `ci_gate`
(main keeps passing its full suite;
only fix-main PRs merge while it fails), `peer_review` (`agensh/review` for the
`review_paths`, and for the `protected_paths`, which only the owner's approval
lets a PR change, and no PR without an owner), `backlog_sync`, `token_budget`, `issue_guard`,
`progress_digest`, `deadline`, `idle_watchdog` and `silence_watchdog`, with its
own defaults and texts. It shows what a task can add in its own pack: lifecycle
stages (`@config.lifecycle`: `prepare`, `sync`, `export`, `evaluate`; `prepare`
puts the CI gate's workflow in the imported repository) and a hook of its own,
`scheduled_sync`.

| Path | Responsibility |
|---|---|
| `skill_pack.py` | The pack: setup, parameters, the task's prompts (inline), lifecycle stages and hooks |
| `tools/policy.py` | The rules around the team repository besides the CI gate: the product owner's approval of protected paths (CODEOWNERS), and the network the checks and the final evaluation run on (the allowlist proxy and the model routes) |

Validate it with
`python3 -m skills check --skill-config tasks/software_project_example/skill_pack.py`,
and copy it as the start of a pack of your own: set its parameters and
`config.setup(...)` for your repository. What both the stack and the skills
read (the owner, the network, its domains, the model route and the token
budget) is set once at the top of the file, for both. The stack generator has the options
such a pack uses (`ci_gate`, `human`, `labels`, `import_history`,
`extra_mounts`, `model_route`, the `allowlist` network).

Its lifecycle steps (`python3 -m skills lifecycle prepare|sync|export|evaluate`)
are for the runner that drives such a project, and take their inputs from
`--context-json` or the environment (`AGENSH_TASK_OUT`, `AGENSH_GITEA_URL`,
`AGENSH_PROFILE`, `AGENSH_DATA_DIR`, `AGENT_IMAGE`, `DOCKER`). `prepare`
resolves the `auto` network and writes what the stack is to be rendered with
to `<task_out>/compose.env` (`AGENSH_RUN_NETWORK`, `AGENSH_ALLOW_DOMAINS`, and
as `AGENSH_TASK_PROMPTS` the directory where it renders the project's brief and
its parts of the role, `<task_out>/prompts/`, which the driver puts first among
the run's prompt directories); the scheduled upstream sync
runs when the skill runtime has `AGENSH_GITEA_URL`. `evaluate` runs the final
acceptance commands under the run's network policy (behind the allowlist
filter on the team network, or with no network when the stack is gone) and
holds the proxy's `/raw-final` route open for them, through the gate file in
the profile's data directory, so their model calls stay out of the team's
token budget.

There is no runner for it in this repository. What such a runner has to do
besides the lifecycle steps:

- Render the stack with `<task_out>/compose.env` and the CI gate, and give the
  Actions runner a Docker daemon of its own (`ACT_RUNNER_DOCKER_SOCKET`, see
  [`core/tools/README.md`](../../core/tools/README.md)): a job is the team's
  code, and a workflow can pass Docker options of its own.
- Push the prepared repository (`<task_out>/.seed_git`) as the administrator
  before the workers wake. The protected paths are held by the `agensh/review`
  status rather than Gitea's protected file patterns, which would refuse that
  push too.
- Put `<task_out>/prompts/` first among the run's prompt directories
  (`AGENSH_TASK_PROMPTS`): without it, the role's parts keep their
  placeholders (`${ACCEPTANCE_PR}`, `${PROTECTED_RULE}`, ...).
- Give the skill runtime `AGENSH_GITEA_URL` and `AGENSH_TASK_OUT` for the
  scheduled sync, act on the token budget's stop request (the pack's
  `before_pause` and `resume` texts are for pausing and resuming the run), and
  run `evaluate` once the workers are stopped. Each acceptance command has
  `acceptance_timeout` seconds; a SIGTERM closes the final-evaluation route.
- A planning round (one worker plans before the others start) would need the
  runner to hold the other workers' wakes; the pack has none.

## Optional OnToGraPh grounding

Use [`ontograph_grounding.py`](ontograph_grounding.py) as the skill config to
add business definitions from a pinned OnToGraPh release to the shared worker
brief. The operator supplies a local bundle, a digest from a trusted approval
or deployment channel, and the exact column labels shared by the team.
OnToGraPh checks bundle integrity against the digest and includes a term when
all its mapped columns are in that scope. The operator confirms the release is
current and approves sharing its projected definitions with every worker.
The brief includes the release ID.
[OnToGraPh integration guide](https://github.com/sev7enITA/OntoGraph/blob/efedc90f9b4539c5582e91e0495b8d420fa43e45/docs/AGENT-INTEGRATION.md)

From the Agensh checkout, run this example with Python 3.11.4 or later. It
uses a synthetic release. The host imports OnToGraPh while exporting prompts.

```bash
demo_dir="$(mktemp -d)"
ontograph="$demo_dir/OntoGraph"
git init -q "$ontograph"
git -C "$ontograph" fetch -q --depth 1 \
  https://github.com/sev7enITA/OntoGraph.git efedc90f9b4539c5582e91e0495b8d420fa43e45
git -C "$ontograph" checkout -q --detach FETCH_HEAD
projection_path="$ontograph${PYTHONPATH:+:$PYTHONPATH}"

config=tasks/software_project_example/ontograph_grounding.py
bundle="$ontograph/examples/sql_benchmark/studio-orders.release.json"
release=e13fa903680628d6d2482cf05be9baed02cc83e07d85e0916f98350d306a7f75
params="ontograph_bundle=$bundle,ontograph_release=$release"

PYTHONPATH="$projection_path" python3 -m skills export-prompts --skill-config "$config" --out-dir "$demo_dir/full" \
  --params "$params,ontograph_columns=[\"returns.received_units\",\"returns.status\"]"
PYTHONPATH="$projection_path" python3 -m skills export-prompts --skill-config "$config" --out-dir "$demo_dir/partial" \
  --params "$params,ontograph_columns=[\"returns.received_units\"]"
```

In `$demo_dir/full/briefs.md`, the glossary contains `Returned units`, which
counts received quantities for returns whose status is received. In
`$demo_dir/partial/briefs.md`, the same release has an empty term list because
the status column is absent. An unexpected release digest stops the export.

An omitted or empty column scope yields an empty glossary. With all three grounding
parameters omitted, the overlay skips the glossary and can run without
OnToGraPh installed. Agensh renders the brief once before workers start. Use
a shared scope for this example and enforce data permissions in the system
that provides the data.
