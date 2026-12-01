"""Read one usage sample within a shared discovery/fetch execution deadline."""

import json
import math
import os
import signal
import subprocess
import tempfile
import time

MAX_USAGE_BYTES = 16 * 1024 * 1024


def _stop(process):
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
        try:
            process.wait(timeout=.5)
            return
        except subprocess.TimeoutExpired:
            pass


def _output(command, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    # File-backed capture avoids communicate() reader threads: an inherited pipe
    # can otherwise keep Windows cleanup blocked after the query leader exits.
    with tempfile.TemporaryFile() as capture:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=capture,
                                   stderr=subprocess.DEVNULL, start_new_session=os.name == 'posix')
        try:
            process.wait(timeout=max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _stop(process)
            raise
        capture.seek(0)
        stdout = capture.read(MAX_USAGE_BYTES + 1)
        if len(stdout) > MAX_USAGE_BYTES:
            raise ValueError('usage response exceeds 16 MiB')
        return process.returncode, stdout.decode('utf-8')


def query_team_tokens(docker, profile, timeout=10):
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('AGENSH_TOKEN_QUERY_S must be positive')
    deadline = time.monotonic() + timeout
    try:
        code, text = _output([*docker, 'ps', '--format', '{{.Names}}',
                              '--filter', f'name=omcgitea-{profile}-egress-proxy'], deadline)
        proxy = next((name for name in text.splitlines() if name), '')
        if code != 0 or not proxy:
            return None
        code, text = _output([*docker, 'exec', proxy, 'python3', '-c',
                              'import sys, urllib.request; sys.stdout.write(urllib.request.urlopen('
                              '"http://127.0.0.1:4180/usage", timeout=10).read().decode())'], deadline)
        if code != 0:
            return None
        payload = json.loads(text)
        agents = payload.get('agents', {}) if isinstance(payload, dict) else None
        if not isinstance(agents, dict) or any(not isinstance(agent, dict) for agent in agents.values()):
            return None
        used = sum(agent.get('input_tokens', 0) + agent.get('output_tokens', 0) for agent in agents.values())
        return used if time.monotonic() <= deadline else None
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError):
        return None
