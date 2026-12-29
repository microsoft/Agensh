# Core Infrastructure

`core/` contains what every Agensh team runs on, whatever the task: the workers' runtime and harness
adapters, the shared context board, the per-worker event router, the identity service and, for runs
that keep their model credential away from the team, or whose Copilot has a provider of the user's own, the model proxy. All of it runs as processes of
one user on one system: the launcher ([`agensh/`](../agensh/__init__.py)) starts them for a run and
stops them at its end. It holds no task's prompts or settings.

## Directory map

| Path | Responsibility | Guide |
|---|---|---|
| `core/agent/` | One worker: its setup (`worker_setup.py`), its bridge and event reports, generation archives, the Claude Code, Codex, Copilot and Pi adapters, and the MCP servers a worker starts (`mcp/board.cjs`, `mcp/notice_shim.cjs`) | [agent/README.md](agent/README.md) |
| `core/board-service/` | FastAPI shared context board on the task's SQLite database, boolean grep, `G<n>` unfold, and the `/system/*` endpoints of the skill runtime | [board-service/README.md](board-service/README.md) |
| `core/mini-router/` | Per-worker TypeScript router (events of Gitea and Mattermost → ACP) | [mini-router/README.md](mini-router/README.md) |
| `core/secret-service/` | Worker identities: each slot's current account, its replacement when the worker retires with more to do, and the slot's closing when it does not | [secret-service/README.md](secret-service/README.md) |
| `core/common/` | The run's clock (`run_control.py`), which the launcher writes and the bridges and the identity service read, and the wake ramp's schedule (`wake_schedule.py`: seconds apart by minute of the ramp) | — |
| `core/proxy/` | Model proxy (`model_proxy.py`, `code_mode_limits.py`, `usage_meter.py`), for a benchmark's team in a container, and for Copilot workers with a provider of the user's own that needs it | [proxy/README.md](proxy/README.md) |

Gitea and Mattermost are the upstream servers, installed by `install.sh` and run by the launcher
([`agensh/gitea.py`](../agensh/gitea.py), [`agensh/mattermost.py`](../agensh/mattermost.py)). The one thing
added to them is a script on their sign-in page, which fills in the account of a run's link
([`agensh/signin.js`](../agensh/signin.js)).

## How the parts meet in a run

    agensh start ── supervisor ──┬─ Gitea (long-running, shared by every task)
                                 ├─ Mattermost + PostgreSQL (new for the run)
                                 ├─ board-service ── the task's SQLite database (kept between runs)
                                 ├─ secret-service ─ the run's accounts
                                 ├─ skills runtime ─ the run's skills (skills/)
                                 └─ for each worker: bridge (acp_bridge.py) ─ harness adapter ─ the harness
                                                     router (mini-router) ── Gitea, Mattermost, board → ACP

The services listen on this host only. A worker's router turns what happens in Gitea and Mattermost,
and what the board and the skills have for the worker, into prompts over the worker's Unix socket; the
bridge behind the socket runs the harness in the worker's checkout.

## Local checks

From the repository root:

```bash
git ls-files 'core/*.py' 'core/**/*.py' 'agensh/*.py' | xargs -r python3 -m py_compile
(cd core/mini-router && npm ci && npm run build)
```
