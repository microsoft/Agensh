#!/usr/bin/env python3
"""Run one Terminal-Bench or Terminal-Bench-Science task with a team, inside the task's team image (tasks/tbscience/docker/Dockerfile).

This is the image's entry point (tasks/common/entry.py says what every benchmark's does); what is this benchmark's is here:

    1. the team's repository, and every worker's checkout, start from what the image's build made of the task's
       working directory (docker/make_workspace.sh)
    2. the request is task_description.txt: the task's instruction, with where the graded outputs are in the repository
    3. the graded outputs on the team's `main` are frozen as /out/artifacts.tar and /out/submission.json, with the
       run's result, logs and worker archives in /out/team; `runner.py` copies /out to the host when the container ends
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

HOME = Path(os.environ.get('AGENSH_HOME') or '/opt/agensh')
sys.path.insert(0, str(HOME / 'app'))
from tasks.common import entry  # noqa: E402
from tasks.deepswe.team_entry import render  # noqa: E402
from tasks.common.entry import APP, OUT, log  # noqa: E402
from tasks.tbscience import submission  # noqa: E402

WORKSPACE = Path('/opt/tbscience/workspace')
PACK = APP / 'tasks/tbscience/skill_pack.py'
NAME = 'tbscience'
# As in services.py.
TEAM_ENDED, COMMANDS_RUN = Path('/tmp/agensh-team-ended'), Path('/tmp/agensh-commands-run')
OUTPUTS = """Graded outputs: at the end of the run the grader takes only these from `main`, puts each at the path the task
names, and runs the task's own tests on them in a separate{offline} container:
{outputs}"""
WHOLE = """Graded output: at the end of the run the grader takes the whole repository as `main` has it, puts it in the place of
`{workspace}`, and runs the task's own tests on it in a separate{offline} container."""
RECORDS = """Graded outcome: at the end of the run the grader takes what the task's service `{service}` has recorded
({paths} in it), and runs the task's own tests on that in a separate{offline} container."""
NOTHING = 'Nothing in the repository is graded in this task: it is there for what the team wants to share.'
SERVICES = """The task's services ({names}) are one set for the whole team: every session reaches the
same ones, and what one does there is done for all."""
PROGRAM = """The task's own program runs in this machine, as its image starts it, on the original files in `{workspace}`: it is the
live system that the task is about, one for the whole team. What the task has you change in it while it runs is
changed there (with `sudo`), and the same files belong on `main`, which is what is graded. The processes that a
session starts end with it, those of its `sudo` too, and so does its `$TMPDIR`: what is to stay up until the grading is
started with `sudo setsid --fork`, which takes it out of the session, from files that stay."""
NO_SUDO = 'The task gives its agent no root rights: there is no `sudo` here.'
NO_INTERNET = 'The task gives its agent no Internet access: there is none here.'


def graded(config: dict) -> str:
    """What the description says of the graded outputs, and of the task's services."""
    offline, said = '' if config.get('verifier_internet') else ', offline', []
    if [place for _, place in config['outputs']] == ['.']:
        said.append(WHOLE.format(workspace=config['workspace'], offline=offline))
    elif config['outputs']:
        said.append(OUTPUTS.format(offline=offline, outputs='\n'.join(
            f'- `{path}`: `{place}` in the repository' for path, place in config['outputs'])))
    for service in sorted({service for service, _ in config['records']}):
        paths = ' and '.join(f'`{path}`' for name, path in config['records'] if name == service)
        said.append(RECORDS.format(service=service, paths=paths, offline=offline))
    if not config['outputs']:
        said.append(NOTHING)
    if config['services']:
        said.append(SERVICES.format(names=', '.join(f'`{name}`' for name in config['services'])))
    if config['program']:
        said.append(PROGRAM.format(workspace=config['workspace']))
    if config['agent_user'] != 'root':
        said.append(NO_SUDO)
    if not config.get('internet', True):
        said.append(NO_INTERNET)
    return '\n'.join(said)


def as_root(command: list[str]) -> list[str]:
    """The command as the task's image has it run: by root, with the image's environment and nothing of the run's."""
    return ['sudo', '-n', '-E', 'env', '-u', 'AGENSH_PROXY_KEY', '-u', 'AGENSH_HOME', 'HOME=/root', f'PATH={os.environ["PATH"]}', *command]


def start_program(program: dict) -> None:
    """Start what the task's image runs beside its agent, and wait until the task's own check says that it is up."""
    with (OUT / 'program.log').open('w') as printed:
        subprocess.Popen(as_root(program['command']), cwd=program['directory'], stdin=subprocess.DEVNULL, stdout=printed,
                         stderr=subprocess.STDOUT, start_new_session=True)
    deadline = time.monotonic() + 300
    while program['check'] and subprocess.run(as_root(program['check']), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
        if time.monotonic() > deadline:
            raise SystemExit(f'the task\'s own program did not come up: see {OUT}/program.log')
        time.sleep(1)
    log(f'the task\'s own program is up: {" ".join(program["command"])}')


def add_tool_servers(servers: list[dict], harness: str) -> None:
    """The task's MCP servers, as the user's own in the harness's configuration: every session has them."""
    if harness != 'copilot':
        raise SystemExit(f'the task gives its agent tool servers of its own, which are only configured for Copilot here, not for {harness}')
    path = Path.home() / '.copilot/mcp-config.json'
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(json.dumps(dict(mcpServers={server['name']: dict(type={'streamable-http': 'http'}.get(server['transport'], server['transport']),
                                                                     url=server['url'], tools=['*']) for server in servers}), indent=2))


def main() -> int:
    config = entry.load_config()
    task, seconds = config['task'], float(config['seconds'])
    log(f'{task}: {config["workers"]} {config["harness"]} worker(s) for {seconds / 60:g} min, through {config["proxy"]}')
    if config['program']:
        start_program(config['program'])
    if config['tool_servers']:
        add_tool_servers(config['tool_servers'], config['harness'])
    seed = Path.home() / 'seed'
    shutil.rmtree(seed, ignore_errors=True)
    subprocess.run(['git', 'clone', '--quiet', '--no-hardlinks', str(WORKSPACE), str(seed)], check=True)
    base = subprocess.run(['git', '-C', str(seed), 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True).stdout.strip()
    request = Path.home() / 'request.md'
    request.write_text(render((APP / 'tasks/tbscience/task_description.txt').read_text(), dict(
        BENCHMARK='Terminal-Bench-Science' if task.startswith('terminal-bench-science/') else 'Terminal-Bench',
        TASK=task, WORKSPACE=config['workspace'], BUDGET=config['budget'], INSTRUCTION=config['instruction'].strip('\n'), GRADED=graded(config))))
    # A package that a worker installs for itself is not every worker's, and what the image has Python find in the
    # workspace is found in the worker's own.
    environment = {'PYTHONUSERBASE': '{workspace}.python', **config['worker_env']}
    code, run_dir = entry.run_team(config, name=NAME, request=request, repository=seed, pack=PACK, hours=seconds / 3600,
                                   extra=('--workspace-from', str(WORKSPACE), *[
                                       item for key, value in environment.items() for item in ('--worker-env', f'{key}={value}')]))
    # Frozen before the run's records are kept: they are many and large, and none of them is worth the result.
    commit, record, failure = entry.delivered(run_dir), None, None
    try:
        if commit is None:
            raise submission.NotFrozen('the run delivered no commit of the team\'s main')
        record = submission.freeze(seed, base, commit, config['outputs'], OUT)
    except (submission.NotFrozen, OSError, ValueError) as error:
        failure = error
    # The commands that the task has run in its agent's container before anything is graded are the host's to run, while
    # the task's program is still up.
    if config['commands_seconds']:
        TEAM_ENDED.touch()
        deadline = time.monotonic() + config['commands_seconds'] + 60
        while not COMMANDS_RUN.exists():
            if time.monotonic() > deadline:
                log('the task\'s commands were not run in this container')
                break
            time.sleep(1)
    entry.keep(run_dir, OUT / 'team', NAME)
    if record is None:
        log(f'EXPORT FAILED: {failure}')
        (OUT / 'EXPORT_FAILED').write_text(f'{failure}\n')
        return 1
    absent = [output['path'] for output in record['outputs'] if not output['present']]
    log(f'submission: main at {record["head_commit"][:12]}, {record["bytes"]} bytes' + (f'; not on main: {", ".join(absent)}' if absent else ''))
    return 0 if code == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
