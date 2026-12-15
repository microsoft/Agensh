# Stack generator, prompt export, and snapshot utilities

| File | Purpose |
|---|---|
| `gen_compose_prod.py` | Renders a team's Compose stack: the shared services, the model proxy and one worker/router pair per agent, for the requested benchmark, team size, harness, network mode, and optional CI/human/label settings |
| `export_prompts.py` | Writes `docs/prompts.md`: for each benchmark the worker role and the tester's texts as they are given, every text of the task and the pack's default configuration, then the skills' own texts, the board's MCP tools, and the router's messages |
| `render_snapshot.py` | Deterministically renders prompts, profiles, and Compose outputs for diffing revisions (invoked by [`core/scripts/render_check.sh`](../scripts/render_check.sh)) |

## The stack generator

```bash
python3 core/tools/gen_compose_prod.py --benchmark programbench \
    --env-file .env.<profile> --output out/compose/<profile>.yml
```

- `--benchmark` names a directory of `tasks/` with a `compose_profile.py`. Its `PROFILE` dict says
  what the benchmark adds to the neutral stack (`DEFAULT_PROFILE` in the generator lists the
  fields): the board and channel names, the benchmark brief that every worker mounts at
  `/opt/agensh/prompts/` (the role is the run's skills', which write it where they share their
  files: `/opt/skills/prompts/agents.md`), more worker mounts and
  environment, a worker entrypoint, whether there is a CI runner, fixed subnets, and where the
  model proxy gets the gateway and its credential.
- The generator's inputs come from `--env-file` (or, without it, the process environment): the
  team size (`--workers`, or the profile's variable), `AGENT_HARNESS` and the harness settings,
  `AGENSH_NETWORK` (`offline`, `open`, or `allowlist`; `AGENSH_RUN_NETWORK`, which a pack that
  resolves the network per run writes, outranks it), `AGENSH_MODEL_ROUTE`, `AGENSH_HUMAN` (neither
  a worker's nor an administrator's account), `AGENSH_EVENT_CONTEXT`, `AGENSH_IMPORT_HISTORY`,
  `AGENSH_CI_GATE` with `AGENSH_REQUIRED_CHECKS` (`;`-separated) and `AGENSH_LABELS`,
  `AGENSH_EXTRA_MOUNTS`, `BOARD_ID`, `CHANNEL_NAME`, `WORKER_MEMORY` and `WORKER_CPUS`. With
  `--env-file`, only the file's values count, not the shell's.
- Gitea Actions and its runner are there only with `AGENSH_CI_GATE`, and only for a profile that
  allows a runner (`act_runner`; the software project example's does, ProgramBench's and
  DeepSWE's do not). A job is the team's code, run as root in a container of the worker image,
  and a workflow can add Docker options of its own: point `ACT_RUNNER_DOCKER_SOCKET` at a Docker
  daemon of the runner's own (a rootless one, say) rather than the host's, which is the default.
- Relative paths in the output resolve against `core/docker/`: run Compose with
  `--project-directory core/docker -f <output>`. With `--output` the file is replaced atomically.
- Every worker mounts this checkout's runtime files over its image's copies, and only its own
  harness's directory, so a run always uses the sources it was launched from.
- The edge proxy's two ports are published on `127.0.0.1` unless the env file sets `EDGE_BIND`; a
  ProgramBench env file that sets `PBENCH_PUBLIC_PORT` also publishes Gitea on that port on every interface.

Every worker container mounts the run's `<data>/skills/shared` directory at
`/opt/skills`, read-only: what the
[skills config handler](../../skills/README.md) publishes for the workers
(released test suites, compile/test reports, and prompt briefs/overrides).

ProgramBench submission and score utilities (`pbench_submission.py`,
`pbench_score_report.py`) live with its other scripts in
[`tasks/programbench/scripts/`](../../tasks/programbench/README.md).

## The prompt reference

`export_prompts.py` writes every prompt as a worker gets it to `docs/prompts.md`
(`--output FILE` for another place). The repository does not keep the file;
generate it to read a checkout's prompts:

```bash
(cd core/mini-router && npm ci && npm run build)
python3 core/tools/export_prompts.py
```
