# Core Infrastructure

`core/` contains what every Agensh team runs on, whatever the benchmark: worker
containers and single-agent harness adapters, the shared context board, the
per-worker event router, the identity service, the model proxy, the Compose
project directory, and the stack and prompt generators. It holds no benchmark's
prompts, launchers or settings; a benchmark describes what it adds to the stack
in `tasks/<benchmark>/compose_profile.py`.

## Directory map

| Path | Responsibility | Guide |
|---|---|---|
| `core/agent/` | Worker Dockerfiles (`Dockerfile`, `Dockerfile.base`), `entrypoint.sh`, shared `harness_config.py`, ACP bridge & event exporter, shutdown archiving, generation rotation, the Copilot/Pi/Codex/Claude adapters, and the MCP servers a worker starts (`mcp/board.cjs`, `mcp/notice_shim.cjs`) | [agent/README.md](agent/README.md) |
| `core/board-service/` | FastAPI shared context board, MySQL persistence, boolean grep, `G<n>` unfold, and `/system/*` skill runtime endpoints | [board-service/README.md](board-service/README.md) |
| `core/mini-router/` | Per-worker TypeScript router (Gitea SSE + Mattermost WebSocket → ACP) | [mini-router/README.md](mini-router/README.md) |
| `core/secret-service/` | Worker identities: token distribution, account rotation on retirement (`identities.py`), and the Mattermost plugin for retired accounts (`retired-accounts-plugin/`) | [secret-service/README.md](secret-service/README.md) |
| `core/common/` | The run's clock (`run_control.py`), read by the bridges and the identity service and written by the runners, and the wake ramp's schedule (`wake_schedule.py`: seconds apart by minute of the ramp), which both runners read | — |
| `core/proxy/` | Model proxy (`model_proxy.py`, `code_mode_limits.py`, `usage_meter.py`) and allowlist HTTP/S egress filter (`egress_filter.py`) | [proxy/README.md](proxy/README.md) |
| `core/docker/` | Compose project directory: bootstrap provisioning (`bootstrap/`), nginx edge proxy (`nginx-edge/`), and database schemas (`mysql-init/`) | [docker/README.md](docker/README.md) |
| `core/scripts/` | Compose wrapper that keeps the caller's environment out of a stack (`compose.py`) and the render-diff check (`render_check.sh`) | [scripts/README.md](scripts/README.md) |
| `core/tools/` | Team stack generator (`gen_compose_prod.py`), prompt reference exporter (`export_prompts.py`), and deterministic render snapshot tool (`render_snapshot.py`) | [tools/README.md](tools/README.md) |

## Local checks

From the repository root:

```bash
git ls-files 'core/*.py' 'core/**/*.py' | xargs -r python3 -m py_compile
git ls-files 'core/*.sh' 'core/**/*.sh' | xargs -r -n1 bash -n
(cd core/board-service && python3 -m unittest discover -s tests)
(cd core/mini-router && npm ci && npm run build)
```
