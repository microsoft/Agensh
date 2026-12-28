"""In a benchmark's team image, whether the image's harness, at the release it has, takes what a worker's session
gives it (tasks/common/host.py runs this in a container without a network when the image is built):

    check_harness.py '{"harness": ..., "model": ..., "environment": {the pack's settings}, ...}'

A session is opened as a worker's is, and given no prompt: a release that does not know an option, or does not
speak the adapter's protocol, ends there. A setting that a release has no name for it would pass over without a
word: Codex refuses those itself when it is asked to, and otherwise the harness's files are searched for the names."""

from __future__ import annotations

import json
import mmap
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

APP = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(APP))
from skills.infra.acp import AcpClient, AcpError  # noqa: E402
from tasks.common import entry  # noqa: E402

# How long a harness that refuses what it was started with may take to end.
REFUSAL_SECONDS = 5


def settings_named(harness: str, config: Path) -> set[str]:
    """The names of what the session is given besides its arguments."""
    if harness == 'claude':
        settings = json.loads((config / 'claude-settings.json').read_text())
        return set(settings) | set(settings['env'])
    if harness == 'pi':
        given = ''.join((Path.home() / '.pi/agent' / name).read_text() for name in ('models.json', 'settings.json'))
        return set(re.findall(r'"([A-Za-z_]+)":', given)) - {'agensh'}
    if harness == 'codex':
        return set()    # it has refused those itself (main)
    sys.path[:0] = [str(APP / 'core/agent'), str(APP / 'core/agent/copilot')]
    from config import session_environment
    from harness_config import load_config
    return set(session_environment(load_config(overrides={'harness': harness}), config))


def missing(names: set[str], directories: list[Path]) -> set[str]:
    """Those of the names that no file of a program has."""
    for directory in directories:
        for path in directory.rglob('*'):
            if names and path.is_file() and not path.is_symlink() and path.stat().st_size:
                with path.open('rb') as file, mmap.mmap(file.fileno(), 0, access=mmap.ACCESS_READ) as text:
                    names = {name for name in names if text.find(name.encode()) < 0}
    return names


def main() -> str | None:
    given = json.loads(sys.argv[1])
    harness, model = given['harness'], given.get('model') or 'check'
    environment, _ = entry.harness_settings(dict(given, model=model, proxy='http://127.0.0.1:9'))
    os.environ.update({**environment, **given['environment'], 'AGENT_HARNESS': harness, 'LLM_MODEL': model})
    for name in entry.PI_OWN if harness == 'pi' else ():
        os.environ.pop(name, None)
    python = [sys.executable, '-E']
    with tempfile.TemporaryDirectory() as directory:
        config, work = Path(directory) / 'config', Path(directory) / 'work'
        config.mkdir()
        work.mkdir()
        os.environ['AGENT_CONFIG_DIR'] = str(config)
        (config / 'AGENTS.md').write_text('A worker\'s role.\n')
        (config / 'mcp.json').write_text('{"mcpServers": {}}')
        subprocess.run([*python, str(APP / 'core/agent' / harness / 'config.py'), '--config-dir', str(config),
                        '--mcp-config', str(config / 'mcp.json')], check=True)
        if harness == 'codex':
            strict = subprocess.run(['codex', 'app-server', '--strict-config', '--listen', 'stdio://',
                                     *json.loads((config / 'codex-args.json').read_text())],
                                    stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if strict.returncode:
                return strict.stderr.strip()
        client = AcpClient([*python, str(APP / 'core/agent' / harness / 'acp.py')], str(work),
                           stderr=config / 'stderr.log')
        try:
            client.start()
            with client.condition:
                if client.condition.wait_for(lambda: client.closed, REFUSAL_SECONDS):
                    raise AcpError('it ended')
        except AcpError as error:
            return f'no session opens: {error}\n{(config / "stderr.log").read_text(errors="replace").strip()[-1500:]}'
        finally:
            client.close()
        unknown = missing(settings_named(harness, config), [entry.HOME / 'harness', Path.home() / '.cache/copilot'])
        if unknown:
            return f'it does not know {", ".join(sorted(unknown))}'
    return None


if __name__ == '__main__':
    sys.exit(main())
