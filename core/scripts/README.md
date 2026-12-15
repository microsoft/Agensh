# Core host scripts

Host utilities that no benchmark owns; run commands from the repository root.
Benchmark launchers live with their benchmark under [`tasks/`](../../tasks/README.md), and
the model proxy and egress filter in [`core/proxy/`](../proxy/README.md).

| File | Responsibility |
|---|---|
| `compose.py` | Runs a Compose command with a minimal environment, so that only the profile (`--env-file`) decides what a stack is: Compose prefers the caller's environment to its env file, and a variable left over in a shell would silently replace the profile's value. The run's own variables (`AGENSH_RUN_START_MS`, and each `--forward NAME`) are passed on, through `sudo` when `--sudo` names one; no credential is put on a command line |
| `render_check.sh` | Compares rendered prompts, profiles, and Compose files against a base Git ref via [`core/tools/render_snapshot.py`](../tools/render_snapshot.py); exit status 3 means the rendered outputs differ |

What the harness does during a run beyond the worker loop (deadline reminders,
idle/silence watchdogs, publish nudge, independent testers) lives in
the single-file Python [skills config handler](../../skills/README.md).

All runners resolve shared harness settings through
[`core/agent/harness_config.py`](../agent/harness_config.py).
The ProgramBench scripts use
[`core/agent/config/harness.json`](../agent/config/harness.json) by default;
`--harness-config` names another file of defaults for model, reasoning effort,
prompt and output budgets, and compaction. Pass `--agent-harness copilot`,
`--agent-harness pi`, `--agent-harness codex`, or `--agent-harness claude`
consistently to profile generation, image builds, and launch, with
`--harness-version VERSION` to select an exact release. Without it each harness
runs its latest release, found when the images are built and the profile is
generated; their image names include the harness:
`agensh-agent-<task-slug>-<harness>:<tag>`.
The DeepSWE runner takes the harness (`copilot`, `claude` or `codex`), its release (`latest`
or an exact one), the model and the budgets from its run configuration, with defaults of its
own (see [`tasks/deepswe/`](../../tasks/deepswe/README.md)); its images are named
`agensh-<benchmark>-worker:<task>-<tag>`.
The shared MCP allowlist is in [`core/agent/config/mcp_allowed_tools.json`](../agent/config/mcp_allowed_tools.json).
