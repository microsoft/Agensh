# Agent runtime

What runs one worker of a team on this system: its setup, its bridge, the adapter of the harness it runs,
and the MCP servers its sessions get. The router supplies events over ACP; the worker's role
([the worker skill](../../skills/README.md#prompts)) supplies the cooperation loop described in
[the report](../../agensh.pdf).

A worker is a session of the harness the team was launched from (Claude Code, Codex or Copilot) or of the one
that was named for it (Pi and Antigravity CLI too), **as it is installed on this system**: the user's own command, login, model and settings. It runs as the user, in
a checkout of the team's repository, and nothing of it is in a container or an image. What the team adds
to the user's harness is given to each session when it starts and written nowhere in the user's own
configuration (Codex, which records a directory it works in without a sandbox as a project the user
trusts, is given each worker's checkout as trusted with the rest, so that it records nothing).

| Path | Purpose |
|---|---|
| `worker_setup.py` | Prepares one worker (the launcher starts it for each slot): renders its role and its MCP servers into the worker's own directory, runs the harness's setup, then becomes the bridge |
| `acp_bridge.py` | Serves the worker's Unix socket, starts the harness's adapter for each connection, records what passes, and ends the generation on retirement or shutdown |
| `session_init.py`, `processes.py` | The first process of each harness session, which takes the session's orphans, and how a worker's processes are found |
| [claude/](claude/) | Claude Code: headless stream-json sessions behind an ACP adapter (`acp.py`), the settings a team session adds (`config.py`), what goes on beside a prompt's turn (`work.py`), and the guard that keeps workers from launching teams and, in the reduced set, skills inline (`skill_guard.py`) |
| [codex/](codex/) | Codex: its app-server behind an ACP adapter (`acp.py`), configured with overrides on its command line (`config.py`), and what goes on beside a prompt's turn (`work.py`) |
| [copilot/](copilot/) | Copilot: its own ACP server (`acp.py` starts it), with the team's arguments and environment (`config.py`) |
| [pi/](pi/) | Pi: its RPC mode behind an ACP adapter (`acp.py`), what a team session adds (`config.py`), and the extension that gives the session the team's MCP servers (`team.mjs`) |
| [agy/](agy/) | Antigravity CLI: its own ACP server (`agy acp`) behind an adapter (`acp.py`) that gives each session the team's role, MCP servers and model, and the team's MCP servers in ACP's form (`config.py`) |
| `acp_adapter.py` | What the Codex, Pi and agy adapters are built on: JSON-RPC output, dispatch, the run loop and stopping a native process; and, for every harness, what a cancellation asks for and how a cancelled prompt is answered |
| `acp_watchdog.py` | Watches Copilot's own log for failures that need the session reconnected |
| `acp_events.py` | Reports a worker's sessions, turns and tool calls for [the skills](../../skills/README.md), and reads a skill's request to end a running turn |
| `usage_record.py` | A generation's token use as its harness says it, kept in the generation's archive (`usage.json`) for the launcher's bar: Claude Code's calls as they stream and its totals, Codex's totals, Pi's calls, and Copilot's calls from its own log of the session, with what it says a turn used |
| `worker_session.py` | A generation's files: the account's configuration, the checkout's refresh, the archive of what the generation leaves, and the cleanup after it |
| `archive.py` | Seals archives with their size and checksum, and checks a run's archives (`archive.py check <run directory>`) |
| `harness_config.py` | The harness settings a run may name (model, reasoning effort, budgets), each harness's command and tool-name prefix, and where each keeps a session's own record |
| `config/harness.json` | Those settings' defaults: none, so that a session has the harness's own. `HARNESS_CONFIG` in the environment of the start names another file of them |
| [config/](config/) | The MCP server template, the tools the team uses and the ones it leaves out |
| [mcp/](mcp/) | The MCP servers a worker starts: the board's tools (`board.cjs`) and the notice wrapper around every server (`notice_shim.cjs`) |

## A worker's files

The launcher gives each worker slot a directory of its own in the run's data, a checkout, and a place for
its socket:

    <run>/agents/<worker>/config/   the role (AGENTS.md), the MCP servers (mcp.json), Git's identity and
                                    credentials for the team's repository, and what the harness's setup makes
                                    of them; written anew for each generation's account
    <run>/agents/<worker>/state/    what the router keeps for the generation (group-messages/)
    <tmp>/agensh-<uid>/<run's hash>-tmp/<n>/   the generation's TMPDIR: a short path, so that a socket a
                                    program puts there fits a socket's 107 bytes; removed with the run
    <run>/work/<worker>/            the checkout of the team's repository, where the session runs
    <run>/acp/<worker>/             the bridge's socket and its records for the router, the board and the skills
    <run>/trajectories/<worker>/    each generation's archive; in it `usage.json`, what the generation's
                                    model calls have used so far, as its harness says it (`usage_record.py`:
                                    written by the harness's adapter, or by the bridge for a harness that
                                    speaks ACP itself), which the launcher shows beside the agent

`worker_setup.py` reads everything from its environment (its header lists the variables; `agensh/team.py`
sets them). The role is the run's skills': they write it, with the task's parts in it, to
`<run>/skills/shared/prompts/agents.md`, and the setup fills in the worker's own values, what the run's
skills tell the workers, and a benchmark's standing brief when the run has one. What can differ from one
session of the slot to the next is the bridge's to fill in: the account, the chat's IDs, and the team's size and
its highest number (`${TEAM_WORKERS}`, `${LAST_WORKER}`), which change when workers are added or removed. It stops when the role is
missing or still has a part of the task's (`${WORKER_<NAME>}`) left in it. The role and the MCP
configuration stay outside the checkout, so a repository's own `AGENTS.md` is never rewritten.

The harness's child processes get the account's tokens, the worker's own Git configuration
(`GIT_CONFIG_GLOBAL`: the account's identity and its credentials for the team's Gitea, none of the
user's, and no Git LFS filter, whatever the system's own configuration has: the team's repository holds
no LFS objects), `AGENSH_WORKER=1`, and the worker's tag (`AGENSH_WORKER_TAG`). What makes Git ask the
user or commit as the user (`GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_AUTHOR_*`, `GIT_COMMITTER_*`) is not
passed on, and neither is what configures Git from the environment above every file or names a program
for it to start (`GIT_CONFIG_COUNT` with its keys and values, `GIT_CONFIG_PARAMETERS`,
`GIT_EXTERNAL_DIFF`, an editor, a pager); what says how a server is reached and trusted (a proxy, a
certificate authority, `GIT_SSH_COMMAND`) stays.

**A worker's processes.** The harness is started below a small process of its own
(`session_init.py`), the first of its process session, which asks the kernel for the session's orphans:
a program that a tool leaves running, and that detaches from the harness, stays below it. So a worker's
processes are found three ways (`processes.py`): by the harness's process session, by the worker's tag
in their environment, and by being started, however indirectly, from either. A program that left the
session, was started with another environment or wrote its title over it (Redis and nginx do) is found
by the third. One that another program starts for the worker is found by none (a container, a unit of `systemd --user`,
a window in a tmux server that was running already). When the harness exits, the first process stops what it left; when the bridge ends a
session it stops them all, the first process last. A bridge that starts where an earlier one was killed
stops what that one's session left before it serves its own.

## The harnesses

**Which of the harness's own tools a worker has** is said by the run's pack
(`config.setup(harness_tools=...)`), and reaches the worker as `AGENT_HARNESS_TOOLS`. With `all`, which
the agensh skill's pack asks for, a worker is the harness as its user has it, sub-agents included; left out is
only what waits for a user, since nobody is there, what has Claude Code wake itself at some time, since a
run would never end by itself with a wake-up that repeats, and Claude Code's messages between sessions, which would reach the user's
and other teams' sessions. Any other worker, a benchmark's above all, and a
skill's own agent have the reduced set. The list of the team's own MCP tools is the same in both, but for
`board_edit` and `board_delete`, which the pack asks for by itself (`board_edits`; `BOARD_EDITS` in the board server's environment).

**What goes on beside a turn.** With all of its tools (under Codex with the reduced set too) a worker may end its turn while a sub-agent of its
goes on. The adapters of Claude Code and Codex tell the bridge all that is at work beside the prompts' turns
each time it changes (`_agensh/agents`, which the router gets too): sub-agents and workflows,
and a turn the harness began by itself. It becomes `agent.begin` and
`agent.end` (below), and such a worker is taken to be neither idle nor silent. What a sub-agent says and does
is a sign of life and nothing else: no message, tool call or end of the worker's. Its tokens are counted
with the worker's, and it ends with the worker's session.

**A turn that is ended for a message.** For a message that interrupts (the user's; where the run's pack
has it so, a peer's direct one and a post that mentions the worker) the [router](../mini-router/README.md) sends
`session/cancel` and says with it that a prompt follows at once (`_meta`: `agensh.promptFollows`). That
ends the running prompt, one that waits, and a turn the harness began by itself, also behind a command that
hangs; the next prompt is in the same session, with everything it held before. What the worker has in the
background goes on. Claude Code's interrupt and Copilot's cancellation would end the sub-agents too: there the
running prompt is answered at once (by Claude Code's adapter, for Copilot by the bridge), and the prompt that
follows ends the turn. The answer to a cancelled prompt says whether it is in the conversation all the same
(`_meta`: `agensh.kept`; of Copilot this is read from its log of the session): one that is not, the router
gives again. What becomes of what was under way:

| | Claude Code 2.1.312 | Codex 0.180 | Copilot 1.0.129 | Pi 1.11.0 | agy 1.6.7 |
|---|---|---|---|---|---|
| a command the turn waited for | ended | goes on; Codex tells the worker, with its id | ended | ended | ended |
| a command in the background | goes on | goes on | goes on | Pi has none | ended |
| a sub-agent the turn waited for | ended | goes on | goes on | Pi has none | ended |
| a sub-agent in the background | goes on | goes on | goes on | Pi has none | ended |
| a call of an MCP tool | given up; the server is told | given up; the server is told | given up; the server is told | given up; the server is told | given up; the server is told |

A Claude Code that cannot end a turn for a message and say when it begins on it (the capabilities
`interrupt_send_now_v1` and `msg_lifecycle_v1`) is interrupted, sub-agents and all. A harness that has not turned
to the new prompt after `ACP_INTERRUPT_GRACE_SECONDS` (60) has its connection ended: the router loads the session
again and repeats the prompt.

Where direct messages interrupt (`DIRECT_MESSAGES`), a notice (below) that a result carried and that did not
come into the conversation is shown again (the board's `/unshown`), twice rather than never: one in the result of
a call that was given up (`mcp/notice_shim.cjs`), and what a harness that was stopped had been given after it last
said something (`acp_bridge.py`). One that a script of Codex's Code Mode had when it was ended with its turn is not:
it stays on the board, where the worker finds it with `board_read`.

- **Claude Code** is run headless (`claude --print --input-format stream-json --output-format
  stream-json`), with the user's own configuration directory. A team session adds: what it leaves out of
  Claude Code's tools (`--disallowedTools`: the questions to the user, plan mode and wake-ups, and with
  `AGENT_DISABLE_WEB_SEARCH=true` the web tools; for the reduced set a fixed list, `--tools`, without
  sub-agents), the team's MCP servers and no
  others (`--strict-mcp-config`), a settings file (`--settings`: no memory kept between generations, no messages to
  other sessions, the skill guard, output limits) and the role as part of the system prompt
  (`--append-system-prompt-file`). Headless Claude Code starts a turn of its own when a background
  task or a sub-agent ends, and a prompt sent meanwhile waits behind it: the adapter has Claude Code echo each
  prompt (`--replay-user-messages`) and takes the turn that follows the echo as the prompt's.
- **Codex** is run as `codex app-server`, with the user's `CODEX_HOME`. The team's configuration is
  given as `-c key=value` overrides when it starts (no approvals, for the reduced set no
  sub-agents or persisted goals, the team's MCP servers with the tools it leaves out as `disabled_tools`) and the role as the thread's
  developer instructions. No credential is among the arguments: the MCP servers take the account's
  tokens and the board's token from the session's environment, which Codex passes on by name
  (`env_vars`). The user's own `shell_environment_policy` holds for a worker's commands: what it keeps
  from the commands Codex runs is kept from a worker's. What the team needs in them is added by name when
  the thread starts (`command_environment` in `codex/config.py`): the account and its tokens, the
  worker's Git configuration and temporary directory, the marks its processes are found by, `NO_PROXY`,
  the variables of `--worker-env`, and, for a Gitea on another host, the proxy and the certificate
  authorities. Codex merges an override into what the user's configuration
  has under the same name, so an MCP server of the user's own that is named `gitea`, `mattermost` or
  `board` would be mixed with the team's: `agensh start` refuses a team of Codex workers over one.
  A sub-agent is a thread of its own. Codex does not wake the worker's thread when one is done: the adapter
  gives the answer to the worker's next prompt, or begins a turn with it when the worker is in none. The
  reduced set turns off `features.multi_agent`, which Codex 0.180 heeds for its older kind of sub-agents
  alone: a model it selects the newer kind for (`gpt-6.1-sol`) has them all the same, and they are followed in the
  same way, unless the pack turns them
  off with `codex_config={'agents.enabled': False}` (any setting of Codex's, given as one more override).
- **Copilot** speaks ACP itself (`copilot --acp`). The team's arguments add its MCP servers
  (`--additional-mcp-config`), deny the tools of theirs that the team leaves out, and turn off its questions
  to the user. With the reduced set of its own tools (above all a benchmark's) they also turn off
  sub-agents, cloud-session history, the stored memories and Copilot's built-in MCP servers. Copilot
  answers a prompt only when the sub-agents and the background commands it started are done: a worker that
  has nothing to do but wait for them gets an event after that, and a message that interrupts at once.
  When they begin and are done is read from its log of the session. The role reaches it through `COPILOT_CUSTOM_INSTRUCTIONS_DIRS`, and the
  run's model through `COPILOT_MODEL` (as `--model`, an ACP session refuses the `<provider>/<model>` names
  of the user's own providers).
- **Pi** is run as `pi --mode rpc`, with the user's configuration directory (`~/.pi/agent`): its login and
  models, its settings and its extensions. The role is part of the system prompt (`--append-system-prompt`). The
  team's MCP servers come from an extension that is loaded for the session alone (`pi/team.mjs`): it registers
  them with every tool declared to the model but those the team leaves out, holds the first prompt until they
  are connected (Pi itself waits ten seconds, then begins without them), and gives the model their results
  whole, of which Pi cuts the middle out over 20 KB. A server in the user's `mcp.json` takes the place of one
  of the same name: `agensh start` refuses a team of Pi workers over one named `gitea`, `mattermost` or
  `board`. What the repository has for Pi to load (`.pi/`) needs a trust that nobody is there to give and is
  left out, but for its skills; a dialog of an extension is answered as cancelled. Pi has no sub-agents and no
  web tools of its own, so the reduced set is the same as all of its tools (`AGENT_DISABLE_WEB_SEARCH=true`
  leaves out the tools of extensions with `web` in their name). Its context window, output limit and
  compaction are its own settings: a run cannot name them (a benchmark's entry point writes them into Pi's files
  in the container, `tasks/common/entry.py`).
- **agy** (Antigravity CLI) is run as `agy acp --dangerously-skip-permissions`, with the user's `~/.gemini`: its
  login, settings, rules and hooks. It takes the rest with the requests that open a session, which the router sends
  without them: the adapter adds the role (`_meta`: `antigravity.systemPrompt.append`) and the team's MCP servers, with
  every tool declared to the model (`eagerMcpServers`), and sets the model and the thinking level before the router
  has its answer, for a loaded session as well, which begins with the user's default again. agy says a turn's
  token use so far after every model call; the adapter adds the turns up. A server of the user's that is named as
  one of the team's has the team's renamed: `agensh start` refuses that. What a sub-agent does, and the
  tokens it uses, are not in what agy says, and it keeps a turn open until the commands and the sub-agents that the
  worker left running are done.

A run may name a model and a reasoning effort for its workers (`agensh start --model/--effort`); what it
does not name is as in the harness session that starts the team, which `harness_config.py` reads from the
harness's own record of that session (`session_choice`), and outside one the harness's own. `VERIFIED_VERSIONS` in `harness_config.py` lists the releases this
tree was last run with. Skills stay enabled in every harness. In the reduced set a worker's Claude Code runs them inline
(`claude/skill_guard.py` refuses one that would fork into a sub-agent); it always refuses the `agensh` skill
itself, and `agensh start` refuses to run under `AGENSH_WORKER=1`: a worker does not launch a team.

## MCP configuration

| File | Purpose |
|---|---|
| `config/mcp.json.tmpl` | Stdio Gitea, Mattermost and board servers, rendered to `<worker>/config/mcp.json` |
| `config/mcp_allowed_tools.json` | The tools the model sees, enforced by the notice wrapper |
| `config/mcp_deny_tools.json` | The same exclusions as the harness's own client takes them (Codex, Copilot and Pi) |
| `config/mcp_tool_metadata.json` | Reviewed description overrides for retained tools |

The servers are the ones `install.sh` installed (`gitea-mcp`, `mcp-server-mattermost`) and the board's
(`mcp/board.cjs`), each started through the skill's own Node behind `mcp/notice_shim.cjs`. The wrapper
filters the advertised tools, rejects calls to the others, and appends what reaches the worker mid-turn
(a direct message where it does not interrupt the turn, a peer's new board entry, a skill's notice) to the tool result the worker was waiting
for; an answer of the board that does not come, or is cut off, is no answer, and the tool result is
passed on without it. Copilot shows its model only the beginning of a result of more than about 20 KB: behind such a one
nothing is put, and what does not fit waits for the next. A sub-agent of the worker calls the same servers: its results get nothing of this,
which waits for the worker's own next call or turn, and its `retire` is refused. Whose a call is, the
request says (Codex, agy) or the bridge, which keeps it in `callers.json` beside its socket
(`MCP_CALLERS_FILE`, only for a worker that has its harness's own tools, and for Codex and agy). The wrapper also refuses a
message that would reach a retired account: a direct message to one, and a
post in any channel that mentions one (`Account @name is retired. Try to address the issue yourself`;
the same post without the `@` goes through); where they interrupt (`DIRECT_MESSAGES`), a worker ID passes as long
as another account holds the slot, and the wrapper looks once more
after a message was sent, and says the same of an account that retired in between. The Gitea server checks the certificate of a Gitea that is
neither on this host nor reached over plain HTTP (`GITEA_INSECURE`), as the worker's Git does. Every
server asks the board with the run's board token (`BOARD_TOKEN`). The board server's `retire` tool takes the worker's answer to the retirement
question, `more_work` (`yes` or `no`): the board hands it to the bridge with the retirement, and the
identity service then replaces the worker or closes its slot
([secret-service](../secret-service/README.md)). In a run that replaces every worker (`REPLACE_RETIRED=always`)
the tool asks for no answer, in the words it had in 1.5.

The model sees each tool under its harness's name: `board-board_write` under Copilot,
`mcp__board__board_write` under Claude Code, Codex and Pi, `mcp_board_board_write` under agy (`mcp_tool_prefix` in `harness_config.py`); the
role and every skill's text name the tools so (`${MCP_BOARD}`, `${MCP_GITEA}`, `${MCP_MATTERMOST}`).
A wrapped server's tools declare no output schema, and its results reach the harness as text only.

## Events for the skills

The bridge reports what its worker does (`acp_events.py`). It appends `session.begin|end`,
`turn.begin|end`, `tool.begin|end` and `agent.begin|end` (a sub-agent of the worker's, or what else goes on
beside its turn: above) to `events.jsonl` beside its socket, each with a sequence number,
the time, the slot, the account and the session, and touches the file `activity` at most every five
seconds while the harness produces output, so that idleness can be told from a long quiet turn. A
`session.end` for a retirement carries the worker's answer (`more_work`), and a `turn.end` for a prompt
the harness failed what the harness said (`error`). A session that could not be set up, opened or
reloaded is a `session.error`, with why, and so is a harness that ends by itself before it has taken a
prompt (it could not start; its last words are in the generation's `stderr.log`): the launcher reads these
to tell a team that works from one whose prompts or sessions only fail. The
[skill runtime](../../skills/README.md) reads both and starts the skills they trigger.

What the worker says between its tool calls, as a user of its session would read it, is in `messages.jsonl` in the same
directory, one line for each message once it is whole: not its thinking, and not what its sub-agents say. The launcher
shows the team's newest messages (`agensh/bar.py`) and prints them all (`agensh messages`). What the harness says
of itself is in `notices.jsonl` instead, each with its level (`Info:`, `Warning:`, `Error:`): calls that failed and were tried
again, usage limits, a compaction, an error that ended a turn. Copilot writes these among its messages; the adapters of the
others send the bridge what their harness's events say (`_agensh/notice`, which the router passes over).

A skill may end a running turn (`ctx.interrupt(agent)`): the runtime writes `interrupt.json` in that
directory with the generation's id; the bridge cancels the prompt natively (`session/cancel`; with Claude Code
and Copilot this ends the worker's sub-agents too) and resets
the connection if the turn has not ended after `ACP_INTERRUPT_GRACE_SECONDS` (60), after which the router
reloads the session.

A skill's own agent (the adaptive team size's checker) is one session of the run's harness in a directory
of its own, with no account in the team, no MCP servers and no role.

## Generations, shutdown and archives

A worker generation ends only when the worker retires or at shutdown. A connection failure, a harness
failure or a bridge restart keeps the generation's account and state, and the reconnecting router reloads
its native session. When a generation ends, the bridge stops every process of the worker (the harness's
session and whatever carries the worker's tag), archives what the generation leaves and clears it, and
only then records the generation's end (`<generation>.end.json` beside the socket). That record is what
the router rotates the slot's account on and what the launcher stops a closed slot's bridge on, so
neither happens under an archive that is still being written; a bridge that takes the place of one that
was killed finds a generation without it unended, and its retirement in the marker the board left
(`<generation>.retire.json`). A connection that waited behind an ending and was closed meanwhile by its
router is not served. The archive:

- `state.tar.gz`: the generation's state directory, its role as its account had it, from the checkout the
  tracked changes it did not commit (as a patch), its untracked files that Git does not ignore and the
  names of its local branches, and a copy of the harness's own record of its sessions (from where the
  harness keeps them for the user);
- `acp-in.jsonl`, `acp-out.jsonl`, `stderr.log`: what passed between the router and the harness;
- `manifest.json`: the account, the sessions, the checkout's head, the archive's size and checksum, and why
  it ended.

A repository of its own that the generation left in its checkout (a clone, a linked worktree: Git lists
it as one untracked entry and does not look into it) is moved out whole, to
`<run>/agents/<worker>/left/<generation>/`, with its commits and its uncommitted changes; the manifest
names it and where it is (`set_aside`, written before anything is moved, so that an ending that is
tried again loses no record). The checkout is then cleaned (`git clean`, ignored files too unless
`AGENT_WORKSPACE_KEEP_IGNORED=true`; a repository of its own under an ignored path, a build's or a package
manager's, goes with them) and, for the next generation, taken to the team's `main` with the new
account's credentials. First the checkout's own Git configuration is cleared of what is not the next
holder's: remotes and push URLs, address rewrites, credentials and request headers, an identity,
signing, and the programs Git would start for it (filters, one for Git LFS among them, diff and merge
drivers, aliases, a hooks directory, a pager, an editor), with the team's repository as its one remote.
Then what a Git command of the last holder left half done (a rebase stopped on a conflict, a pick, a
bisection) is ended and the files are taken back to what is committed, which runs no filter of the last
holder's. The same is taken
out of the configuration of every submodule the checkout holds, which is left without a remote
(`git submodule sync` names the repository's own address for it again). Nothing of the user's own home
is archived or cleared.

A checkout that Git cannot take to the team's `main` (an index or objects that cannot be read, files of
its own where `main` has files now, a branch that stands in `main`'s way) does not keep its slot
without a worker: it is kept as it is beside the workspace (`<workspace>.<id>.aside`), and the workspace
is cloned anew. A checkout that Git could not read when its generation ended is not cleaned, so that
what could not be archived is still in the directory that is kept. When it is the team's repository that
does not answer, nothing is set aside, and the next connection tries again.

What a worker leaves that cannot be archived is named in the manifest (`unarchived`) and left out, and
the entries beside it are archived: a file nobody can read, a name that cannot be written, a path
longer than the kernel takes. A tree that cannot be written to (Go's module cache) is made writable and
removed. What cannot be removed at all (another user's files, which a container the worker ran can
leave) does not keep the slot from its next generation: the state or temporary directory it is in is
set aside whole (`<name>.left-<id>`, named in the manifest as `unremoved`) and an empty one takes its
place.

A worker's checkout is a clone of the team's repository, which its first generation makes. A run that
is started with `agensh start --workspace-from DIR` gives every worker a copy of the checkout at DIR
instead, made before the run's clock starts, with whatever is installed and built there and not
committed (a benchmark's task image has its dependencies so); the first generation takes the copy to the
team's `main`, and what Git ignores in it is kept from one generation to the next. The checkout at DIR
must keep its repository in itself (a linked worktree's or a submodule's is elsewhere, and a copy would
share it).

A failure does not take a worker out of the run unless it leaves state the next session must not meet: a
session's setup that fails closes the connection and is repeated on the router's next one; a harness that
exits in the middle of a turn ends the connection, and the next continues the generation; what blocks the
slot (`this slot serves no further session`) is a connection that left worker processes or trace writers
running, a generation that ended and could not be archived, or a session whose set-up has failed for ten
minutes and five times in a row, for another reason than the team's repository not answering (a set-up
that fails is a `session.error` in the worker's events meanwhile). The bridge then says so in `blocked.json`
beside its socket: the launcher closes the slot (`blocked`), retires the account that waits there and frees what it had claimed on the board, so
that the run does not wait for a worker that cannot come. A bridge that starts again finds a
generation that is still open and continues it, or archives what an ended one left.

Check a run's archives with `python3 core/agent/archive.py check <run directory>`.
