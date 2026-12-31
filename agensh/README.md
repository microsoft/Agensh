# Running Agensh

This guide covers the ways Agensh runs a team: as a **skill** on your own system, for your own tasks
([2](#2-the-skill-on-your-system)), and on benchmarks, **ProgramBench** ([3](#3-programbench)),
**DeepSWE** ([4](#4-deepswe)) and **Terminal-Bench** with **Terminal-Bench-Science**
([a guide of their own](../tasks/tbscience/README.md)), with a team in one container of the task's image. All are the same team on
the same infrastructure; a one-agent run is a team of one.

**To reproduce the published results of Agensh 1.5, use its release**, [`v1.5`](https://github.com/microsoft/Agensh/tree/v1.5),
and [the guide in it](https://github.com/microsoft/Agensh/blob/v1.5/REPRODUCE.md). This guide is for the version you are
looking at, whose benchmarks run otherwise ([tasks/README.md](../tasks/README.md#how-a-benchmark-runs-a-team)).

Run commands from the repository root. For an experiment, record the repository revision, the evaluator
revision, the image digests, the harness release and the run's `config.json`.

## Contents

1. [Architecture & Repository Layout](#1-architecture--repository-layout)
2. [The Skill on Your System](#2-the-skill-on-your-system)
   - [Install](#21-install)
   - [From Your Agent](#22-from-your-agent)
   - [The `agensh` Command](#23-the-agensh-command)
   - [New Tasks, Continued Tasks and the Result](#24-new-tasks-continued-tasks-and-the-result)
   - [The Long-Running Gitea](#25-the-long-running-gitea)
   - [Team Size and Skills](#26-team-size-and-skills)
   - [What a Run Keeps](#27-what-a-run-keeps)
   - [What a Team Can Do on Your System](#28-what-a-team-can-do-on-your-system)
   - [Troubleshooting](#29-troubleshooting)
3. [ProgramBench](#3-programbench)
   - [Install ProgramBench](#31-install-programbench)
   - [The Model Gateway and the Proxy](#32-the-model-gateway-and-the-proxy)
   - [Build the Team Image](#33-build-the-team-image)
   - [Smoke Walkthrough (4 Workers, 1 Hour on Pandoc)](#34-smoke-walkthrough-4-workers-1-hour-on-pandoc)
   - [Steering a Run](#35-steering-a-run)
   - [Other Harnesses, Team Sizes and One-Agent Runs](#36-other-harnesses-team-sizes-and-one-agent-runs)
   - [Scoring and What a Run Leaves](#37-scoring-and-what-a-run-leaves)
4. [DeepSWE](#4-deepswe)
   - [Install: the Pinned Tasks and Harbor](#41-install-the-pinned-tasks-and-harbor)
   - [Build the Team Image](#42-build-the-team-image)
   - [Smoke Walkthrough (4 Workers on One Task)](#43-smoke-walkthrough-4-workers-on-one-task)
   - [DeepSWE-Hard Across Team Sizes](#44-deepswe-hard-across-team-sizes)
   - [Steering a Run](#45-steering-a-run)
   - [Grading, Scores and What an Attempt Leaves](#46-grading-scores-and-what-an-attempt-leaves)
5. [Conditions & Reference Notes](#5-conditions--reference-notes)
6. [Security, Support & Contributing](#6-security-support--contributing)

---

## 1. Architecture & Repository Layout

A team is a set of workers, each a session of one harness (Claude Code, Codex, Copilot or Pi), that share a
workspace (a Gitea repository), a message interface (Mattermost) and a shared context (the board). There
is no orchestrator among them: each worker claims work, does it, merges it and picks the next thing. What
runs around them is:

| Directory | Role |
|---|---|
| `agensh/skill/` | The skill as a harness reads it (`SKILL.md`), its pack (`skill_pack.py`: only the worker skill on), the task's parts of the worker's role (`prompts/worker/`), the agents' band of the Claude Code skill (`band/`: a plugin that draws a running team's agents above the prompt) and Copilot's status line, which shows the same (`status-line.sh`; Codex's is `agensh/footer.py`) |
| `agensh/` | The launcher: `install.py` (what `install.sh` runs), `gitea.py` (the long-running Gitea), `signin.py` and `signin.js` (the links that sign you in to both servers), `mattermost.py` (a run's Mattermost and its PostgreSQL), `bootstrap.py` (a task's organization and repository, a run's accounts), `team.py` and `supervisor.py` (a run's processes, from its start to its result), `results.py`, `bar.py` (the agents' bar: what each agent has claimed and the tokens it has used), and `cli.py` (the `agensh` command) |
| `core/` | What every team runs on: the worker's setup, bridge and harness adapters (`core/agent/`), the shared context board (`core/board-service/`), the per-worker event router (`core/mini-router/`), the identity service (`core/secret-service/`), the run's clock and wake ramp (`core/common/`) and the model proxy (`core/proxy/`) |
| `skills/` | The skills around the workers' loop (`skills/library/`) and their runtime (`skills/infra/`) |
| `tasks/` | Benchmarks: ProgramBench (`tasks/programbench/`), DeepSWE (`tasks/deepswe/`), Terminal-Bench and Terminal-Bench-Science (`tasks/tbscience/`), and what they share, which is the skill's own behaviour and the few things that an experiment has otherwise (`tasks/common/`) |

Everything is a process of one user on one system. Nothing runs in a container, except that a benchmark
runs the whole of it inside one.

---

## 2. The Skill on Your System

### 2.1 Install

Requirements: Linux on x86_64 or aarch64 with glibc 2.28 or later and Git 2.32 or later (Ubuntu 22.04
and Debian 12, or newer, have both; `install.sh`, `agensh doctor` and `agensh start` say when Git is too
old: the workers' identity and credentials are given to Git in a way older ones do not know); `tar`,
`sha256sum`, and `curl` or `wget`; about 1 GB of disk (1.6 GB while it installs), and for a team of four about 1 GB of memory beside
what its harnesses take; and one of the harnesses, installed and signed in as you use it. No root, no
Docker, nothing system-wide.

```bash
git clone https://github.com/microsoft/Agensh && cd Agensh
./install.sh
```

`install.sh` installs under `~/.agensh` (`--home DIR` or `AGENSH_HOME` for another place: a new
directory, or one of an earlier installation; a directory that holds other things is refused):

| Path | What |
|---|---|
| `opt/` | Pinned releases, each checked against its SHA-256 (`agensh/install.py` lists them): Gitea 28.5.0, Mattermost 10.6.6 (team edition), PostgreSQL 17.12 (Mattermost keeps its state in it), Node 24.24 (for the routers and the MCP wrapper) and the Gitea MCP server 1.4.0; `uv` (checked likewise) and a Python 3.12 of the skill's own that it installs. For that Python, from PyPI at named releases: the board's dependencies and the Mattermost MCP server 0.5.1. These, and the router's npm packages, are not checked against a hash here, and what they depend on in turn is not pinned. Each program is in a directory of its release (`opt/node-24.24.0-e18f625c`), and its name (`opt/node`) is a link to the current one |
| `app` | The installed version: a link to a copy of this tree, with the router built, in `versions/` (with `--link` to the tree itself, for working on Agensh itself) |
| `bin/agensh` | The command the skill calls (the default installation's is also linked into `~/.local/bin`, when that directory exists) |

and the skill for all three harnesses, whether or not they are on this system yet
(`--harness claude,codex,copilot` names some of them, `none` none): `~/.claude/skills/agensh/SKILL.md`,
`~/.codex/skills/agensh/SKILL.md`, `~/.copilot/skills/agensh/SKILL.md`. Each names this installation's
`agensh` and its own harness, so that a team launched from Codex is a team of Codex workers. Claude Code's
also gets the agents' band beside it, a plugin that Claude Code loads from the skill's folder and that
runs in your sessions (`.claude-plugin/`, `hooks/`, `types/` there). Codex and Copilot show the same in
their status line, for which `install.sh` edits their settings: it adds the MCP server `agensh` and
`status_line_provider` to `~/.codex/config.toml`, and `statusLine` to `~/.copilot/settings.json`. What
else is in these files stays as it is written, and so does a status line of your own. Section 2.3 says
what the three show; `--no-band` leaves them out, and removes them where they were installed. A skill of your
own named `agensh`, and an `agensh` of your own in `~/.local/bin`, stay as they are, and `install.sh` says so.

The settings of a Codex or Copilot that is not on this system are left alone. When you install one **later**,
the skill is there already, and the first `agensh` command that is run from a session of it makes these
entries, says so in a line, and goes on: Codex shows a team from the next `/clear` or new chat on, Copilot
once it is started again (`copilot --resume` goes on with the conversation). That is done once
(`~/.agensh/set-up.json` has it on record): what you take out or change afterwards stays so, and after
`--no-band` it is not done at all. A worker of a team does not do it. Entries you took out by hand are put
back when you run `./install.sh` again; `--no-band` keeps them out.

The agent starts a team when you ask for one, and when you call the skill by its name, with the task after
it: `/agensh <task>` in Claude Code and in Copilot, `$agensh <task>` in Codex (or choose it from `/skills`).
Codex's slash commands are a list of its own that no skill, plugin, prompt file or MCP server adds to (tried
with 0.180): it refuses a typed `/agensh` and leaves it in the prompt, where changing the `/` to a `$` is
enough. `$agensh` works in `codex exec` as well. Where a `/agensh <task>` is not read as a command
(`copilot -p`, `codex exec`, a prompt given on Codex's command line, a blank before the `/` in Codex), it
reaches the model as it is, without the skill's instructions: the model has to look the skill up by its name.

The downloads come from `dl.gitea.com`, `releases.mattermost.com`, `repo1.maven.org`, `nodejs.org`,
`gitea.com`, `github.com`, PyPI and the npm registry. On a system without access to them, fetch the
archives elsewhere into a directory and name it in `AGENSH_DOWNLOAD_DIR`: an archive that is there, under
its name in the URL, is not downloaded (it is still checked). That covers the pinned archives alone
(Gitea, Mattermost, PostgreSQL, Node, the Gitea MCP server and `uv`). The rest is fetched by the tools
that install it and still needs the network, or a mirror those tools are pointed to with their own
settings: the Python 3.12 that `uv` installs (from GitHub), the board's packages and the Mattermost MCP
server (from PyPI) and the router's packages (from the npm registry). Running `install.sh` again installs
only what changed, and puts the new tree in place only once its router is built: an installation that
works is not replaced by one that does not.

**You can update at any time**, with teams running and with every harness open. A new version is put beside the
installed one, its programs too, and becomes the current one in one step, once all of it runs here:

- A team that is running goes on with the version and the programs it was started with. They stay until an installation
  finds that nothing runs from them any more. What is started from then on is of the new version.
- Your open sessions of Claude Code, Codex and Copilot have the new skill the next time it is called, and Codex's
  status line, which is a process of its own, becomes the new version's by itself.
- Gitea, which outlasts the teams, is started anew when a later release of it was installed: at once if no team is running,
  else at the first `agensh start` after the last one has ended. A later Gitea changes its database so that no earlier one can
  read it. The database as it was is kept beside it (`~/.agensh/gitea/data/gitea.db.before-<release>`), and an earlier version of
  Agensh, installed over a later one, says so instead of starting its own Gitea on it.

**Programs of your own.** Agensh uses its own Node, Python, `uv`, PostgreSQL, Mattermost, Gitea and MCP servers, by their paths, and
leaves alone whatever releases of these you have: what is on your `PATH`, a server that is running, and what you have set for them.
`NODE_OPTIONS`, `LD_LIBRARY_PATH`, `PYTHONHOME`, `PG*`, `MM_*`, `GITEA_*` and the variables that have `uv` take
another Python or other releases do not reach the programs they would change; your harness and the commands it runs have
all of them, as ever. When the port that Gitea would have, 3180, is taken before it has first run, it takes the next one that is free,
keeps it (`~/.agensh/config.json`), and the links have it. What you put into `opt/` in the place of one of its programs is
set aside at the next installation and not removed, which `install.sh` says, and `agensh doctor` names a program that is not
of the release this version works with. `agensh doctor` checks an installation as a whole.

A harness whose directory or settings cannot be written is named, with the reason, and the others get
theirs; `install.sh` exits with 1 when a harness was left without the skill. The installation starts nothing
that was not running.

To **uninstall**, from the clone:

```bash
~/.agensh/bin/agensh gitea stop
./install.sh --uninstall      # the skill in each harness, its entries in their settings, the link in ~/.local/bin
rm -rf ~/.agensh              # the programs, and every task's repository and results
```

What the tools it used keep for themselves stays: `~/.cache/uv`, `~/.npm`, and the log of the Gitea MCP
server in `~/.gitea-mcp/`.

### 2.2 From Your Agent

Ask for a team in your own words:

> Use agensh to add rate limiting to the API, with tests.

The skill ([`agensh/skill/SKILL.md`](skill/SKILL.md)) tells the agent what to do, in five steps: write your
request, with everything a worker needs, into a file (the workers see nothing of your conversation);
`agensh start`; tell you where to watch the team; `agensh wait`, repeated until the team has finished;
report the result, and remove the containers and the like that the team left running ([2.8](#28-what-a-team-can-do-on-your-system)). What you add meanwhile it passes on with `agensh tell`, and when you ask for more agents or
fewer it changes the team with `agensh add` and `agensh remove`.
The agent is the team's launcher, not one of its workers.

A team can run for a long time. `agensh start` returns once the team is at work, and the run goes on in a
process of its own: the agent's session can end, and `agensh wait <task>` or `agensh result <task>` in a
later one picks the run up.

### 2.3 The `agensh` Command

The command is `~/.agensh/bin/agensh`. Where `~/.local/bin` exists, `install.sh` also links it there; when
`agensh` alone still does not find it, `install.sh` says so, and `export PATH="$HOME/.agensh/bin:$PATH"`
helps. In a terminal, `agensh start` needs `--harness claude`, `codex`, `copilot` or `pi`: called from a session
of one of the first three, it takes that one. Pi is a harness for the workers alone: the skill is not
installed into it. Name it with `--harness pi`, also from a session of another harness; the workers are the
`pi` on your `PATH`, with your login, model and settings.

```bash
agensh start --task <name> --request-file <file> [--continue] [--workers <n>] [--hours <h>] ...
agensh wait [<task>] [--timeout <seconds>]     # 0: ended (done or stopped), 1: failed, 3: still working after
                                               # the timeout (540 seconds by default): run it again;
                                               # 4: the team stands still and has not ended: find out why;
                                               # 5: errors have stopped workers: find out what is wrong
agensh result [<task>] [--json]
agensh status [<task>] [--json]                # the run's agents: what each has claimed, the tokens it has used
agensh watch [<task>]                          # the same, live, until the run ends, with what the agents said last
agensh messages [<task>] [--json]              # what the task's agents said, whole, in all its runs
agensh tell <task> "<message>"                 # a message from you to every worker, which interrupts it (or
                                               # --file <file>); 0: all have it, 3: not all, and which, 1: not sent
agensh add <task> <n>                          # more agents for a team that works: n of them
agensh remove <task> <worker> ...              # agents taken from it, at once (worker5, or 5)
agensh bar [--json] [--session <id>]           # the agents of every run that is going, or of a session's runs
agensh stop [<task>]                           # the workers are stopped and the result collected;
                                               # a run that is still starting is given up at once
agensh tasks                                   # every task, with its repository
agensh gitea start | stop | status | use
agensh doctor
```

`agensh start`:

1. checks that the harness answers a test prompt with the word it is asked for (a harness that is not signed
   in, or that cannot reach the model it was given and says so in an answer's place, fails here, before
   anything is started; `--no-preflight` skips it);
2. starts Gitea if it is not running, and a new Mattermost with a PostgreSQL of its own, on ports that
   are free;
3. creates the task's organization and repository in Gitea (a new task) and the run's worker accounts
   in both services;
4. starts the shared context board on the task's database, the identity service, and the run's skills;
5. wakes the workers one after another (30 seconds apart by default, `--wake-schedule`): each gets a
   checkout of the team's repository, a bridge that runs the harness in it, a router, and the request as
   a direct message, which is its kickoff.

It then prints where the team is to be seen: Gitea, and the run's Mattermost, each asked whether it
answers, with a link that opens its sign-in page with your account, the administrator's, filled in: press
the button (`agensh status` prints the same while the run goes on). Called from a harness, where you do not see what a
command prints, it tells the agent to send you both links before it waits; and Gitea's stays in view on the first line of the
[agents' bar](#the-agents-bar), whatever the agent does. Both servers listen on this host only; the Mattermost is gone when the run ends.

The account is in the link, not in the page: opened without the link, the form is empty, because any
account of the system can open it, and the administrator reads every task and tells the workers what to
do. It stands behind the `#`, which a browser does not send, and a script in the page moves it from the
address bar into the form. Whoever has the link has the password, so treat it as one. The agent that
started the team has it in its conversation, and with it the harness's provider and the harness's record
of the session: if you do not want the administrator's password there, set `"signin_links": false` in
`~/.agensh/config.json`; the commands then name the files that hold the passwords
(`~/.agensh/gitea/admin.json` and the run's `mattermost.json`, which only you can read) and print no
link. A mistake in that file stops a command that reads it, with a sentence that names the place. A link
is printed only for a server whose page has the script: a Gitea with a header of your own, or one that
has been running since before the script was installed, gets none, since the account would stay in the
address bar and in the browser's history. The workers sign in with accounts of their own.

Ctrl-C while `agensh start` is under way ends the run, as `agensh stop` does, and says so. (At `agensh wait`
or `agensh watch` it ends the command alone, and the run goes on.)

Its options: `--harness` (default: the harness the command is called from), `--workers`, `--hours` (a
time limit; without one the run lasts until the workers have finished), `--repo DIR` or `--no-repo`,
`--workspace-from DIR` (every worker's checkout starts as a copy of that checkout instead of a new
clone, so that what is installed and built in it and not committed, its dependencies say, is in the
worker's too; the checkout must keep its repository in itself, so not a linked worktree, and the copy's
own Git configuration, and that of every submodule in it, is cleared of your remotes, identity and
credentials before a worker has it; a copy that Git cannot take to the team's `main` is set aside, and
its worker gets a new clone, without what was installed),
`--lfs-pointers` (below), `--model` and `--effort` (the workers' model and reasoning effort; without them what `LLM_MODEL` and
`REASONING_EFFORT` in your environment say, else those of the
Claude Code, Codex or Copilot session the command is called from, else the harness's own; `start` prints them), `--no-web`, `--skills`, `--param name=value`, `--skill-config FILE`, `--prompts DIR`,
`--env NAME=VALUE`, `--idle-minutes` (a run whose workers have all ended their turns is ended after this
long, 3 minutes by default) and `--stall-minutes` (one whose worker is silent in its turn for this long, 60
minutes by default, or whose workers get nothing done for this long while their prompts fail, is ended as
failed), 0 turns either off; and `--direct-calls` (below).

#### A model provider of your own

The workers reach their model as your own sessions do, with your login. Where your Copilot has a model provider that you
added yourself (`providers.json`, or `COPILOT_PROVIDER_...` in the environment), `agensh start` asks it two things first:

- **Does it cache the system prompt?** Copilot sends it in a field of its own (`instructions` of the Responses API), and some
  gateways put that behind the conversation, where it is never found in the cache and is paid in full with every call:
  thousands of tokens each time. It is tried with one long prompt, sent twice.
- **Does the model take pictures?** Copilot leaves every picture out for a model of such a provider and tells the model
  so. It is tried with a small one. A Pi worker asks the same, for a model that your configuration does not say takes them.

What it answers clearly is kept for a week (`~/.agensh/model-routes.json`); a busy provider is asked again at the next run. When something is gained, the workers' calls go through
the model proxy of the benchmarks ([core/proxy](../core/proxy/README.md)), which the run starts on this host and which sends the system prompt
as the first message; `start` says so. A provider that needs neither is reached directly, and so is one that does not answer
through the proxy, or that is set up in a way the run cannot stand in for: another wire format than Responses (of a provider in
the environment, than Responses and Anthropic's Messages), WebSockets, headers of your own, a command that prints the key. Nothing of your configuration is changed, and your key is in no file of the
run: the proxy has it in memory, and takes calls from this run alone. `--direct-calls` turns all of it off. A Copilot session
keeps the `COPILOT_PROVIDER_...` variables it was started with from the commands it runs, `agensh start` among them: for a team that
is started from one, add the provider with `/model`. (With `--env` its key would be in the run's files.)
Claude Code and Codex need none of this, nor do models that you have by a login.

**A message to a running team.** `agensh tell` gives every worker a message from you and interrupts it for
that: the turn a worker is in is ended, also when it waits for a command, and its next one begins with your
message, in the same session, so it still knows what it knew; a worker that is between turns begins one. A
command the turn was waiting for ends with it under Claude Code and Copilot and goes on under Codex, which
tells the worker so (under Pi it ends too); commands and sub-agents in the background go on. The
message is posted in the team's channel as the administrator's, and is added to the request under a heading
that says it came later, so that a worker that begins after it (in the place of a retired one, say) has it
in its kickoff (not with `--once`: the message is then for the workers that are there now). The command returns once every worker has the message, or after `--timeout` seconds (90 by
default) with the names of those that have not and why.

A direct message from you interrupts its reader in the same way, and a post of your own in the team's channel
the workers it mentions with `@`: by their account (`@rate-limit-worker2`), or all of them (`@all`); not a name
in code or in a quoted block. One that mentions nobody is read when a worker's turn ends. Among the workers it
is the same. When a worker you wrote to or mentioned retires without having read it, and nobody takes its
place, a reply to it in the chat says so.

**More agents, or fewer, while the team works.** `agensh add` gives a team workers like those it has: each
with accounts, a checkout of `main` as it is now, the run's harness, model and effort, the request with what you
have told the team since, and the whole board. They have the next numbers, and are started one after another,
as far apart as at the start; the others go on, and learn of them from the board. `agensh remove` stops a
worker in the middle of whatever it does, with its sub-agents and the commands it has running. Nobody takes its
place, its account is retired and what it had claimed is free. The command says what the worker had not merged,
and where that is: the commits it had not pushed are in its checkout (`runs/<run>/work/<worker>/`), what it had
not committed is in its session's archive, and its branches and open pull requests are in Gitea. The board says
the same, for whoever goes on with it. A worker is named as the bars name it (`worker5`), by its number or by
its worker ID; its number is not given again. Both commands return when it is done, with the team as `agensh
status` shows it, or after `--timeout` seconds (540 by default) with what is still to come (exit status 3), which
is done all the same. The last worker is not removed: `agensh stop` ends the run.

<a name="the-agents-bar"></a>**The agents' bar.** A run's agents are shown as a harness shows its sub-agents, one line each, by
`agensh watch` (live, in any terminal), by `agensh status` and by `agensh wait` while it waits; in
Claude Code they also stand above the prompt of the session that started the run, while it is going
(the band, below):

```
task rate-limit: running, 12 min in — the t…  Gitea: http://127.0.0.1:3180/rate-limit/main
 · worker1              retired                                              1.2M in · 34.5k out
 ● worker2              the token bucket and its tests (src/limits/*)      310.4k in · 12.1k out
 ○ worker3              Exploring...                                         89.0k in · 1.0k out
 ● worker1-s3f9a2b1c0d  the sliding window, which worker1 left              120.0k in · 2.2k out
 4 agents: 2 working, 1 idle, 1 retired                                      1.7M in · 49.8k out
```

At the right of **the first line** is the run's repository in Gitea, a link that signs you in, as the one that `agensh start`
prints. A terminal that can hide a link behind a text (VS Code's, iTerm2, Windows Terminal, kitty
and others) shows the address alone, or in a narrow window the name. In another one, or in tmux, the whole link is there when the
window is wide enough, and else the address. What the run is doing gives way to it.

Below the agents stands a box with **what they said last**: the five newest messages of the team, the newest last, so
that they roll up as it works. A message is the text you would read in that worker's own session between its tool
calls; its thinking and what its sub-agents say are not among them.

```
╭─ latest messages ─────────────────────────────────────────────────────────────────────────────╮
│ [worker 2]: The limiter's tests pass. Next: the clock, which two of them share.               │
│ [worker 4]: I'll take the documentation of the new settings, which nobody has claimed yet.    │
╰───────────────────────────────────────────────────────────────────────────────────────────────╯
```

It is there once an agent has said something, and has fewer messages where the window is low: the agents have the lines
they need first, up to half of them. `agensh messages <task>` prints all that a task's agents said, whole. It is kept
with the runs (`runs/<run>/acp/<worker>/messages.jsonl`), also after their end.

A line says what the agent is on: its newest `CLAIM` on the shared board, `Exploring...` while it has
claimed nothing, `retired` once its session is over (it retired, a skill stopped it, or the run ended),
`Starting...` before it was woken. The mark before its name says whether it is in a turn (`●`), between
turns (`○`), failing its prompts (`▲`, with what its harness said on a line below) or retired (`·`). An
agent is one account of the team: the agent that takes a retired one's place gets a line of its own
below the others, and the retired one keeps its line, so the lines of a run only grow. At the right is
what the agent's model calls have used, as its harness says it: the input tokens (those read from the
cache and written to it included) and the output tokens; the last line adds the team's up. Claude Code
is counted call by call as it streams and by its own totals with every turn's result, Codex by the
totals it reports after every call, Copilot by the record it adds to its own log of the session after
every call (1.0.129; the calls that compact a session's context included) and by the totals its process
reports with the answer to every prompt (1.0.78 and later), Pi by what it says of every call; a harness that says nothing has no counts. These are the harness's own
numbers, kept in each generation's archive (`trajectories/<worker>/<generation>/usage.json`); a
benchmark's token budget and report are counted by the model proxy instead (sections 3 and 4).

On a terminal `agensh watch` and `agensh wait` draw the lines and the box in place, once a second, and with colours
unless `NO_COLOR` is set. Where the output is not a terminal (a pipe; a harness that runs the command
for its agent) every agent's line is printed once; after that only the line of an agent that joined,
claimed, failed or retired, with the team's line below it, and the team's line alone at most once a
minute when only the counts have moved on. So a command that waits for a large team prints little, and
the result, which comes last, is not pushed out of what the launching agent gets to read. While the harness
itself shows the bar (below), `agensh wait` says so once and prints no agent's line until it is done.
`agensh status --json` has the same as `agents`, and a run's result keeps each agent's last claim and its
counts.

A harness does not show what a command prints while the command runs: Claude Code 2.1.312, Codex 0.180
and Copilot 1.0.129 each show the command and how long it has run, and the launching agent alone reads
the lines `agensh wait` prints. So that you see them in the harness itself:

- **Claude Code** has the band: the skill's folder (`~/.claude/skills/agensh`) also holds a plugin
  ([`agensh/skill/band/`](skill/band/hooks/register.tsx)), which Claude Code loads with the skill and which draws
  the same lines and the box above the prompt of the session that started the run, while the run is going, and
  nothing otherwise. Every session of yours loads it, and a team is shown where it was started and
  nowhere else: `agensh start` records the session it is called from (the id a harness gives the
  commands it runs: Claude Code's `CLAUDE_CODE_SESSION_ID`, Codex's `CODEX_THREAD_ID`), and the band
  asks for the runs of its own session (`agensh bar --json --session <id>`). So a team you start from
  Codex, from a terminal, or from another Claude Code window is not drawn in this one; `agensh watch
  <task>` shows any run anywhere. A session that is continued or resumed (`claude -c`, `--resume`)
  keeps its id, and with it its team's band; after a `/clear` the window keeps the band of what it
  started before. It asks every two seconds while a run of its session's is going; while none is, it
  only looks at the directory the runs are kept in, and asks once a minute. In a session nobody is at
  it does nothing: a team's own workers are such sessions. It needs a Claude Code that loads a plugin's hooks module from a skill's folder (2.1.312
  does; that plugin API is early access and may change between releases). `./install.sh --no-band`
  leaves the band out, and removes one that was installed; the `[-]` at its right end folds it away.
- **Copilot** has the same lines and the box below its prompt, as its status line: `install.sh` puts a script beside the
  skill (`~/.copilot/skills/agensh/status-line.sh`, from [`agensh/skill/status-line.sh`](skill/status-line.sh)) and
  names it as `statusLine` in `~/.copilot/settings.json`, which Copilot reads when it starts. Copilot runs it
  every two seconds in every session; it prints nothing unless a run is going that was started from that
  session, or from the same Copilot before a `/clear`. The lines take at most a third of the terminal, and half of it with the box. A
  status line of your own is left as it is, also when it runs the script, and the installer says how to have
  the lines in it; `--no-band` takes this one away again.
- **Codex** has a short form of it in its status line, which Codex 0.180 lets an MCP server provide:
  `install.sh` adds the server `agensh` ([`agensh/footer.py`](footer.py)) and `status_line_provider` to
  `~/.codex/config.toml`, which Codex reads when it starts, and leaves everything else in that file as it
  is. Codex asks for the lines about once a second, also while a command runs, and gives them three rows
  whatever the size of the terminal: the first is the team's, with its totals and the link to its Gitea; the second, once an agent has
  said something, shows the five newest messages one after another, four seconds each and a new one at once; the agents
  that are not retired stand side by side in the rest, with the input tokens each has used. In a narrow terminal
  or with a large team not all of them fit; `agensh watch <task>` in a second terminal has the whole bar.
  While no run is going that was started from the session, the line is what Codex shows by default: the
  model, the directory, the thread's name. A status line you chose yourself (`status_line = []`, which is
  none, too) is left as it is, and the installer says so; `/statusline` in Codex changes it at any time (a choice made there stays), and
  `--no-band` takes the entries out again. A new chat (`/clear`) is another session for Codex, and does not
  show the team that the one before it started.

### 2.4 New Tasks, Continued Tasks and the Result

A **new task** starts clean: a new organization and repository in Gitea, an empty board, a new
Mattermost. When `agensh start` is run in a git repository (or with `--repo DIR`), the team's repository
starts from that repository's `HEAD`, with its history; what is not committed is not part of it, and
`start` says how many such changes there are. A shallow clone is taken as one commit that holds the tree
of `HEAD`, whole. Submodules are neither pushed nor fetched with it: a submodule has a server of its own.
The result of a team that was started in a worktree goes to the repository it belonged to when the worktree is gone.
`--no-repo` starts from an empty repository.

A repository that keeps files in **Git LFS** (a `.gitattributes` with `filter=lfs`) is refused: the
team's Gitea holds no LFS objects, and a worker's Git has no LFS filter. `--lfs-pointers` starts it all
the same: the workers have the pointer files in the place of those files and are told, at the end of the
request, to leave those paths alone, and the result names the files under such paths that the team's
branch holds as plain files.

`agensh start --task <name> --continue` goes on with an **earlier task**: the workers get the task's
Gitea repository as the last run left it, pull requests and issues included, and the board with the
notes of the earlier runs; Mattermost is new, as for every run. The claims of the earlier runs are no
longer anybody's: the new workers claim anew. The request given is the new run's kickoff. `--repo DIR` names
the repository's place when it has moved since. A task's name
is taken until you continue it: starting a new task under it is refused, and of two starts of one task
at the same moment the second finds the first's run. A task is in the Gitea it was
made in, and is continued there only (`agensh gitea use`, section 2.5). A task whose first start came to
nothing before it had its repository is not such a task yet: the next `agensh start` under its name
begins it, from the repository and the commit that call finds, not from what the failed attempt read.

A run **ends** when every worker has retired with nothing left to do, when the workers that are left are
idle, when its time limit passes, when one of its skills ends it (a token budget that is spent), or when
it is stopped. All but the last are the run's own end, and it is `done`; a run you stop is `stopped`. A worker that retires says, in the same
call, whether it can name work that is still to be done and that no peer has claimed: with yes, a new worker takes its
place and goes on from `main` and the board; with no, nobody does. A worker that ends a turn without retiring waits for
its next event. When every worker that is left has ended its turn and nothing has happened for five seconds, the team
stands still, and nobody is at work who would wake another. The run asks those that are left why, five seconds later: to look at what they wait
for, to go on if something is left to do, and to retire if nothing is. A team that comes to stand still again is asked again,
10 seconds after the last time at the earliest, then 20, and so on up to ten minutes (one that has not been asked for twenty
minutes, as if for the first time); a worker that takes a place later does not find the question in its kickoff.
Whoever launched the team is told too, when it happens and once more when the first question has not helped: `agensh wait` returns
(exit status 4) with what each of them said last, so that the agent you spoke to finds out what happened, and tells the
team how to go on (`agensh tell`), ends the run (`agensh stop`) or waits again. When the team has stood still for
`--idle-minutes` (3 by default; 0 turns this off) all the same, nothing more would happen (an answer to the question
that changes nothing does not begin that time anew): the workers are stopped as at any run's end, and what is on `main` is the result. A worker with a command of
its own still running in the background, or a sub-agent still at work, is not idle, and one that waits for
a sub-agent is not silent (`agensh wait` tells of a team that has only such a command going after ten minutes,
with its process, and of one whose last such command has ended after a minute, for the worker may be about to go on). When nothing but such a command has gone on for `--stall-minutes`, the run ends all
the same, as done: give a longer time for a job that takes longer. A run whose worker is in a turn and silent for
`--stall-minutes` (60 by default, counted from the moment the team is ready, not from the start of its
setting up) is ended as failed instead: its harness is taken to be stuck. So is a run in which no worker
has got anything done for that long while prompts fail (a usage limit that was reached, a login that ran
out): a worker's router resumes a failed turn at once, and when that fails too, after 5 seconds and then after twice as long
each time, up to 5 minutes, and
`agensh status` shows such a worker as `failing`, with what its harness said, which is also the reason
the run then ends with. Whoever launched the team is told of it: once a worker's turns end in errors, one after the
other and for five seconds, `agensh wait` returns (exit status 5) with what its harness said, where its logs are and what there is to do, so that the
agent you spoke to finds out what is wrong. It is told once of each worker, and again of one that went on and is stopped anew,
ten minutes later at the earliest. Time for which the system was suspended is not counted as quiet time (a time
limit, `--hours`, is by the clock and does count it). A team with the `tester` skill that has finished is let go once its
testers' last suite was run on `main`, which takes them some minutes ([skills/README.md](../skills/README.md)); a time limit, a
spent budget and `agensh stop` do not wait for it.

The **result** is the team's `main` as it is when the run ends (what a worker merges while the team is
being stopped is not part of it):

- for a task that started from a git repository, the branch `agensh/<task>` in that repository (the
  working tree is not touched): `git log agensh/<task>`, `git diff HEAD...agensh/<task>`. A branch of
  that name that is checked out, or that has commits of yours the team's `main` does not have, is left as
  it is: the team's `main` is then the ref `refs/agensh-team/<task>`, as the result says;
- otherwise a checkout at `~/.agensh/tasks/<task>/checkout`. It is yours to work in between two runs of
  the task: a later run moves its `main` only forwards, and its files only when nothing in them is your
  own. With commits of yours on its `main`, or changes that are not committed, it is left as it is, and
  the team's `main` is the ref `refs/agensh-team/main` there, as the result says.

When Gitea does not answer as a run ends, or the result cannot be put into your repository then (a full disk, a repository
that was moved or is locked), the result says so, and that it is not delivered yet: what the
team merged is in Gitea, and `agensh result <task>` (or `wait`) reads and delivers it once that is put right.
That holds for a run that was interrupted as well (section 2.9): found while Gitea is away, it has a
result that waits, not one that says there is none. A result that waits is asked of the Gitea its task is
in: while the tasks go to another one (`agensh gitea use`), `agensh result` says which Gitea has it and
leaves it waiting. The worker accounts that could not be retired at such an end are named in the result,
and retired when the result is asked for again.

`agensh result` prints where it is, how the run ended and each worker's end, the pull requests merged in
the run and those left open, and what the team recorded on the board; `--json` gives the same as data.

### 2.5 The Long-Running Gitea

Gitea is started when a task first needs it and is left running: it keeps every task's repository,
`<task>/main` (a task whose name is longer than 14 characters or begins with a digit has another
organization name, which `agensh tasks` shows). Each task's organization is private, and a run's workers are accounts that belong
to their task's organization only, so the workers of a running task see their task's repository and no
other. You see all of them, signed in as the administrator.

```bash
agensh gitea status                   # where it is, and your sign-in link; --show-password prints the password
agensh gitea stop                     # stop it (its data stays in ~/.agensh/gitea); refused while a run is going
agensh gitea start --host 0.0.0.0 --port 3180 --root-url http://myserver:3180/   # reachable from elsewhere
```

By default it listens on `127.0.0.1:3180`; another address is given to a Gitea that is stopped, and kept
(`~/.agensh/config.json`). `--root-url` is the whole address, with `http://` or `https://`: anything else
is refused before it is kept. `--host` is an address or a host's name (`::1` and other IPv6 addresses
too): anything else is refused as well. It accepts no registrations and shows nothing to a visitor who has not signed
in, so it can listen on a network you trust. To keep it up across restarts of the system,
run `agensh gitea start --foreground` under your service manager; its first start makes its administrator.
What fills in the sign-in form is a header in `~/.agensh/gitea/custom`; a `header.tmpl` of your own there is
left as it is, and the form then stays empty.

`agensh gitea use --url https://git.example.com --token-file <file>` sends the tasks to a Gitea you
already run, with an administrator's token (it creates accounts and organizations, and leaves those alone
that it did not make: a task whose name would need one is refused); `agensh gitea use
--managed` goes back to the skill's own, which is stopped meanwhile. Neither is done while a run is going. A task stays in the Gitea
it was made in: `agensh tasks` says which, and continuing it while tasks go to another is refused. The
token is sent to that Gitea alone: an address that redirects (`http://` to `https://`, say) is refused, with
the address it redirects to. Its certificate is checked by the workers' Git and by their Gitea
tools. A Gitea behind a certificate authority of your own, or behind the proxy in your environment, is
reached alike by every part of a team: by Git, by the workers' Gitea tools (a Codex worker's are given the
proxy and certificate variables by name) and by the routers, whose Node takes the system's authorities
and the environment's proxy (`--use-system-ca --use-env-proxy`). Node asks a proxy for a tunnel (`CONNECT`)
also to an `http://` address, which some proxies refuse: give such a Gitea an `https://` address, or
name its host in `NO_PROXY`.

A worker's account is retired when its worker retires and at the end of its run: its tokens are revoked
and it can no longer sign in. So is an account that was still being made to replace one when the run
ended. Retiring one is tried again when it fails; an account that is still open when the run has ended
is named in the result and retired when the result is next asked for (section 2.4). Its issues, pull
requests and commits keep its name.

### 2.6 Team Size and Skills

`--workers <n>` sets the team's size. Without it a team has 4 workers (`default_workers` in
`~/.agensh/config.json`). A team that works is given more workers with `agensh add`, and loses one with
`agensh remove` ([2.3](#23-the-agensh-command)).

Only the **worker skill** is on: the workers' role and the kickoff. The other skills are
turned on by name ([skills/README.md](../skills/README.md)):

```bash
agensh start --harness claude --task api-limits --request-file request.md --hours 4 --skills deadline
agensh start ... --skills peer_review --param 'review_paths=["src/core/**"]'
agensh start ... --skills ci_gate,tester --param 'main_checks=["make test"]'
```

A skill that is named for a run and would do nothing in it is refused at the start (`deadline` in a run
without a time limit, a skill the pack leaves off, one whose parameters turn every hook of it off).

A run's skills are its pack's own and the ones `--skills` names, without the ones the pack leaves off.
A pack's own are the ones its setup names (`config.setup(skills=[...])`; the skill's pack names none);
a pack that names none in its setup has the ones it registers as on, as `python3 -m skills check
--skill-config <file>` lists them. `config.setup(disable_skills=[...])` leaves skills off, whoever
named them.

A file that builds on the skill's pack changes anything of a run (its texts, parameters, hooks):

```python
# my_team.py
from agensh.skill.skill_pack import config

config.setup(workers=6, hours='3h', skills=['deadline', 'publish_nudge'])
config.prompt('worker/requirements', '## Requirements\n\n- Every change comes with a test.\n')
```

```bash
agensh start --harness claude --task hardening --request-file request.md --skill-config my_team.py
```

[`agensh/skill/repository_example.py`](skill/repository_example.py) is one for a team on a repository that has
rules: checks on `main` and on every pull request, peer review, the goal as an issue, and an owner.

`config.for_task('<task>', ...)` sets any of these for one task alone: for the task of that name, or for
the id a run is given with `--task-id` (a benchmark's own id of its task, which its runner passes).

A worker has its harness's own tools as you have them, its sub-agents among them: what a sub-agent uses is
counted with its worker's tokens, and it ends with its worker's session. Left out is what would wait for you
(Claude Code's questions and plan mode, Copilot's questions), what has Claude Code wake itself at some time,
since a run would never end by itself with a wake-up that repeats (a worker that has to wait leaves a command
running in the background, which wakes it as well), Claude Code's messages between sessions, which would reach yours and
other teams' and pass the team's chat by, and with `--no-web` the web tools.
`config.setup(harness_tools='reduced')` in a file that builds on the pack gives a team the smaller set that
the benchmarks have, with the sub-agents switched off ([5](#5-conditions--reference-notes)).

#### Optional OnToGraPh grounding

Use [`ontograph_grounding.py`](skill/ontograph_grounding.py) as the skill config to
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

config=agensh/skill/ontograph_grounding.py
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

### 2.7 What a Run Keeps

| Path under `~/.agensh` | What |
|---|---|
| `gitea/` | The long-running Gitea's data: every task's repository; `admin.json` holds its administrator's password and token |
| `tasks/<task>/` | The task: `task.json`, the requests it was given, `board.sqlite` (the board's history, kept between runs), and its checkout when it started from no repository |
| `runs/<run>/` | One run: `result.json` and `result.md`, `chat.json` (what was said in the task channel), `status.json`, `logs/` (every process's output), `trajectories/<worker>/` (every worker session's archive: what passed between the router and the harness, and what the session left), `skills/` (the skills' records), `control/` (the request, with what you told the team since, and the run's clock with the team's size once that has changed), `work/` (every worker's checkout, which is most of it for a large repository: what its last session had not committed is in that session's archive, and what Git ignores is gone, unless the run was started with `--workspace-from`) |

A run's Mattermost and PostgreSQL data are removed at its end; its accounts' tokens are revoked, and its
copies of the Gitea administrator's token (`tokens/admin.token`, `services.json`) and the workers'
temporary directories are removed. Remove a run's directory when you no longer need its record; a task is
removed by removing its directory and, in Gitea, its organization.

### 2.8 What a Team Can Do on Your System

A worker is your own harness, running as you, with your login, and without asking for permission: Claude
Code with `bypassPermissions`, Codex with `approval_policy = never` and no sandbox, Copilot with its
requests allowed. It works in its own checkout under `~/.agensh/runs/` and is told to change nothing
else, but nothing enforces that: a team can do on your system what you can. Start one for a task you
would give an unattended agent, on a system where that is acceptable; for a task that must be contained,
run the team in a container, as a benchmark does ([tasks/README.md](../tasks/README.md#how-a-benchmark-runs-a-team)).

- The team's model calls are your harness's, on your account, for as long as the run lasts. A run
  without `--hours` lasts until its workers have finished; `agensh stop` ends it.
- The workers' sessions are recorded where your harness keeps its sessions, beside yours. Your harness's
  configuration is read, not written: a Codex worker's checkout is trusted for its session alone, and
  leaves no entry in your `~/.codex/config.toml`.
- A worker's commands have the environment you start the team from, and what they print goes to the
  model's provider and into the run's records. Under Codex your own `shell_environment_policy` holds:
  what its `exclude`, `include_only` and other settings keep from the commands Codex runs is kept from a
  worker's. The team adds what it needs by name: the worker's account and its tokens, its Git
  configuration, its temporary directory, the marks its processes are found by, `NO_PROXY`, what
  `--worker-env` gives, and, for a Gitea of your own on another host, the proxy and the certificate
  authorities it is reached with. The policy is no barrier in a team: the workers have no sandbox, and a
  command that looks for a variable in the environment of the processes it is started by finds it there.
- The services listen on this host only, except Gitea when you give it another address. The run's
  credentials (its accounts, its internal secret) are in the run's directory, readable by you alone; the
  workers run as you and could read them, and one another's.
- Other users of the system can connect to a port on this host. Gitea and Mattermost ask them to sign in;
  the identity service takes a request only with the run's internal secret; the board takes one only with
  the run's board token, which the launcher gives the workers' side of the run (their MCP servers, routers
  and bridges) in their environment and in files only you can read. Without it nobody can write a note in
  a worker's name, read a worker's messages or retire a worker. Among themselves the workers are not kept
  apart: a worker's name on the board is its caller's word.
- What a worker leaves running is stopped when its session ends, and at the run's end: a program is found
  by the mark every process of a worker carries in its environment, by the harness's process session, and
  by being started, however indirectly, from the worker's session, so also one that detached from it and
  changed its environment or its title. What another program starts for a worker is not found: a container, a unit of
  `systemd --user`, a window in a tmux server that was running already. The skill has your agent look for these when
  the run has ended, and remove those that the team started.
- A worker does not launch a team of its own: the skill is refused inside a worker.
- What points Git at another repository in the environment a team is launched from (`GIT_DIR`,
  `GIT_WORK_TREE` and the like, as a hook has them) reaches neither the launcher's own Git commands nor
  the workers: each acts on the repository it is run in. Nor does what makes Git ask you or commit as you
  (`GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_AUTHOR_*`, `GIT_COMMITTER_*`) reach the workers: a worker's Git has
  an identity and a credential of its own, for the team's Gitea, and asks nobody. An administrator's
  token in `AGENSH_GITEA_TOKEN` (which `agensh gitea use` reads) is the launcher's, and reaches no worker.

### 2.9 Troubleshooting

- **`copilot answered a test prompt ... with 'Error: This session is not signed in.'`**: Copilot looked for
  the model at GitHub. A model of a provider you added yourself is named `<provider>/<model>`, as `/model`
  shows it; without `--model` the team has the model of your session, by that name.
- **`<harness> did not answer a test prompt`**: the harness is not installed or not signed in for this
  user, or cannot reach its model. Run it by hand once.
- **`port 3180 is taken`**: something else has come to have the port of a Gitea that has data already: end that, or give
  Gitea another port, `agensh gitea start --port <port>`.
- **`no inotify watch is left for this user`** (a line in a run's `logs/supervisor.log`): another program
  of yours, often an editor's file watcher, holds your whole quota of file watches. Mattermost, which
  does not start without one, is then started with its watch left out; nothing else is affected.
- **`this user has no inotify instance left`**: not a watch but a whole watcher is missing
  (`fs.inotify.max_user_instances`), which leaving the watch out cannot make up for. Close a program that
  watches files, or raise the limit (`sudo sysctl fs.inotify.max_user_instances=1024`).
- **Root**: PostgreSQL does not run as root. Under root it runs as `nobody`, which must be able to reach
  the installation: install with `--home /opt/agensh` (a home under `/root` cannot be entered). A harness
  may refuse to work unattended as root (Claude Code does): run the team as an ordinary user.
- **A proxy in your environment** (`HTTP_PROXY`): the team's processes are started with this host among
  the hosts no proxy is used for: its loopback names and, when the skill's own Gitea was given another of
  this host's addresses, that address.
- **`... keeps files in Git LFS`**: section 2.4.
- **`<file> has an MCP server named gitea`** (Codex, Pi): Codex merges its configuration, so a server of
  yours that is named as one of the team's (`gitea`, `mattermost`, `board`) would be mixed with it in every
  worker's session, and Pi would use yours alone. Give yours another name in `~/.codex/config.toml` or
  `~/.pi/agent/mcp.json`.
- **A worker shown as `failing`**, or a run that ended with `the prompts of ... fail`: the harness answers
  every prompt with an error, which the line quotes (a usage limit, a login that ran out), or opens no
  session any more, which counts the same. Put that right and continue the task. A worker whose session
  cannot even be set up five times in a row, over ten minutes or more, has its slot closed, with the
  reason in the run's status; the run goes on with the others.
- **`not delivered yet`** in a result: Gitea did not answer when the run ended (start it: `agensh gitea
  start`), or the result could not be put into your repository, for the reason it gives. Put that right, and run
  `agensh result <task>`.
- **A run that ended with `no worker could go on`**: every worker's slot was closed because its bridge
  could serve no session (a session that could not be set up, a state that could not be archived): the
  run is `failed`, and `blocked.json` among each worker's records (`runs/<run>/acp/<worker>/`) says why.
- **A run that was interrupted** (its supervisor killed, the system restarted): an `agensh wait` or
  `stop` that is waiting for it, or else the next `agensh wait`, `status`, `stop` or `start` of the task,
  finds it, stops what it left running, retires its accounts and collects what result there is. Where
  the supervisor's process cannot be seen (the command runs in another container than the run did), the
  run counts as going while its supervisor still writes its beat (`runs/<run>/supervisor.beat`, every 5
  seconds), and as interrupted once that has stopped for 3 minutes.
- **Where to look**: `agensh status <task>`, then `~/.agensh/runs/<run>/logs/` (`supervisor.log`, each
  worker's `<worker>.bridge.log` and `<worker>.router.log`, `skills.log`), and
  `~/.agensh/runs/<run>/acp/<worker>/notices.jsonl`: what the worker's harness said of itself (a model call that failed
  and was tried again, a usage limit, pictures left out, an MCP server that did not start, an error).

---

## 3. ProgramBench

ProgramBench runs use ProgramBench's `task_cleanroom_v6` images. A run's team works in **one container**
of the task's **team image**: the cleanroom with the skill and one harness's command installed. The image
is built once for a task and a harness, outside any worker and whatever the team's size; in the
container, the team is started as on a user's system ([tasks/README.md](../tasks/README.md#how-a-benchmark-runs-a-team),
[tasks/programbench/README.md](../tasks/programbench/README.md)).

Prerequisites: Docker Engine (23 or later, for BuildKit) usable by the user who runs the runner
(`AGENSH_DOCKER='sudo docker'` otherwise), Python 3.11 or later, `uv`, and a model gateway that serves
the API of the harness you run: Anthropic Messages for Claude Code, OpenAI Responses for Codex and Pi,
either for Copilot.

### 3.1 Install ProgramBench

Install ProgramBench separately (release validation used v1.2.5 at the pinned commit below):

```bash
git clone https://github.com/facebookresearch/ProgramBench.git /path/to/programbench
git -C /path/to/programbench checkout 27f02157c785f8da3647aa6dbbe6b9137f99f10e
uv sync --project /path/to/programbench --frozen
export PROGRAMBENCH_REPO=/path/to/programbench
```

Sync blobs for every task you plan to run, and pull its `task_cleanroom_v6` image (the task id with `__`
as `_1776_`):

```bash
uv run --project "$PROGRAMBENCH_REPO" programbench blob sync jgm__pandoc.5caad90
docker pull programbench/jgm_1776_pandoc.5caad90:task_cleanroom_v6
```

The paper's five tasks are `jgm__pandoc.5caad90`, `gromacs__gromacs.665ea4c`,
`universal-ctags__ctags.243595e`, `php__php-src.c891263` and `ffmpeg__ffmpeg.360a402`.

### 3.2 The Model Gateway and the Proxy

The team's container has no route out. The runner starts the model proxy
([core/proxy/README.md](../core/proxy/README.md)) beside it: the harness in the container is pointed at the
proxy, and the proxy forwards model calls to your gateway with the gateway's credential, which it alone
holds.

```bash
export UPSTREAM_AUTH_TOKEN=...          # the gateway's credential
python3 tasks/programbench/runner.py run ... --upstream https://gateway.example
```

- `--upstream` is the gateway's address without the API's own path: the proxy appends what the harness
  asks for (`/v1/messages`, `/v1/responses`).
- Before anything of a run is started the runner asks the gateway for one short answer, with the API, the model,
  the effort and the credential the team will use: a gateway that gives none ends it there, and says why.
- The credential is read from the environment variable `--upstream-token-env` names (default
  `UPSTREAM_AUTH_TOKEN`) and given to the proxy's container on the docker command's standard input: never
  on a command line, never into the team's container, and also with a docker command that does not pass
  its environment on (`AGENSH_DOCKER='sudo docker'`). `--upstream-auth-style` says how the gateway takes
  it: `bearer` (default), `x-api-key` or `api-key`; `--no-upstream-token` is for one that takes none.
- `--upstream-network` names the Docker network through which the proxy reaches the gateway (default
  `bridge`). A gateway that listens only on the host's loopback interface cannot be reached from a
  container: run a relay on the Docker bridge address
  ([core/proxy/README.md](../core/proxy/README.md#running-it-by-hand)).
- `--model` is the model the workers ask for (Codex, Copilot and Pi need one; Claude Code's aliases are all
  set to it); `--upstream-model` is the name Messages requests carry to the gateway when that differs.
- A harness setting your gateway needs is an environment variable of the team's container, one
  `--docker-arg` for each of `docker create`'s arguments:
  `--docker-arg=-e --docker-arg=CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1` for a gateway that takes no
  beta headers from Claude Code, say, or `COPILOT_PROVIDER_WIRE_MODEL=<name>` for one that has Copilot's model
  under another name. Every worker session inherits it. What the proxy has to do for a gateway (leave out the
  reasoning that Responses requests replay, say: `UPSTREAM_STRIP_REASONING=1`) is set in the runner's own
  environment ([core/proxy/README.md](../core/proxy/README.md)).
- Each worker's calls carry its own placeholder key, `local-proxy-<worker>.<the run's key>`. By the
  worker's name in it the proxy meters; without the run's key, which the runner makes for each run and
  gives to the proxy and the team's container alone, the proxy forwards nothing: it is also on the network
  that reaches the gateway, where other containers and the host's users could otherwise call it.
  `<out>/usage/usage.jsonl` has one line for every model call, without prompt content. `--max-tokens`
  gives the team a budget of input plus output tokens: past it the proxy refuses model calls and the
  `token_budget` skill ends the run, which is then `done` as one that reached its time limit is (a
  pack of your own must register that skill to be given a budget).

### 3.3 Build the Team Image

```bash
python3 tasks/programbench/runner.py image --task jgm__pandoc.5caad90 --harness claude
```

builds `agensh-pbench:jgm__pandoc.5caad90-claude` (the whole task id is in the name: two tasks may be
of projects of one name) from `programbench/jgm_1776_pandoc.5caad90:task_cleanroom_v6`
([tasks/programbench/docker/Dockerfile](../tasks/programbench/docker/Dockerfile)). Its first stage installs
the skill (`install.sh`: about 700 MB of downloads, once) and the harness from its npm package, at the
release this tree was verified with (`--harness-version <release>` or `latest` for another); it is the
same for every task, so later tasks reuse it. The last stage adds it to the task's cleanroom, moves the
reference program to `/opt/pbench/executable` (root, mode 0111) and makes the team's user. The build
then checks, in a container of the image, that the team's user can run the reference program, cannot
read it and cannot become root, that the skill is installed, and that the harness opens a session with the
settings of the pack: a release that is too old for one of them fails here, by its name. For a run with a
`--skill-config` file give the file to `image` as well: it may name the harness and its release, and the budgets
([tasks/README.md](../tasks/README.md#what-a-pack-sets-of-the-harness)).

Build again after changing this tree: the image holds a copy of it. A run with an image that was built from another state
of the tree says so (`WARNING`) and records it (`image_current` in `run.json`).

### 3.4 Smoke Walkthrough (4 Workers, 1 Hour on Pandoc)

```bash
export UPSTREAM_AUTH_TOKEN=...
python3 tasks/programbench/runner.py all --task jgm__pandoc.5caad90 --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --effort high \
    --workers 4 --hours 1 --out out/pbench/pandoc-smoke-w4-1h --pytest-addopts=--rootdir=.
```

`all` builds the image, runs the team, evaluates the submission and prints its scores; `image`, `run`,
`eval` and `report` are its four steps, and `--skip-image` leaves the first out. What happens:

1. The runner creates a Docker network with no route out, starts the proxy on it and the team's
   container. In the container, `team_entry.py` points the harness at the proxy, makes a repository of
   the cleanroom's workspace (without the reference program) and runs `agensh start` with ProgramBench's
   pack: Gitea, Mattermost, the board and the workers start as on a user's system, and every worker gets
   the task's description as its kickoff. What the container prints (the start, then the team's agents, each
   with its claim and its tokens, whenever one of them changes) is `<out>/team.log`.
2. The workers coordinate through pull requests, Mattermost and the board, as a user's team does
   ([tasks/README.md](../tasks/README.md#how-a-benchmark-runs-a-team)).
3. At the end of the hour, or before it once every worker has retired or the ones that are left have been idle for three
   minutes, the team is stopped and its `main` exported. The runner copies the container's output to `<out>/` and then
   removes the containers and the network; when the output could not be copied, the team's container is
   kept and named. A runner that is interrupted (Ctrl-C, SIGTERM, a closed terminal) first stops the
   team's container, which ends the run and exports what the team had merged, and then does the same.
   That takes up to ten minutes and is not broken off: a second Ctrl-C is ignored while it lasts, and it
   goes on when the terminal is gone. A container that could not be stopped is kept, with its proxy, and
   named: its `/out` is empty until its run has ended. A runner started with `nohup` is not ended by a
   closed terminal.
4. `programbench eval` compiles the submission in the cleanroom and runs the hidden tests;
   `<out>/<task>/<task>.eval.json` is its result, and the report prints the scores.

To look into a running team: `docker exec <run>-team agensh status` (the run's name is in
`<out>/run.json`), or `--keep` to leave the containers after the run.

### 3.5 Steering a Run

ProgramBench's pack ([tasks/programbench/skill_pack.py](../tasks/programbench/skill_pack.py)) is every benchmark's
([tasks/common/skill_pack.py](../tasks/common/skill_pack.py): 4 workers, and no skill but `worker`) with 6 hours; the runner's
options outrank it (a pack's own `harness` and `harness_version` stand where `--harness` is not given). `--skills` adds
a skill by name (`deadline`, `idle_watchdog`, `adaptive_n_agent`, `tester`: [testers](../tasks/programbench/README.md#the-testers)
that compare the team's build with the reference program; `token_budget` comes with
`--max-tokens`), `--param name=value` sets a skill parameter, and `--skill-config FILE` runs a file that
builds on the pack:

```python
# smoke_pandoc.py
from tasks.programbench.skill_pack import config

config.setup(workers=4, hours='1h', skills=['deadline', 'idle_watchdog'])
config.apply_params(dict(idle_after='15m'))
```

```bash
python3 tasks/programbench/runner.py run --task jgm__pandoc.5caad90 --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --skill-config smoke_pandoc.py
```

`python3 -m skills check --skill-config smoke_pandoc.py` validates such a file, and `describe` lists its
parameters, hooks and prompts. The file alone is given to the team's container: texts of its own go in
the file (`config.prompt(name, text)`) or in a directory of this tree, which the image holds; a prompt
directory beside a file outside the tree is refused.

### 3.6 Other Harnesses, Team Sizes and One-Agent Runs

```bash
python3 tasks/programbench/runner.py all --task jgm__pandoc.5caad90 --harness codex \
    --upstream https://gateway.example --model gpt-6.1-sol --effort high --workers 16 --hours 6 --pytest-addopts=--rootdir=.
python3 tasks/programbench/runner.py all --task jgm__pandoc.5caad90 --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --workers 1 --hours 96 --pytest-addopts=--rootdir=.
```

- Each harness has its own team image (`--harness`); a task's images for two harnesses share nothing but
  the cleanroom.
- A one-agent run is `--workers 1`: the same image, prompts, skills and policies as a larger team.
- The team's container has 64 GiB of memory for each worker and 8 GiB for the services, within 80 % of the
  host's memory; what goes over it is ended in the container. `--memory`, `--cpus` and `--pids` set other limits
  (they are `docker run`'s), and `--docker-arg` for anything else. The workers start a stagger apart
  (`--wake-schedule`, by default 30 seconds in the first hour of the ramp and 3 seconds after it).
- Several tasks can run side by side: `all --task <id> --task <id> ...` gives each its own containers, network
  and output directory (`<out>/<task id>`) and an equal part of the 80 % of the host's memory; `--jobs 1` runs them one
  after another. Runners that are started apart do not know of one another: name each one's `--memory`.
- An evaluation's containers have 128 GiB of memory each (`--eval-memory`), and on one host as many evaluations run
  at a time as fit into 80 % of its memory (`--eval-slots`), over all runners; the others wait.

### 3.7 Scoring and What a Run Leaves

```bash
python3 tasks/programbench/runner.py eval   --task jgm__pandoc.5caad90 --out out/pbench/pandoc-smoke-w4-1h \
    --pytest-addopts=--rootdir=.
python3 tasks/programbench/runner.py report --out out/pbench/pandoc-smoke-w4-1h
```

The report prints two scores from the same `eval.json`, with ProgramBench's own functions:

- **RAW / CLI**: resolved tests over test rows, what `programbench eval` prints;
- **CANONICAL-KEPT**: the same after test names that appear on several rows are counted once, the
  leaderboard's basis.

It ends with the number of the run's model calls, and of those that failed: a run that lost many of them worked for
less than its hours.

`--pytest-addopts=--rootdir=.` belongs to every evaluation whose score is to be compared: a hidden test is counted by its
name, which pytest derives from its root directory, and that is another one when the team's repository has a
`pyproject.toml` or a `pytest.ini` of its own. Without the option such a team's tests count as not run, most of them.

Report the canonical-kept score for anything compared across runs. An evaluation that ended in an error
(a compile step that failed or timed out) has no score and is reported as an error.

`<out>/` holds `config.json` and `run.json` (the run's settings), `team.log`, `proxy.log`, `usage/` (the
token ledger) and `<task>/`: `submission.tar.gz`, `result.json` and `result.md` (how the run ended, the
merged pull requests, the board's notes), `chat.json`, `board.sqlite`, `logs/`, `skills/`, and
`trajectories/` (every worker session's archive; `python3 core/agent/archive.py check <out>/<task>`
verifies them). A run that left no submission (`EXPORT_FAILED`) is not evaluated; its `team.log` says why.
When the team's container ended without a submission (it was killed, say), `<out>/unexported/` has the team's repository
and the run's records. `python3 tasks/programbench/submission.py export --from-dir
<out>/unexported/gitea/repositories/<name>/main.git --ref main --task <task id> --out-dir <new out>` makes a submission of
what the team had merged; a run that was killed did not have its time, and is no result.

A run that **failed** (its team could not go on: its workers could not be woken, one of its services kept
stopping, its supervisor was killed) is no result. `run` and `all` end with an error, and `all` does not
evaluate it. What the team's `main` held then is still exported, beside `<out>/<task>/RUN_FAILED`, which
says why the run failed; `runner.py eval --include-failed` evaluates it, and the report marks its
numbers as no result. So is a run whose model gateway had stopped serving it: when the last twenty or
more model calls in its ledger were all refused, over five minutes or more, the team could not work to
its end, whatever its state. A request the gateway found invalid (status 400) counts as neither served
nor refused there, and a gateway that is away for a moment as the run ends has not left the team.
A run that was stopped from outside (`docker stop` of the team's container, or the runner interrupted)
leaves its `main` as its submission.

---

## 4. DeepSWE

DeepSWE runs use the tasks of Harbor's `datacurve/deep-swe-1-1` (DeepSWE v1.1): a real repository at a
base commit, an instruction, and hidden tests. As on ProgramBench, a run's team works in **one
container** of the task's **team image**: the task's own image with the skill and one harness's command
installed, built once for a task and a harness. The team's whole submission is one patch, its `main`
against the base commit, which the task's official verifier grades through pinned Harbor
([tasks/deepswe/README.md](../tasks/deepswe/README.md)).

Prerequisites: those of ProgramBench ([3](#3-programbench): Docker usable by the user who runs the
runner, Python 3.11 or later, `uv`, a model gateway), and Docker Compose v2, which Harbor's Docker
backend uses. Harbor runs `docker` itself, whatever `AGENSH_DOCKER` says: grading needs Docker access
without `sudo`.

### 4.1 Install: the Pinned Tasks and Harbor

```bash
python3 tasks/deepswe/runner.py download
```

resolves `datacurve/deep-swe-1-1` at the ref pinned in
[`tasks/deepswe/configs/deepswe-hard.yaml`](../tasks/deepswe/configs/deepswe-hard.yaml) with Harbor's own
package resolver, and exports the suite's ten tasks (DeepSWE-Hard) into `.deepswe/tasks`. It records
the packages' refs and every file's hash in `.deepswe/tasks/dataset-lock.json`. No model is called.
The first `uv run` installs the pinned environment (Harbor 0.24.0; Python 3.13 or later, which `uv`
fetches) in `tasks/deepswe/.venv`. `.deepswe/` is ignored by Git and is in no image's build context.

Another selection of tasks is a suite file of your own and a directory for it (a directory holds one
suite's download):

```yaml
# my-suite.yaml
datasets:
  - name: datacurve/deep-swe-1-1
    ref: sha256:5affcd534fd90ac85d202d4c63f8b35ddc942140afdd5d60014a21365440a2f5
    task_names:
      - datacurve/vulture-persistent-analysis-cache
      - datacurve/pest-character-class-coalescing
```

```bash
python3 tasks/deepswe/runner.py download --suite my-suite.yaml --tasks-dir .deepswe/tasks-mine
```

A task's directory has its definition (`task.toml`: its image, base commit, budget and resources), its
`instruction.md`, and its `tests/` and `solution/`. The last two are there for Harbor's grading and
stay on the host: a team's container holds the task's image and the instruction, and nothing else of
the task.

### 4.2 Build the Team Image

```bash
python3 tasks/deepswe/runner.py image --task termenv-preserve-ansi-resets --harness claude
```

builds `agensh-deepswe:termenv-preserve-ansi-resets-claude` from the task's image (`docker_image` in its
`task.toml`, pulled when it is not on this host;
[tasks/deepswe/docker/Dockerfile](../tasks/deepswe/docker/Dockerfile)). A task is named with or without
its organization (`datacurve/`). The first stage, the skill and the harness, is ProgramBench's word for
word: Docker builds it once for both. The last stage makes the team's user (uid 10000) and hands it the
image's home, `/root`, where the task's toolchains and their caches are; `/app`, the task's repository
at its base commit with its dependencies installed, stays root's. What the image installed from `/app`
in development mode (`pip install -e`) is made to follow a worker's own checkout
([tasks/deepswe/README.md](../tasks/deepswe/README.md#the-tasks-checkout-and-the-workers)). The build then
checks, in a container of the image, that the team's user is not root and cannot become it, that `/app`
is at the base commit, unchanged and not the team's to change, that the skill is installed, and that a
development-mode install resolves into a copy of the checkout. The team image is 2.5 to 4 GB larger
than the task's: the home is copied for its new owner, and the skill is about 1 GB.

Build again after changing this tree: the image holds a copy of it. The gateway and the model proxy are
as on ProgramBench ([3.2](#32-the-model-gateway-and-the-proxy)).

### 4.3 Smoke Walkthrough (4 Workers on One Task)

```bash
export UPSTREAM_AUTH_TOKEN=...
python3 tasks/deepswe/runner.py all --task termenv-preserve-ansi-resets --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --effort high \
    --workers 4 --out out/deepswe/termenv-w4
```

`all` builds the image, runs the team, grades the submission and prints the scores; `image`, `run`,
`eval` and `report` are its four steps, and `--skip-image` leaves the first out. What happens:

1. The runner creates a Docker network with no route out, starts the proxy on it and the team's
   container, which gets the task's own allowance for each worker (2 CPUs and 8 GiB for these tasks)
   and 2 CPUs and 4 GiB for the team's services. In the container, `team_entry.py` points the harness
   at the proxy, makes the team's repository from the history of `/app`, and runs `agensh start` with
   DeepSWE's pack: Gitea, Mattermost, the board and the workers start as on a user's system; every
   worker's checkout starts as a copy of `/app`, with what the task's image installed there; every
   worker gets the task's description (the instruction, the repository, the base commit, the budget) as its
   kickoff. What the container prints is `<out>/team.log`.
2. The run lasts the task's budget, 90 minutes for these tasks, from the moment the services and the
   checkouts are ready. The workers coordinate through pull requests, Mattermost and the board; the
   run ends early once every worker has retired, or the ones that are left have been idle for three minutes.
3. At the end of the budget (or of the token budget, with `--max-tokens`) the team's `main` is taken as
   it is, the team is stopped, and `main` is frozen as `<out>/model.patch` and `<out>/submission.json`.
   The runner copies the container's output to `<out>/`, writes `<out>/attempt.json` (how the run went,
   and its tokens) and then removes the containers and the network (interrupted, it stops the team first,
   as on ProgramBench: [3.4](#34-smoke-walkthrough-4-workers-1-hour-on-pandoc)).
4. `eval` replays the patch in the task's own image and has Harbor run the task's official verifier, in
   the verifier's own container: `<out>/evaluation.json` has the reward, 0 or 1. No model is called.
5. `report` prints the scores.

`--budget 1800` runs a shorter smoke; the task's description then states the budget exactly. A result under
another budget than the task's own is not the task's.

To look into a running team: `docker exec <run>-team agensh status` (the run's name is in
`<out>/run.json`), or `--keep` to leave the containers after the run.

### 4.4 DeepSWE-Hard Across Team Sizes

```bash
python3 tasks/deepswe/runner.py suite --harness claude --upstream https://gateway.example \
    --model claude-opus-5.5 --effort high --team-sizes 1 2 4 --trials 3 --single-trials 5 \
    --jobs 4 --out out/deepswe/hard
```

runs every downloaded task (`--task <name>`, repeatable, names some) at every team size, `--trials`
times each (`--single-trials` for the one-agent team, whose trials give pass@k), `--jobs` attempts at a
time. It builds each task's image first, grades each attempt when its run ends, and prints the report
at the end. An attempt is `<out>/<task>/n<N>/trial-<k>/`.

- **Room.** Every attempt is a container with the task's allowance for each of its workers, so four
  teams of four at a time may use 4 × (4 × 8 + 4) = 144 GiB and 4 × (4 × 2 + 2) = 40 CPUs. `--memory`
  and `--cpus` give each team's container another limit (`0`: none; by itself none is more than 80 % of the
  host's memory); a build or a test that needs more
  than its container has is killed in it, so results under a smaller limit are not those of the task's
  own conditions.
- **Going on.** Run the same command again after an interruption: an attempt that is there is left as
  it is, whatever became of it, and what is ungraded is graded. To run an attempt again, remove its
  directory. Nothing is retried on its own. Ctrl-C (or SIGTERM, or a closed terminal) ends a suite: no
  further attempt is started, and the teams of the attempts under way are stopped and their output taken,
  which a second Ctrl-C does not break off; those attempts are run anew by the next `suite`. A container
  the runner kept because its output could not be copied gives it up to that next `suite`, into the
  directory that is set aside, before it is removed; when it still cannot be copied, the suite says so
  and leaves the attempt alone.
- **Order.** The attempts run a team size after another, in it a trial after another, and in that the tasks in the
  suite's order; each is graded before its job begins the next. `--gap` leaves that many seconds between two
  starts, `--max-workers` limits the workers at work at a time over all teams, whatever their sizes, and
  `--graders` grades so many attempts at a time beside the ones that run, which then do not wait. `--chain 5`
  runs chains of five tasks that follow one another, `--jobs` chains at a time, each trial's one task further on
  than the trial's before: the trials of a team size are then at different tasks (but for the time by which
  their chains start apart).
- **One agent** is `--team-sizes 1`: the same image, prompts, skills and policies as a larger team.
- **Other harnesses** are as on ProgramBench ([3.6](#36-other-harnesses-team-sizes-and-one-agent-runs)):
  `--harness codex --model gpt-6.1-sol`, or `--harness copilot` with `--copilot-provider-type`.

### 4.5 Steering a Run

DeepSWE's pack ([tasks/deepswe/skill_pack.py](../tasks/deepswe/skill_pack.py)) is every
benchmark's ([tasks/common/skill_pack.py](../tasks/common/skill_pack.py): 4 workers, and no skill but `worker`). The runner's
options outrank the pack. `--skills` adds a skill by name
(`deadline`, `idle_watchdog`, `adaptive_n_agent`, `tester`:
[testers](../tasks/deepswe/README.md#the-testers) that write cases from the task; `token_budget` comes with `--max-tokens`),
`--param name=value` sets a skill parameter, and `--skill-config FILE` runs a file that builds on the
pack:

```python
# deepswe_mine.py
from tasks.deepswe.skill_pack import config

config.setup(workers=2, skills=['deadline', 'idle_watchdog'])
config.apply_params(dict(idle_after='20m'))
```

```bash
python3 tasks/deepswe/runner.py run --task termenv-preserve-ansi-resets --harness claude \
    --upstream https://gateway.example --model claude-opus-5.5 --skill-config deepswe_mine.py
```

`python3 -m skills check --skill-config deepswe_mine.py` validates such a file, and `describe` lists its
parameters, hooks and prompts.

### 4.6 Grading, Scores and What an Attempt Leaves

```bash
python3 tasks/deepswe/runner.py eval   --out out/deepswe/hard      # an attempt's directory, or a suite's
python3 tasks/deepswe/runner.py report --out out/deepswe/hard \
    --prices input=5,cached_input=0.5,cache_write=6.25,output=25     # US dollars per million tokens
```

`eval` grades each submission once: a grading that ended in an error, or that was interrupted, is put
aside and repeated by the next `eval`. It refuses to grade when the task's image is no longer the one
the team ran on. `report` prints a row for each team size and a line for each attempt, and writes
`<out>/summary.json`:

- Only an attempt that finished and was graded has a result, the verifier's reward of 0 or 1. An
  attempt whose run came to its own end has finished: every worker left, its time was over, or its
  token budget was spent. An attempt that failed (its run did not come to its end, or was stopped from
  outside) is an error, not a zero; what it had merged is kept, is graded only with `eval
  --include-failed`, and is never its result. So is an attempt whose model gateway had stopped serving it
  (the last twenty or more model calls in its ledger were all refused, over five minutes or more: a
  credential that ran out, a gateway that went away). The report says for each attempt how many of its
  model calls failed.
- `suite` and `all` exit with 1 when a grading ended in an error, and `all`, as `run`, when the attempt
  failed. A failed attempt of a `suite` is an outcome its report counts, not an error of the suite.
- A `suite` that is run again goes on with the attempts that are missing. One that was interrupted (its
  runner was stopped before the attempt was recorded) is run anew: what it left is kept beside it, as
  `trial-<k>.interrupted-<time>`, and its containers and network are removed. An attempt another runner
  is running is left alone.
- **Accuracy** is the mean over the trials of each trial's resolved share, unknown while an attempt of a
  trial is ungraded. **pass@k**, for the one-agent team, is in `summary.json`, with each task's accuracy.
- Latency is the run's own time, from its clock's start to its end; tokens are the proxy's count of
  every model call of the team, and their cost is given when the model's prices are.

An attempt's directory:

| File / directory | Contents |
|---|---|
| `model.patch`, `submission.json` | The submission: the committed difference from the base commit to the team's `main`, binary changes included, with the base and head commits, the head's tree and the patch's hash. Nothing is committed on a worker's behalf |
| `attempt.json` | The task, the team's size, harness and model, `exported` or `failed` and why, the run's start and end, the pull requests merged, and the tokens (the run's and each worker's) |
| `config.json`, `run.json` | The run's settings, and its name, image and the task's image as it was |
| `team/` | The run's own records: `result.json` and `result.md` (how it ended, the merged pull requests, the board's notes), `chat.json`, `board.sqlite`, `logs/`, `skills/`, and `trajectories/` (every worker session's archive; `python3 core/agent/archive.py check <out>/team` verifies them) |
| `new_test.patch` | The workers' own tests, when they pushed any to the branch `new_test`: no part of the submission |
| `usage/`, `team.log`, `proxy.log` | The proxy's token ledger, and what the two containers printed |
| `evaluation.json`, `harbor/`, `evaluation.log` | The grade, and Harbor's own records of the trial |

The gateway's credential is in none of these files: the workers only ever reach the proxy. `team/`
holds what the workers said and did; look through an attempt's directory before you publish it.

---

## 5. Conditions & Reference Notes

- **Wake ramp.** The run's clock starts once its services are ready; the workers are then woken one
  after another, on the run's time. How far apart is the wake schedule, seconds apart by minute of the
  ramp ([`core/common/wake_schedule.py`](../core/common/wake_schedule.py)): by default 30 seconds in the
  first hour and 3 seconds after it (`30:-60,3:61-`). A worker's first prompt is always its kickoff: its
  router holds whatever arrives earlier until the kickoff is delivered (for at most five minutes).
- **Retirement.** Calling `retire` ends a worker's session, archives it and retires its account. With
  more work to do, a replacement is provisioned on the current `main`, with the complete recent board,
  and woken with the same kickoff; with none, the slot is closed. In a run with a time limit no
  replacement is admitted in its last 15 minutes. `config.setup(replace_retired='always')` in a `--skill-config` file
  replaces every worker ([skills/README.md](../skills/README.md#writing-a-pack)).
- **Messages.** A direct message, and an `@` in the channel, ends its reader's turn, and the next one begins with
  it (`config.setup(direct_messages='show')`: neither does). So does a reminder that the run
  nears its end, which every worker gets as a message from the user (`--param deadline_on_board=true`: as a note on
  the board). A note on the board comes with the result of a worker's next call of a team tool,
  or with its next turn.
- **Claims.** A `CLAIM` on the board stands for as long as its author is on it: until it claims something else, retires, is
  removed or cannot go on ([core/board-service](../core/board-service/README.md)).
- **What a worker is told of the time.** In a run with a time limit the kickoff says how long the run is and
  when it ends, and each reminder how long is left and until when (`--param tell_time=false`: the kickoff
  says nothing of it, and a reminder how long is left and no more).
- **The end of a run.** A run with a time limit ends at it, or before it once every worker has left or the ones that are left
  have been idle for three minutes;
  one with a token budget, when that is spent. Each is the run's own end, and the run is done.
  Its result is the team's `main` as it is at that moment: the commit is read before the team is
  stopped, and what is merged while it is being stopped is not part of the result. A run that failed, or
  that was stopped from outside, is no result on DeepSWE; on ProgramBench one that failed is none, and
  one that was stopped leaves its `main`.
- **Reminders and nudges.** None, in the skill's own pack and in the benchmarks': `deadline` (reminders at T-15m and T-5m),
  `idle_watchdog`, `publish_nudge`, `silence_watchdog`, `token_budget`, `adaptive_n_agent` and `tester` are off unless a run
  names them.
- **Isolation on a benchmark.** On ProgramBench and DeepSWE the team's container is on an internal Docker network with the model
  proxy and nothing else; it has no route to the Internet, and the workers have no web tools. (On Terminal-Bench it has the
  Internet when the task does: [its guide](../tasks/tbscience/README.md#what-a-run-is-given).) With Docker
  28 or later the network has no address on the host either (its gateway mode is `isolated`); with an
  older Docker the container can still reach what the host itself serves on every interface (a web proxy
  there would give the team the Internet), and the runner, which asks the Docker server for its release,
  says so when it makes the network. The team
  runs as an unprivileged user of its own (uid 10000) in a container that cannot gain privileges. On
  ProgramBench the reference program is execute-only for it; on DeepSWE the task's hidden tests and its
  solution are never in the container, and the task's own checkout is not the team's to change. All of
  a team's workers are in one container and run as one user: they are isolated from the host and the
  network, not from one another.
- **The harness's tools on a benchmark.** A worker has a reduced set of its harness's own tools, which is the
  same whatever a release of the harness brings: sub-agents and the harness's own goals and memory are switched off, and there
  are no web tools. (Codex heeds the reduced set for its older sub-agents alone: the benchmarks' pack switches the newer ones
  off by `codex_config`.) A team of the agensh skill has all of the tools ([2.6](#26-team-size-and-skills)); a pack
  says which it is (`config.setup(harness_tools=...)`, reduced when it says nothing).
- **A team's room on DeepSWE.** A task states one agent's CPUs and memory. The team's container gets
  that for each worker, and a share for the team's services, as one limit for the team: the workers
  share it, and the home, the toolchains' caches and the ports with it. Each worker has a checkout of
  its own, a copy of the task's `/app`.
- **The proxy.** It holds the gateway's credential and sends it to the gateway only, forwards only the
  calls that carry its run's key, streams
  `text/event-stream` incrementally, enforces a 600-second per-read timeout and a 15-second connect
  timeout (retried before anything is forwarded), removes declarations of tools that ask a human, and
  logs usage per worker.
- **Cleanroom version.** This tree uses `task_cleanroom_v6` for the team image and the evaluation. Record
  your checkout revision, evaluator revision and image digests when comparing across runs.

---

## 6. Security, Support & Contributing

### Security and support

Report security vulnerabilities privately as described in [SECURITY.md](../SECURITY.md). Read
[2.8](#28-what-a-team-can-do-on-your-system) before you start a team on a system you care about. Never
commit credentials: a gateway's token belongs in your environment, and `~/.agensh` and a run's output
hold account tokens while a run lasts.

Use [GitHub Issues](https://github.com/microsoft/Agensh/issues) for bugs,
configuration questions, and feature requests. Include the commit SHA, the harness and its release,
steps to reproduce, and relevant logs with credentials removed.
This project is licensed under the [MIT License](../LICENSE).

### Contributing

Python and shell sources use underscores between words. Service directories (`board-service`,
`mini-router`, `secret-service`) are hyphenated, as are conventional tool-required names such as
`package-lock.json`. Harness-specific worker code lives in `core/agent/claude`, `core/agent/codex`,
`core/agent/copilot` and `core/agent/pi`; shared runtime code lives in `core/agent`.

Before sending a change, run the checks CI runs, and an installation into a home of its own:

```bash
for pack in agensh/skill/skill_pack.py agensh/skill/repository_example.py tasks/*/skill_pack.py; do
  python3 -m skills check --skill-config "$pack"
done
python3 -m skills check --skill-config agensh/skill/skill_pack.py --skills adaptive_n_agent
git ls-files '*.py' | xargs python3 -m py_compile
git ls-files '*.sh' bin/agensh | xargs -n1 bash -n
git ls-files '*.js' '*.cjs' '*.mjs' | xargs -n1 node --check
(cd core/mini-router && npm ci && npm run build)
./install.sh --home /tmp/agensh-home --harness none && /tmp/agensh-home/bin/agensh doctor
```

The launcher, the board, the bridges and the skills run on the Python `install.sh` installs (3.12); the
skills' own checks and the benchmarks' runners need Python 3.11 or later; DeepSWE's grading runs in its
own pinned environment (`tasks/deepswe/uv.lock`, Python 3.13 or later); the router needs Node.js 22.13
or later.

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
