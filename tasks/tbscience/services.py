"""The services a task has beside its environment (<task>/environment/docker-compose.yaml), one set for a run's team.

Docker Compose starts them, as Harbor has it do, on the run's own network, where they have their names; the task's
`main` is not started, for the team's container is in its place. What the task grades of a service is copied out of it
once the team has ended:

    <attempt>/services/<service>/<path>     each record, a file or a directory, when it is there
    <attempt>/services.json                 every record the task names, with its hash or as absent
    <attempt>/services.log                  what the services printed
"""

from __future__ import annotations

import functools
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import time

from tasks.common import host
from tasks.tbscience.task import Task


def digest(place: Path) -> str | None:
    """The hash of a record: of a file's bytes, or of a directory's files and their names."""
    if place.is_file():
        return hashlib.sha256(place.read_bytes()).hexdigest()
    if not place.is_dir():
        return None
    files = sorted(path for path in place.rglob('*') if path.is_file())
    return hashlib.sha256(json.dumps([[str(path.relative_to(place)), digest(path)] for path in files]).encode()).hexdigest()


# How the team's container and this runner tell each other where a run is (team_entry.py has them too): the team has
# ended and its container waits, and the task's commands have been run in it.
TEAM_ENDED, COMMANDS_RUN = '/tmp/agensh-team-ended', '/tmp/agensh-commands-run'
# A worker of the team that made the first of them would be at work itself, and its processes carry this.
WORKER_TAG = 'AGENSH_WORKER_TAG'


class Services:
    """The services of one run. Compose's project has the run's name: host.remove_run removes them by it."""

    def __init__(self, task: Task, name: str):
        self.task, self.name, self.finished = task, name, not any(hook[0] == 'main' for hook in task.hooks)

    def compose(self, *arguments: str, **options) -> subprocess.CompletedProcess:
        """A command of Docker Compose on the task's file, with the run's network in the place of a new one."""
        with tempfile.NamedTemporaryFile('w', suffix='.json') as base:
            json.dump(dict(services=dict(main=dict(image=self.task.image)),
                           networks=dict(default=dict(external=True, name=self.name))), base)
            base.flush()
            return host.docker('compose', '-p', self.name, '--project-directory', str(self.task.compose.parent), '-f', base.name,
                               '-f', str(self.task.compose), *arguments, capture=True, **options)

    @functools.cached_property
    def described(self) -> dict:
        return json.loads(self.compose('config', '--format', 'json').stdout)['services']

    @property
    def names(self) -> list[str]:
        return sorted(set(self.described) - {'main'})

    @property
    def main(self) -> dict:
        return self.described['main']

    @property
    def container(self) -> str | None:
        """The container whose network the task's `main` shares, if it does."""
        mode = self.main.get('network_mode') or ''
        return f'{self.name}-{mode.removeprefix("service:")}-1' if mode.startswith('service:') else None

    @property
    def network(self) -> list[str]:
        """The `docker create` arguments that put the team where the task has its `main`: on the run's network by that
        name, or in the network of a service, whose ports are then on the team's own `localhost`."""
        return ['--network', f'container:{self.container}'] if self.container else ['--network', self.name, '--network-alias', 'main']

    def environment(self) -> dict[str, str]:
        """What the task's file sets in the environment of `main`."""
        return {key: value for key, value in (self.main.get('environment') or {}).items() if value is not None}

    def pull(self) -> None:
        if self.names:
            self.compose('pull', '--quiet', '--policy', 'missing', *self.names)

    def start(self) -> None:
        """All of them, each healthy; one that has only something to prepare has done it."""
        once = [name for name, how in (self.main.get('depends_on') or {}).items()
                if how.get('condition') == 'service_completed_successfully']
        steady = [name for name in self.names if name not in once]
        if steady:          # (without a name Compose starts all, `main` too)
            self.compose('up', '--detach', '--wait', '--wait-timeout', '600', *steady)
        for name in once:
            self.compose('up', '--detach', name)
            ended = host.docker('wait', f'{self.name}-{name}-1', capture=True, timeout=1200).stdout.strip()
            if ended != '0':
                host.die(f'the task\'s service {name} ended with status {ended}:\n' + self.compose('logs', '--tail', '20', name).stdout)

    def run_hooks(self, containers: dict[str, str]) -> None:
        """Run the commands that the task has run in these of its containers before it is graded."""
        for service, command, seconds in self.task.hooks:
            if service in containers:
                try:
                    done = host.docker('exec', '--user', 'root', '--env', 'HOME=/root', containers[service], 'sh', '-c', command,
                                       check=False, capture=True, apart=True, timeout=seconds + 60)
                except subprocess.TimeoutExpired:       # as Harbor does: the run is graded with what there is
                    host.log(f'the task\'s command in {service} was not done after {seconds + 60:.0f} seconds')
                    continue
                if done.returncode:
                    host.log(f'the task\'s command in {service} failed (exit {done.returncode}): {(done.stderr or done.stdout)[-300:]}')

    def finish(self) -> None:
        """Once the team has ended, and while what it left running in its container is still up, run the task's commands
        there. They are run from here, and the container's settings have only that there are some: they may hold what
        the grader alone is to know, and the team can read whatever is in its container."""
        team = f'{self.name}-team'
        # (By the team's own user: a container's root may not read another user's /proc/<pid>/environ.)
        if self.finished or host.docker('exec', team, 'sh', '-c', f'test -e {TEAM_ENDED} && ! grep -qsz "^{WORKER_TAG}=" '
                                        '/proc/[0-9]*/environ', check=False, capture=True).returncode:
            return
        self.finished = True
        try:
            self.run_hooks(dict(main=team))
        finally:
            host.docker('exec', team, 'touch', COMMANDS_RUN, check=False, capture=True)

    def save(self, out: Path) -> None:
        """Take the graded records. services.json is written when each was taken, or is known not to be there, and the
        task's commands were run before in the team's container: what the services have is else not what is graded."""
        finished = self.finished
        if not finished:            # the run was interrupted: its container is not to wait for the commands
            host.docker('exec', f'{self.name}-team', 'touch', COMMANDS_RUN, check=False, capture=True, apart=True)
        self.run_hooks({service: f'{self.name}-{service}-1' for service in self.names})
        printed = self.compose('logs', '--no-color', '--timestamps', check=False, apart=True)
        (out / 'services.log').write_text(printed.stdout or '')
        records = []
        for service, path in self.task.records:
            place = out / 'services' / service / path.lstrip('/')
            place.parent.mkdir(parents=True, exist_ok=True)
            for wait in (2, 10, 30, None):
                failed = host.copy_out(f'{self.name}-{service}-1:{path}', place.parent)
                if failed is None or 'Could not find the file' in failed or wait is None:
                    break
                time.sleep(wait)
            if failed and 'Could not find the file' not in failed:
                host.log(f'what {service} has at {path} could not be copied: {failed}')
                return
            records.append(dict(service=service, path=path, present=place.exists(), sha256=digest(place)))
        if finished:
            (out / 'services.json').write_text(json.dumps(records, indent=2) + '\n')
        else:
            host.log('the task\'s commands were not run in the team\'s container: the attempt is not graded')
