"""In a benchmark's team container, what every entry point does around its own part (tasks/README.md, "How
a benchmark runs a team").

A benchmark's image starts its own entry point (tasks/<benchmark>/team_entry.py), which the runner on the
host gives the run's settings (tasks/common/host.py). Everything of the run happens in that one container, as one
user: the skill's Gitea, Mattermost and board, and the workers, which are sessions of the image's harness.
The container's only way out is the model proxy, unless the task has the Internet. The entry point's own part is what the
team's repository starts from, the request, and the form in which the team's `main` leaves; the rest is here:

    load_config          the run's settings (/run/agensh/config.json)
    harness_settings     the image's harness pointed at the model proxy, each worker under its own key, which
                         carries the run's key (AGENSH_PROXY_KEY, which the runner gives this container)
    run_team             `agensh start` with the benchmark's pack, then `agensh wait` until the run has ended
    outcome              how the run ended: done, stopped or failed, and why
    delivered            the commit of the team's `main` that is the run's result
    keep                 what the run leaves beside its result: logs, worker archives, the board
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time

HOME = Path(os.environ.get('AGENSH_HOME') or '/opt/agensh')
APP = HOME / 'app'
AGENSH = str(HOME / 'bin/agensh')
CONFIG = Path(os.environ.get('AGENSH_BENCH_CONFIG') or '/run/agensh/config.json')
OUT = Path(os.environ.get('AGENSH_BENCH_OUT') or '/out')
# `agensh start` and `agensh wait`: the run is still starting, or still working.
STILL_RUNNING = 3
# `agensh wait` returns when the team stands still without having ended, and when errors have stopped workers, for the agent
# that launched it to look into it. Here that is none: the run asks the workers themselves (agensh/supervisor.py, ask_idle),
# their routers try again, and it is waited for again.
TEAM_IDLE, AGENTS_FAILING = 4, 5
# What a session of Pi has from Pi's own files alone, which harness_settings writes: a team's start refuses it.
PI_OWN = ('PROMPT_TOKENS', 'OUTPUT_TOKENS', 'COMPACT_FRACTION')


class Stopped(Exception):
    """The container was told to stop."""


def log(text: str) -> None:
    print(f'[team {time.strftime("%H:%M:%S")}] {text}', flush=True)


def load_config() -> dict:
    return json.loads(CONFIG.read_text())


def harness_settings(config: dict) -> tuple[dict[str, str], dict[str, str]]:
    """Point the image's harness at the model proxy: the environment every session gets, and each worker's
    own (its key, which is how the proxy tells the workers' token use apart). The proxy holds the gateway's
    credential; the key a session sends names the session and carries the run's key, without which the proxy
    forwards nothing. The harness's configuration here is the run's, not a user's."""
    harness, proxy, model = config['harness'], config['proxy'].rstrip('/'), config.get('model')
    env: dict[str, str] = {}
    worker: dict[str, str] = {}
    secret = os.environ.get('AGENSH_PROXY_KEY', '')
    suffix = f'.{secret}' if secret else ''
    key, team = 'local-proxy-{worker}' + suffix, 'local-proxy-team' + suffix
    if harness == 'claude':
        env.update(ANTHROPIC_BASE_URL=proxy, ANTHROPIC_API_KEY=team, DISABLE_AUTOUPDATER='1',
                   DISABLE_TELEMETRY='1', DISABLE_ERROR_REPORTING='1', CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
                   ENABLE_CLAUDEAI_MCP_SERVERS='false', API_TIMEOUT_MS='600000')
        if model:
            for name in ('ANTHROPIC_MODEL', 'ANTHROPIC_DEFAULT_HAIKU_MODEL', 'ANTHROPIC_DEFAULT_SONNET_MODEL',
                         'ANTHROPIC_DEFAULT_OPUS_MODEL', 'ANTHROPIC_SMALL_FAST_MODEL'):
                env[name] = model
        worker['ANTHROPIC_API_KEY'] = key
    elif harness == 'codex':
        if not model:
            raise SystemExit('a Codex run needs a model (the runner\'s --model)')
        codex_home = Path.home() / '.codex'
        codex_home.mkdir(parents=True, exist_ok=True)
        (codex_home / 'config.toml').write_text('\n'.join([
            f'model = {json.dumps(model)}',
            'model_provider = "agensh"',
            'check_for_update_on_startup = false',
            '',
            '[analytics]', 'enabled = false', '',
            '[feedback]', 'enabled = false', '',
            '[model_providers.agensh]',
            'name = "Agensh model proxy"',
            f'base_url = {json.dumps(proxy + "/v1")}',
            'wire_api = "responses"',
            'env_key = "CODEX_PROVIDER_API_KEY"',
            'requires_openai_auth = false',
            'supports_websockets = false',
            'request_max_retries = 5',
            'stream_idle_timeout_ms = 600000',
            '']))
        env['CODEX_PROVIDER_API_KEY'] = team
        worker['CODEX_PROVIDER_API_KEY'] = key
    elif harness == 'copilot':
        if not model:
            raise SystemExit('a Copilot run needs a model (the runner\'s --model)')
        provider = config.get('copilot_provider_type') or 'openai'
        env.update(COPILOT_OFFLINE='true', COPILOT_AUTO_UPDATE='false', COPILOT_PROVIDER_TYPE=provider,
                   COPILOT_PROVIDER_BASE_URL=proxy + ('/v1' if provider == 'openai' else ''), COPILOT_PROVIDER_API_KEY=team,
                   COPILOT_MODEL=model)
        if provider == 'openai':
            env['COPILOT_PROVIDER_WIRE_API'] = 'responses'
        worker['COPILOT_PROVIDER_API_KEY'] = key
    elif harness == 'pi':
        if not model:
            raise SystemExit('a Pi run needs a model (the runner\'s --model)')
        directory = Path.home() / '.pi/agent'
        directory.mkdir(parents=True, exist_ok=True)
        # Pi knows of a model of one's own what it is told here: the run's budgets, of which a twentieth of the
        # prompt is kept free. The proxy limits the output.
        prompt = config.get('prompt_tokens') or 272000
        window, compaction = int(prompt * 0.95), {}
        if config.get('compact_fraction'):
            begin = min(int(prompt * config['compact_fraction']), window - 1)
            compaction = dict(compaction=dict(enabled=True, reserveTokens=window - begin,
                                              keepRecentTokens=min(20000, begin // 2)))
        (directory / 'models.json').write_text(json.dumps(dict(providers=dict(agensh=dict(
            api='openai-responses', baseUrl=proxy + '/v1', apiKey='$PI_PROVIDER_API_KEY',
            models=[dict(id=name, reasoning=True, contextWindow=window, maxTokens=config.get('output_tokens') or 16384,
                         thinkingLevelMap=dict(xhigh='xhigh', max='max'), compat=dict(supportsMaxOutputTokens=False))
                    for name in dict.fromkeys([model, *(config.get('agent_models') or {}).values()])])))))
        (directory / 'settings.json').write_text(json.dumps(dict(
            defaultProvider='agensh', defaultModel=model, httpIdleTimeoutMs=600000, cacheWarming='off',
            retry=dict(maxRetries=5, baseDelayMs=500), **compaction)))
        env.update(PI_OFFLINE='1', PI_PROVIDER_API_KEY=team)
        worker['PI_PROVIDER_API_KEY'] = key
    else:
        raise SystemExit(f'unknown harness {harness!r}')
    return env, worker


def agensh(*arguments: str, env: dict[str, str]) -> int:
    return subprocess.run([AGENSH, *arguments], env=env).returncode


def run_directory(name: str) -> Path | None:
    """The directory of the task's newest run."""
    runs = sorted((HOME / 'runs').glob(f'{name}-*'))
    return runs[-1] if runs else None


def run_team(config: dict, *, name: str, request: Path, repository: Path, pack: Path, hours: float,
             extra: tuple[str, ...] = ()) -> tuple[int | None, Path | None]:
    """Run the team on the task: `agensh start` with the benchmark's pack and the request, the team's
    repository starting from `repository`, then `agensh wait` until the run has ended. A container that is
    told to stop ends the run first, so that what the team has merged is still its result.

    Returns how the run ended (`agensh wait`'s exit status: 0 for a run that ended or was stopped, 1 for one
    that failed; None when the team did not start) and the run's directory.

    Once the run has ended a stop is no longer taken: it must not break off the entry point's export of the
    result, which follows. Docker gives the container ten minutes before it kills it (tasks/common/host.py)."""
    harness_env, worker_env = harness_settings(config)
    env = dict(os.environ, **harness_env)
    # What this prints is the run's log: no links with a password in them.
    (HOME / 'config.json').write_text('{"signin_links": false}\n')
    # The pack's settings for this task alone are looked up by the benchmark's id of it.
    command = ['start', '--task', name, '--task-id', str(config['task']), '--harness', config['harness'],
               '--workers', str(config['workers']),
               '--hours', str(hours), '--request-file', str(request), '--repo', str(repository),
               '--skill-config', str(config.get('skill_config') or pack),
               # A task's repository is the task's, with Git LFS in it or not: the team has what the image has.
               '--lfs-pointers',
               '--usage-url', config['proxy'].rstrip('/') + '/usage', *extra]
    for key, value in worker_env.items():
        command += ['--worker-env', f'{key}={value}']
    if config['harness'] == 'pi':
        for own in PI_OWN:
            command += ['--env', f'{own}=']
    for flag, key in (('--model', 'model'), ('--effort', 'effort'), ('--wake-schedule', 'wake_schedule')):
        if config.get(key):
            command += [flag, str(config[key])]
    for skill in config.get('skills') or []:
        command += ['--skills', skill]
    for param in config.get('params') or []:
        command += ['--param', param]
    if config.get('max_tokens'):
        command += ['--skills', 'token_budget']
    started = agensh(*command, env=env)
    if started not in (0, STILL_RUNNING):
        log(f'the team did not start (agensh start exited {started})')
        return None, run_directory(name)

    # Wait in rounds: each prints where the team is, which is this container's log.
    def stop(_number, _frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise Stopped()
    signal.signal(signal.SIGTERM, stop)
    try:
        while True:
            code = agensh('wait', name, '--timeout', '600', env=env)
            if code not in (STILL_RUNNING, TEAM_IDLE, AGENTS_FAILING):
                break
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        log(f'the run ended (agensh wait exited {code})')
    except Stopped:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        log('told to stop: ending the run')
        agensh('stop', name, '--reason', 'the container was stopped', '--timeout', '540', env=env)
        code = 0
    return code, run_directory(name)


def outcome(run_dir: Path | None) -> tuple[str | None, str]:
    """How the run ended, as its result says: its state (`done`, `stopped` or `failed`; None when it left no
    result) and why."""
    try:
        result = json.loads((run_dir / 'result.json').read_text())
        return result.get('state'), str(result.get('reason') or '')
    except (OSError, ValueError, AttributeError, TypeError):
        return None, 'the run left no result'


def delivered(run_dir: Path | None) -> str | None:
    """The commit of the team's `main` that is the run's result: the run put it into the repository the team
    started from (`agensh start --repo`). None when the run delivered nothing there."""
    try:
        delivery = json.loads((run_dir / 'result.json').read_text()).get('delivery') or {}
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    return delivery.get('commit') if delivery.get('kind') == 'branch' else None


def keep(run_dir: Path | None, destination: Path, name: str) -> None:
    """What the run leaves, beside its result in the benchmark's own form: how it ended, its logs, every
    worker session's archive, the skills' records and the board's history. One that cannot be copied is said
    and left out: it never costs the run its result, which the entry point exports first."""
    def copy(source: Path, target: Path) -> None:
        try:
            if source.is_dir():
                shutil.copytree(source, target, symlinks=True, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns('envs', '*.sock'))
            elif source.is_file():
                shutil.copy2(source, target)
        except (OSError, shutil.Error) as error:
            log(f'WARNING: {source.name} was not kept whole: {str(error)[:300]}')

    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        log(f'WARNING: the run\'s records were not kept: {error}')
        return
    if run_dir is not None:
        for entry in ('result.json', 'result.md', 'chat.json', 'run.json', 'status.json', 'logs', 'trajectories',
                      'skills', 'control', 'acp'):
            copy(run_dir / entry, destination / entry)
    copy(HOME / 'tasks' / name / 'board.sqlite', destination / 'board.sqlite')
