"""Read one proxy usage sample within a shared discovery/fetch execution deadline."""

from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import tempfile
import time
from typing import Any, Sequence

MAX_USAGE_BYTES = 16 * 1024 * 1024
DEFAULT_TOKEN_QUERY_S = 10.0
# The label the model proxy gives the final evaluation's calls, which its token budget leaves out
# (core/proxy/usage_meter.py).
FINAL_EVALUATION = 'final-evaluation'


def token_query_timeout(default: float = DEFAULT_TOKEN_QUERY_S) -> float:
    raw = os.environ.get('AGENSH_TOKEN_QUERY_S', '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError('AGENSH_TOKEN_QUERY_S must be positive') from error
    if not math.isfinite(value) or value <= 0:
        raise ValueError('AGENSH_TOKEN_QUERY_S must be positive')
    return value


def _stop(process: subprocess.Popen[bytes]) -> None:
    # sudo may need TERM to forward cancellation to its child. Any escalation is
    # limited to the process group this query created; cleanup waits at most 1s.
    for hard in (False, True):
        try:
            if os.name == 'posix':
                os.killpg(process.pid, getattr(signal, 'SIGKILL', 9) if hard else signal.SIGTERM)
            elif hard:
                process.kill()
            else:
                process.terminate()
        except ProcessLookupError:
            return
        except OSError:
            # A group the query cannot signal (sudo's, as root): the waits below bound the cleanup.
            pass
        try:
            process.wait(timeout=0.5)
            return
        except subprocess.TimeoutExpired:
            pass


def _output(command: Sequence[str], deadline: float) -> tuple[int, str]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    # File-backed capture avoids communicate() reader threads: an inherited pipe
    # can otherwise keep cleanup blocked after the query leader exits.
    with tempfile.TemporaryFile() as capture:
        process = subprocess.Popen(
            list(command),
            stdin=subprocess.DEVNULL,
            stdout=capture,
            stderr=subprocess.DEVNULL,
            start_new_session=os.name == 'posix',
        )
        try:
            process.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _stop(process)
            raise
        capture.seek(0)
        stdout = capture.read(MAX_USAGE_BYTES + 1)
        if len(stdout) > MAX_USAGE_BYTES:
            raise ValueError('usage response exceeds 16 MiB')
        return process.returncode, stdout.decode('utf-8')


def _token_count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        return None
    return int(value)


def total_tokens(payload: Any) -> int | None:
    """The team's input and output tokens in a proxy usage sample, as the proxy's own budget counts
    them: without the final evaluation's."""
    if not isinstance(payload, dict):
        return None
    agents = payload.get('agents')
    if isinstance(agents, dict):
        if any(not isinstance(agent, dict) for agent in agents.values()):
            return None
        total = 0
        for name, agent in agents.items():
            if name == FINAL_EVALUATION:
                continue
            inp = _token_count(agent.get('input_tokens', 0))
            out = _token_count(agent.get('output_tokens', 0))
            if inp is None or out is None:
                return None
            total += inp + out
        return total
    return None


def query_proxy_usage(
    docker: Sequence[str],
    project: str,
    *,
    service: str = 'egress-proxy',
    timeout: float = DEFAULT_TOKEN_QUERY_S,
) -> dict[str, Any] | None:
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('AGENSH_TOKEN_QUERY_S must be positive')
    deadline = time.monotonic() + timeout
    docker_cmd = [str(part) for part in docker]
    project_name = project if project.startswith('agensh-') else f'agensh-{project}'
    try:
        code, text = _output(
            [
                *docker_cmd,
                'ps',
                '--format',
                '{{.Names}}',
                '--filter',
                f'label=com.docker.compose.project={project}',
                '--filter',
                f'label=com.docker.compose.service={service}',
            ],
            deadline,
        )
        proxy = next((name.strip() for name in text.splitlines() if name.strip()), '')
        if (code != 0 or not proxy) and project != project_name:
            code, text = _output(
                [
                    *docker_cmd,
                    'ps',
                    '--format',
                    '{{.Names}}',
                    '--filter',
                    f'name={project_name}-{service}',
                ],
                deadline,
            )
            proxy = next((name.strip() for name in text.splitlines() if name.strip()), '')
        if code != 0 or not proxy:
            return None
        remaining_s = max(1, math.ceil(max(0.0, deadline - time.monotonic())))
        fetch_script = (
            'import sys, urllib.request; '
            f'data = urllib.request.urlopen("http://127.0.0.1:4180/usage", timeout={remaining_s}).read({MAX_USAGE_BYTES + 1}); '
            f'sys.exit(2) if len(data) > {MAX_USAGE_BYTES} else sys.stdout.write(data.decode())'
        )
        code, text = _output([*docker_cmd, 'exec', proxy, 'python3', '-c', fetch_script], deadline)
        if code != 0:
            return None
        payload = json.loads(text)
        if not isinstance(payload, dict):
            return None
        return payload if time.monotonic() <= deadline else None
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        return None
