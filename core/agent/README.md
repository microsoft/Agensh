# Agent runtime

Builds and supervises the selected Copilot, Pi, Codex or Claude Code harness. The router supplies
events over ACP; the worker's role ([the worker skill](../../skills/README.md#prompts)) supplies the cooperation
loop described in [the report](../../agensh.pdf).

| Path | Purpose |
|---|---|
| `Dockerfile.base` | Caches the upstream Gitea MCP binary in an artifact image |
| `Dockerfile` | Extends a task image (`TASK_IMAGE`: a ProgramBench v6 cleanroom, or a DeepSWE task image) with one selected harness, private Node and MCP tools |
| `entrypoint.sh` | Configures a team worker (or, as `entrypoint.sh standalone`, a skill's own agent) and starts the shared supervisor |
| [copilot/](copilot/) | Copilot setup, using its native ACP runtime |
| [pi/](pi/) | Pi configuration and native RPC-to-ACP adapter |
| [codex/](codex/) | Codex configuration and native app-server-to-ACP adapter |
| [claude/](claude/) | Native Claude Code stream-json sessions and ACP adapter |
| `acp_adapter.py` | What the Pi and Codex adapters share: JSON-RPC output, dispatch, the run loop and stopping a native process |
| `acp_bridge.py` | Serves the configured Unix socket, starts the non-root ACP child and handles cancellation |
| `acp_watchdog.py` | Watches Copilot's native log for failures that need the session reconnected |
| `acp_stdio.py` | Connects `docker exec` standard I/O to the ACP socket of a skill's standalone agent |
| `acp_events.py` | Reports a team worker's sessions, turns and tool calls for [harness skills](../../skills/README.md), and reads a skill's request to end a running turn |
| `archive.py` | Saves HOME/workspace state and validates shutdown archives before cleanup |
| `worker_session.py` | Archives ended team sessions, clears local context, installs ready identities and refreshes main |
| `check_harness.py` | Rejects missing, mismatched or combined harness installations |
| `harness_config.py` | Shared settings, versions, private config writes and native output preparation |
| `config/harness.json` | Selected harness/version, model, reasoning, prompt/output budgets and compaction |
| [config/](config/) | MCP server template and tool exclusions |
| [mcp/](mcp/) | The MCP servers a worker starts: the board's tools (`board.cjs`) and the notice wrapper around every server (`notice_shim.cjs`) |
| `askpass.sh` | Git credential helper for the entrypoints that fetch the team repository as root |

The root supervisor launches the harness as UID/GID 10000. Team workers use
`HOME=/opt/data/home` and workspace `/work`. ProgramBench's reference executable
is mounted separately so the child can run it without reading its bytes. Private Node is
installed under `/opt/agentrt` to preserve the task's existing toolchain.
The prompts are not in the image. The worker's role is the run's skills': they write it, with the
task's parts in it, where the skills share their files (`/opt/skills/prompts/agents.md`, or
`ROLE_PROMPT_FILE`), and the stack mounts the benchmark brief at
`/opt/agensh/prompts/benchmark_brief.md`. The entrypoint puts them together as
`/work/AGENTS.md`, and stops when one is missing or the role still has a part of the task's
(`${WORKER_<NAME>}`) left in it.
A task can name another workspace with `AGENT_WORKSPACE` so workers start
sessions and run the harness process there. The role prompt and MCP config stay in `/work`, so a refreshed
session never rewrites the repository's own `AGENTS.md`. For each worker account
the bridge installs the role prompt where the harness reads instructions in any
directory: `/opt/agensh-instructions` through `COPILOT_CUSTOM_INSTRUCTIONS_DIRS`
(Copilot), `$CODEX_HOME/AGENTS.md`, `$CLAUDE_CONFIG_DIR/CLAUDE.md`, or Pi's agent
directory. With `AGENT_WORKSPACE_KEEP_IGNORED=true`, session refresh keeps the
repository's ignored files, such as dependencies the task image installed.

With the ProgramBench scripts, use `--agent-harness copilot`, `pi`, `codex` or `claude`
for preparation and launch; the shipped configuration selects Copilot.
The scripts also accept `AGENT_HARNESS`; direct Docker builds use
`--build-arg AGENT_HARNESS=copilot|pi|codex|claude`. Use `--harness-version VERSION` for
an exact release; without one every harness runs its latest release, which is
looked up in the npm registry (`HARNESS_REGISTRY` names another) when images are
built and when a profile is generated, and recorded as an exact version for the
run. A launch runs its profile's release. `VERIFIED_VERSIONS` in
`harness_config.py` lists the releases this tree was last run with; the harness
check names them when a newer release no longer fits its adapter. The DeepSWE runner
names the harness (`copilot`, `claude` or `codex`) in its run configuration,
with `latest` or an exact release; its plan records the exact one.
Direct Docker builds must pass the selected harness's release as a build argument
(`COPILOT_CLI_VERSION`, `PI_CLI_VERSION`, `CODEX_CLI_VERSION` or
`CLAUDE_CLI_VERSION`, an exact version: the Dockerfile has no default and fails
without it). Only the selected harness's stages are built, which needs BuildKit,
Docker's default builder since version 23. Docker's final stage
contains only the selected harness. Pi uses `@earendil-works/pi-coding-agent`;
Copilot uses `@github/copilot`. Their default private Node versions are 22.19.0
and 22.14.0, respectively. Codex uses the native executable and its native Code
Mode host, copied from the selected npm artifact without its JavaScript launcher
or voice runtime.
Pi and Copilot need Node for their CLIs. Codex and Claude Code use native
executables but retain private Node (22.19.0 by default) for MCP helpers. Claude's
adapter retains stream-json sessions, tool events, interruption and resume.
Claude Code requires the Anthropic Messages API, Pi and Codex require
Responses, and Copilot uses Responses by default or Messages with
`COPILOT_PROVIDER_TYPE=anthropic`. A gateway used across all four harnesses needs both APIs. The
[reproduction guide](../../REPRODUCE.md#32-credentials--model-proxy-routes) lists the default paths.
npm is used only in install stages and is not added to the private runtime.
The task cleanroom's own tools are preserved.

Each image copies only its selected harness directory into `/opt/agensh`.
The bridge, archives, resource policy and MCP configuration stay shared at the
agent root. The shared MCP deny list is `config/mcp_deny_tools.json`; its
Copilot selector syntax is translated for Pi and Codex.

Shared defaults follow the Copilot experiment: a 272,000-token prompt budget,
80% compaction and a 1 MiB text-output budget. Copilot, Pi and Codex use a 95%
effective boundary (258,400 tokens at the default prompt budget) and the
600-second/five-native-retry reference profile;
Claude Code uses its native context and SDK retry behavior under the same
proxy deadline. The default `output_tokens: null` adds no Agensh generation-cap
override; native/provider limits still apply.
Headless Claude Code starts a turn of its own when a background Bash task ends,
and a prompt sent meanwhile waits behind it. The Claude adapter has Claude Code
echo each prompt (`--replay-user-messages`) and takes the turn that follows the
echo as the prompt's: a turn Claude Code started by itself is not forwarded,
and its result does not end the next prompt. A release that echoes no prompt
is read as before.
Pi's published ESM RPC entry runs the
reviewed native output-limit adjustments, including its separate MCP result cap.
Native truncation notices and full-output temporary files are preserved.
Codex retains its complete native catalog and Code Mode host, with native history
truncation and supported cell-budget defaults. The model proxy additionally caps
each tool result's text to the configured UTF-8 byte budget, including the
truncation notice; images and tool-call IDs are preserved. It does so in
Codex's Responses requests and in every Messages request of a stack that sets
`UPSTREAM_TOOL_OUTPUT_BYTES`, as ProgramBench's does for all harnesses
([core/proxy/README.md](../proxy/README.md)).
`config/harness.json` or `--harness-config` selects the model, reasoning effort,
prompt/output/tool budgets and compaction; timeout and retry controls are not
fields in that file. Pi's reviewed JS output constants and Codex's native catalog
are prepared in the container's writable layer before startup; changing budgets
does not require rebuilding.
Rebuild worker images after upgrading Agensh; launchers reject older configuration
profiles so stale images cannot silently keep the previous behavior.
Copilot uses its native provider, large-output and background-compaction controls.
Its provider is OpenAI Responses by default; `COPILOT_PROVIDER_TYPE=anthropic`
selects the Messages API, with an optional `COPILOT_PROVIDER_WIRE_MODEL`.
`COPILOT_EFFORT_FLAG` (`--effort` or `--reasoning-effort`) and
`COPILOT_NO_REMOTE_FLAG_ENABLED` follow what the installed release accepts;
`AGENT_DISABLE_WEB_SEARCH=true` denies the web tools and
`AGENT_EXPLICIT_MODEL=true` passes `--model` (both off by default).
The shared model proxy applies an optional generated-output token cap to Responses
generation and Messages requests while preserving smaller per-request caps.
Setting `compact_fraction` to `null` leaves
each harness's native compaction settings in place.
Claude receives `compact_fraction * 100` as its native compaction percentage.
Its actual threshold follows the selected release's native headroom and model
metadata; the adapter does not compensate using version-specific internal buffer
constants. See [the reproduction guide](../../REPRODUCE.md) for this difference.

Pi runs offline with the Responses API and direct MCP tool exposure. The same
MCP notice wrappers and tool exclusions apply to all harnesses. Pi's MCP
timeouts are converted from milliseconds to seconds. Sessions remain native
JSONL files under `~/.pi/agent/sessions`; ACP prompt completion waits for Pi's
`agent_settled` event, including native retries and compaction recovery.

Codex uses its native model catalog, including Code Mode and Responses Lite
when selected by the model. Its [app-server](https://learn.chatgpt.com/docs/app-server)
is configured for the local Responses proxy with external tool access limited
by the container. MCP timeouts are converted to seconds and excluded tools
become `disabled_tools`. The adapter waits for `turn/completed`, preserves
failure/interruption status and restores saved threads with `thread/resume`.
Native multi-agent tools, web search, app connectors and automatic updates
are disabled for the experiment.

The shared tool policy applies one MCP allowlist
across all harnesses. The shared wrapper hides and blocks unreviewed tools.
Codex persisted goals are disabled so the launcher/router own continuation;
the experiment proxy removes unsupported human-question tool declarations.
Copilot excludes cloud-session history and background-agent reads.
Skills are enabled in all four harnesses. Copilot exposes its native `skill`
tool; Pi and Codex discover skill instructions and load them with their file tools.
Claude exposes `Skill` but runs no sub-agents: its general `Agent` tool is excluded, its
built-in agent definitions are disabled, and a `PreToolUse` hook (`claude/skill_guard.py`)
refuses a skill whose frontmatter sets `context: fork`, so skills run inline.
Pi also passes workspace `.pi/skills` and ancestor `.agents/skills` directories
explicitly, so unattended project trust does not suppress those skills.

## MCP configuration

A skill's standalone agent has no team account and no MCP servers.

| File | Purpose |
|---|---|
| `config/mcp.json.tmpl` | Stdio Gitea, Mattermost and board servers, rendered to `/work/.mcp.json` |
| `config/mcp_allowed_tools.json` | Model-visible allowlist enforced by the notice wrapper |
| `config/mcp_deny_tools.json` | Native client exclusions for Copilot, Pi and Codex |
| `config/mcp_tool_metadata.json` | Reviewed description overrides for retained tools |

The entrypoint substitutes credentials, converts MCP timeouts to numbers and
omits the board server when `BOARD_SERVICE_URL` is unset. The bridge installs
ready credentials and concrete
Mattermost IDs for each worker generation. Server commands use
the private `${AGENT_NODE}` runtime. Copilot applies permission denials and
model-visible exclusions; Pi marks excluded tools `hidden` and retained tools
`direct`; Codex uses each MCP server's `disabled_tools` list. The wrapper also
filters advertised tools and rejects disabled calls before forwarding them for
all four harnesses, including Claude Code.
Copilot lists every MCP tool from the start of a session instead of deferring
them behind its tool search (`"deferTools": "never"` on each server in the
template, which the Pi adapter drops and the Claude Code and Codex adapters do
not copy): with an OpenAI Responses gateway, Copilot 1.0.122 sends the search's
items back with a null `call_id`, which the gateway refuses, so every later
request of the session fails. Claude Code's tool search is off as well
(`ENABLE_TOOL_SEARCH=false`).
The policy keeps 13 Gitea, 12 Mattermost and 5 board tools (`board_read`,
`board_write`, `board_grep`, `board_unfold` and `retire`). Description overrides
leave parameter schemas intact. An override names where the server puts the
description, or the places its releases put it (`paths`: the same server puts a
parameter's description inside `anyOf` or beside it, depending on the image's
Python libraries), and replaces the first that is there; one that matches none
is logged and leaves the tool as the server wrote it, so it never takes a
server's tools away. A wrapped server's tools declare no output schema, and
its results reach the harness as text only (structured content becomes its JSON
text): Claude Code and Codex show the model only the structured content of a
result that has one. The notices go in a text block of their own after the
tool's, which stays as the tool wrote it: a Codex Code Mode script that parses
a result still can. In Code Mode the model sees a result only as far as the
script prints it, which most scripts do whole (`text(await tools...)`).
The model sees each tool under its harness's name: `board-board_write` under
Copilot, `mcp__board__board_write` under Claude Code, Pi and Codex
(`mcp_tool_prefix` in `harness_config.py`). The entrypoint exports each server's
prefix (`MCP_BOARD`, `MCP_GITEA`, `MCP_MATTERMOST`) and fills it into the role
prompt; each MCP server gets its own as `MCP_TOOL_PREFIX`, with which the
wrapper names sibling tools in the servers' descriptions and the board server
names its tools in its own texts. The board service names them in its renders
with `MCP_BOARD`, which the stack generator gives it.
Codex's model catalog is generated in `/opt/agensh/codex/models.json` at build
time and is not checked into the repository.

## Events for harness skills

In a team, the bridge reports what its worker does (`acp_events.py`). It appends
`session.begin|end`, `turn.begin|end` and `tool.begin|end` to `events.jsonl`
beside its socket, each with a sequence number, the time, the slot, the account
and the session, and touches the file `activity` at most every five seconds
while the harness produces output, so that idleness can be told from a long
quiet turn. The [skill runtime](../../skills/README.md) reads both on the host,
where that directory is the worker's `acp` directory, and starts the skills they
trigger. A tool call's input is reported up to `ACP_EVENT_INPUT_CHARS` (2000)
characters.

A skill may end a running turn (`ctx.interrupt(agent)`). The runtime writes
`interrupt.json` in that directory with the generation's id; the bridge cancels
the prompt natively (`session/cancel`) and resets the connection if the turn
has not ended after `ACP_INTERRUPT_GRACE_SECONDS` (60), after which the router
reloads the session. A request for another generation is dropped. The directory
belongs to the worker's user, and the bridge, which runs as root, opens both
files without following links.

A skill's own agents are separate containers: the runtime starts each from an
environment of the task's adapter, by default this image with the standalone
entrypoint, so one harness session behind `/opt/data/acp.sock` with no team
account and no MCP servers, on a network where the model proxy is all there is.

## Shutdown and validation

The bridge serializes connections and cancels active prompts before stopping
the process tree. A worker generation ends only when the worker retires or at
shutdown. A connection failure, a harness
failure or a bridge restart keeps the generation's account, HOME and workspace,
and the reconnecting router reloads its native session; a bridge that restarts
inside an open generation installs that generation's account again before the
harness starts. Team retirement archives
ACP/native history, local records and interrupted Git changes outside agent
mounts before cleanup. The next generation has new worker accounts, current main
and the initial role prompt.
Pi, Codex and Claude Code keep native configuration in HOME, so the bridge
reruns the selected harness's setup after installing each session's account.
Patch summaries report progress without ending the session.

A failure does not take a worker out of the run unless it leaves state the next
session must not meet:

- A session's setup that fails (an identity file, the refresh of the checkout,
  the harness's configuration) closes the connection, and the router's next
  connection repeats it in the same generation: `session setup failed (...)` in
  the bridge's log.
- The ONBOARD note is published once, best-effort: when the board cannot be
  reached the session goes on without it (`ONBOARD not published (...)`).
- A harness that exits in the middle of a turn ends the connection, and the
  router's next connection continues the generation.
- What blocks the slot (`this slot serves no further session`) is a connection
  that left worker processes or trace writers running, or a generation that ended
  and could not be cleaned up. Shutdown ends the generation again; restarting the
  worker's container also recovers the slot: a generation that is still open is
  continued, and for one that ended the startup recovery archives what was left
  and marks the unfinished boot `interrupted` (a first boot has nothing to
  recover and is left as the image made it). A generation that a stopped bridge
  left neither ended nor able to continue gets its end recorded at the next start,
  so that the router rotates the slot's account. A startup recovery that cannot
  archive and clear the state leaves the slot blocked and says why
  (`startup recovery failed`); it does not stop the container.
- Ending a generation does not stop on one repository: a repository Git cannot
  read is named in the manifest (`unarchived`), and what `git clean` cannot
  remove stays. When the workspace is not `/work` (DeepSWE's `/app`), `/work` is
  archived and cleared too, and the role is installed again.
- A session refresh removes the lock files a killed Git process left in the
  worker's checkout, and moves `main` even where a linked worktree holds it. The
  checkout where the team's repository is kept is refreshed even when the
  predecessor pointed its `origin` elsewhere.
- The bridge reads `current-turn.json` and `interrupt.json`, and writes
  `events.jsonl` and `activity`, without following a link or waiting on a FIFO,
  and only as small regular files; one failed event write loses that event
  only.

The bridge runs as root and the worker owns its HOME, `/work` and the socket
directory across restarts, so every root write there reaches its directory
without following a link, and the entrypoint refuses to start when one of those
state directories is a symbolic link. Root's Python loads nothing the worker can
write either: scripts run with `-s` (no user site-packages under the worker's
HOME), inline code with `-I` (no current directory), and a stack's healthcheck
of the worker is a shell test.

At shutdown the bridge ends the generation that is still open as it ends one
that retires (its sessions and local records go to the generation's archive and
HOME is cleared), then seals the boot's archive of what remains of HOME and the
workspace, including Git and ignored files; setting
`AGENT_SHUTDOWN_ARCHIVE_IGNORED=false` leaves the workspace repository's ignored
files out and lists them in the manifest. The boot archive is skipped, and the
boot's manifest says why, only while a session is still stopping or worker
processes survive.
Shared archive helpers atomically seal each archive and record its size
and checksum. A bridge that was killed leaves its boot's record running; the
next boot marks it interrupted, and the check accepts it once that later boot's
shutdown archive is sealed, since it saves the same state. Archives are under
the run's `trajectories/<worker>/`. The runner validates them
(`archive.py check <data directory>`, which names each worker whose archives are
incomplete, with the status and error of the first one found) before it cleans up.

The team uses `/var/run/acp/agent.sock`; a skill's standalone agent uses
`/opt/data/acp.sock`. Either way the harness runs as UID and GID 10000; a
standalone agent takes another identity from `ACP_CHILD_UID` and `ACP_CHILD_GID`.

Build `core/agent/Dockerfile` from the repository root, or use
[`tasks/programbench/scripts/pbench_build_pertask_images.sh`](../../tasks/programbench/scripts/pbench_build_pertask_images.sh).
For direct builds, pass `--build-arg AGENT_HARNESS=copilot`, `pi`, `codex` or `claude` alongside
`TASK_IMAGE`, `AGENT_BASE_IMAGE` (the image `core/agent/Dockerfile.base` builds) and the harness's
release (`<HARNESS>_CLI_VERSION`). Team image names include the selected harness to avoid tag collisions.
The [generated Compose stack](../tools/README.md) also mounts prompts, config,
the bridge, archive helper and MCP adapters from the checkout.

Check an installed worker image without model credentials or network access:

```bash
docker run --rm --network none --entrypoint python3 IMAGE /opt/agensh/check_harness.py
```
