#!/usr/bin/env python3
"""What the Terminal-Bench runner does with Harbor: fetch the pinned tasks, and grade a frozen submission with
the task's own verifier. Neither makes a model call. It runs in DeepSWE's pinned Harbor environment:

    uv run --project tasks/deepswe python tasks/tbscience/grading.py download --suite <file> --tasks-dir <new directory>
    uv run --project tasks/deepswe python tasks/tbscience/grading.py grade --attempt <directory> --task-dir <task>

`grade` gives Harbor a copy of the task that names the images the runner built as prebuilt ones, and an agent that
makes no model call: it puts the submission's files at the paths the task names, in a fresh container of the task's
environment, and there too what the task's services had recorded, which are not started again. Harbor then collects
them and runs the task's verifier on them, as after any agent. The grade is
<attempt>/evaluation.json, Harbor's own records are in <attempt>/harbor/. A submission is graded once: a grading that
ended in an error, or that a killed grader left running, is put aside and repeated.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import shlex
import shutil
import subprocess
import sys
import tarfile
import time
import tomllib

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harbor.agents.base import BaseAgent  # noqa: E402
from harbor.agents.capabilities import AgentCapabilities  # noqa: E402
from harbor.verifier.verifier import Verifier  # noqa: E402
import toml  # noqa: E402

from tasks.deepswe import grading as deepswe  # noqa: E402
from tasks.deepswe.grading import NOT_GRADED, fail, now, parse_result, sha256, write_json  # noqa: E402
from tasks.tbscience.services import digest  # noqa: E402
from tasks.tbscience.task import PATCH, Task, TaskError  # noqa: E402


class ArtifactReplayAgent(BaseAgent):
    """In the place of an agent in a Harbor trial: the team's frozen outputs, put where the task expects them."""

    capabilities = AgentCapabilities(skills=True, mcp_servers=True)     # a task may bring them for its agent; this one has no use for them

    def __init__(self, *args, submission_dir: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.source = Path(submission_dir).resolve()
        self.submission = json.loads((self.source / 'submission.json').read_text())
        if sha256((self.source / 'artifacts.tar').read_bytes()) != self.submission['sha256']:
            raise ValueError('the submission is not the one that was frozen')
        records = self.source / 'services.json'
        self.records = json.loads(records.read_text()) if records.is_file() else []

    @staticmethod
    def name():
        return 'agensh-artifact-replay'

    def version(self):
        return '0.3.0'

    async def setup(self, environment):
        pass

    @staticmethod
    async def do(environment, command: str):
        result = await environment.exec(command, user='root')
        if result.return_code != 0:
            raise RuntimeError('the outputs could not be replayed: ' + (result.stderr or result.stdout or ''))

    async def run(self, instruction, environment, context):
        await environment.upload_file(self.source / 'artifacts.tar', '/tmp/agensh-artifacts.tar')
        # What the image has at an output's path is not the team's: an output that is not on main is absent. Of a whole
        # workspace it is what the task gave and main no longer has.
        absent = []
        for output in self.submission['outputs']:
            absent += [output['path']] if output['place'] != '.' else [f'{output["path"]}/{name}' for name in output['removed']]
        (self.logs_dir / 'absent').write_bytes(b''.join(os.fsencode(path) + b'\0' for path in absent))
        await environment.upload_file(self.logs_dir / 'absent', '/tmp/agensh-absent')
        await self.do(environment, 'set -eu; xargs -0 -r rm -rf -- < /tmp/agensh-absent; tar -xpf /tmp/agensh-artifacts.tar -C / '
                                   '--no-same-owner; rm -f /tmp/agensh-artifacts.tar /tmp/agensh-absent')
        if self.records:
            with tarfile.open(self.logs_dir / 'records.tar', 'w') as records:
                for record in self.records:
                    place = self.source / 'services' / record['service'] / record['path'].lstrip('/')
                    if digest(place) != record['sha256']:
                        raise ValueError(f'what {record["service"]} had at {record["path"]} is not what was taken from it')
                    if record['present']:
                        records.add(place, record['path'].lstrip('/'))
            await environment.upload_file(self.logs_dir / 'records.tar', '/tmp/agensh-records.tar')
            await self.do(environment, 'set -eu; rm -rf -- ' + ' '.join(shlex.quote(record['path']) for record in self.records)
                          + '; tar -xf /tmp/agensh-records.tar -C / --no-same-owner; rm -f /tmp/agensh-records.tar')
        context.metadata = dict(source_attempt=str(self.source), submitted_commit=self.submission['head_commit'],
                                inference='an Agensh team\'s own sessions, outside this trial')


class RootsLogs:
    """An environment whose verifier's log directory is root's while a command runs in it, and this host's user's after."""

    def __init__(self, environment):
        self._environment = environment

    def __getattr__(self, name):
        return getattr(self._environment, name)

    async def exec(self, *arguments, **options):
        await self._environment.exec('chown root:root /logs/verifier', user='root')
        try:
            return await self._environment.exec(*arguments, **options)
        finally:
            await self._environment.prepare_logs_for_host()


class RootVerifier(Verifier):
    """Harbor's verifier for a task whose tests, which are in its image, want the log directory to be root's: Harbor has
    it from the host, where it belongs to the user that grades."""

    def __init__(self, *args, environment, **kwargs):
        super().__init__(*args, environment=RootsLogs(environment), **{**kwargs, 'skip_tests_upload': True})


def grading_task(task: Task, directory: Path) -> Path:
    """The task as Harbor grades it: a copy, without its solution, that names the images built of it. What its services
    and the commands before the grading had left is replayed, so neither is in the copy, but for the command that makes
    the graded patch of the workspace."""
    target = directory / task.path.name
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(task.path, target, symlinks=True,
                    ignore=lambda folder, names: ['solution'] if Path(folder) == task.path else [])
    data = tomllib.loads((task.path / 'task.toml').read_text())
    data.setdefault('environment', {})['docker_image'] = task.image
    data['verifier'].setdefault('environment', {})['docker_image'] = task.image_name('verifier')
    data['artifacts'] = [{key: value for key, value in item.items() if key != 'service'} if isinstance(item, dict) else item
                         for item in data.get('artifacts', [])]
    data['verifier']['collect'] = [hook for hook in data['verifier'].get('collect', []) if PATCH.search(hook['command'])]
    # (Of one kind: a TOML list of names and tables is not written by every writer.)
    data['artifacts'] = [item if isinstance(item, dict) else dict(source=item) for item in data['artifacts']]
    (target / 'task.toml').write_text(toml.dumps(data))
    if tomllib.loads((target / 'task.toml').read_text()) != data:
        fail(f'{task.name}: its task.toml could not be written for the grading')
    if task.compose:
        (target / 'environment/docker-compose.yaml').write_text('services:\n  main:\n    entrypoint: ["env"]\n')
    return target


def grade(attempt: Path, task: Task, include_failed: bool = False) -> dict | None:
    """Grade the attempt's frozen submission once. None when there is nothing to grade: no submission, or an attempt
    that did not finish (graded only with `include_failed`, and never the attempt's result)."""
    record, submission = ({} if not (attempt / name).is_file() else json.loads((attempt / name).read_text())
                          for name in ('attempt.json', 'submission.json'))
    if not submission or (record.get('state') != 'exported' and not include_failed):
        return None
    if record.get('task') and record['task'] != task.name:
        fail(f'{attempt} is an attempt at {record["task"]}, not at {task.name}')
    output = attempt / 'evaluation.json'
    with (attempt / 'evaluation.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if output.exists():
            previous = json.loads(output.read_text())
            if previous.get('sha256') == submission['sha256'] and previous.get('status') == 'graded':
                return previous
            stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
            output.rename(attempt / f'evaluation.{previous.get("status", "unknown")}-{stamp}.json')
            if (attempt / 'harbor').exists():
                (attempt / 'harbor').rename(attempt / f'harbor.{stamp}')
        if task.records and not (attempt / 'services.json').is_file():
            fail(f'{attempt} does not have what the task\'s services had recorded')
        for image in (task.image, task.image_name('verifier')):
            if deepswe.image_identity(image) is None:
                fail(f'the task\'s image {image} is not on this host: build it (runner.py image)')
        config = dict(job_name='evaluation', jobs_dir=str(attempt / 'harbor'), n_attempts=1, n_concurrent_trials=1,
                      retry=dict(max_retries=0), environment=dict(type='docker'),
                      agents=[dict(import_path='tasks.tbscience.grading:ArtifactReplayAgent', model_name=str(record.get('model') or 'unknown'),
                                   override_timeout_sec=900, kwargs=dict(submission_dir=str(attempt)))],
                      tasks=[dict(path=str(grading_task(task, attempt / 'grading-task')))])
        if task.prebuilt.get('verifier'):
            config['verifier'] = dict(import_path='tasks.tbscience.grading:RootVerifier')
        write_json(attempt / 'harbor-config.json', config)
        value = dict(status='running', started_at=now(), sha256=submission['sha256'], task=task.name)
        write_json(output, value)
        try:
            with (attempt / 'evaluation.log').open('w') as stream:
                process = subprocess.Popen([str(Path(sys.executable).parent / 'harbor'), 'run', '--config', str(attempt / 'harbor-config.json')],
                                           cwd=attempt, env=dict(deepswe.clean_environment(), PYTHONPATH=str(ROOT)), stdout=stream,
                                           stderr=subprocess.STDOUT)
                try:
                    process.wait()
                except KeyboardInterrupt:
                    process.wait()      # Harbor has the interrupt too, and takes its containers down first
                    raise
                if process.returncode:
                    raise subprocess.CalledProcessError(process.returncode, 'harbor run')
            results = list((attempt / 'harbor/evaluation').glob('*/result.json'))
            if len(results) != 1:
                raise RuntimeError(f'{len(results)} Harbor trial results, where one is expected')
            value.update(parse_result(results[0]))
            # (Harbor goes on without an output that it could not copy.)
            records, manifest = attempt / 'services.json', results[0].parent / 'artifacts/manifest.json'
            given = {item['path'] for item in submission['outputs'] + (json.loads(records.read_text()) if records.is_file() else [])
                     if item['present']}
            copied = {str(PurePosixPath(item['source'])) for item in (json.loads(manifest.read_text()) if manifest.is_file() else [])
                      if item['status'] in ('ok', 'empty')}
            lost = sorted(given - {task.patches.get(path, path) for path in copied})
            if value['status'] == 'graded' and lost:
                raise RuntimeError(f'Harbor could not copy {", ".join(lost)} to the verifier')
        except Exception as error:
            value.update(status='error', reward=None, error_type=type(error).__name__, error=str(error)[:500])
        shutil.rmtree(attempt / 'grading-task', ignore_errors=True)
        value['finished_at'] = now()
        write_json(output, value)
        return value


def download(suite: Path, directory: Path) -> None:
    """DeepSWE's download, with this benchmark's tasks."""
    deepswe.Task = Task
    deepswe.download(suite, directory)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='grading.py', description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    downloading = commands.add_parser('download', help='fetch a suite\'s pinned tasks')
    downloading.add_argument('--suite', type=Path, required=True)
    downloading.add_argument('--tasks-dir', type=Path, required=True)
    grading = commands.add_parser('grade', help='grade an attempt\'s frozen submission')
    grading.add_argument('--attempt', type=Path, required=True)
    grading.add_argument('--task-dir', type=Path, required=True)
    grading.add_argument('--include-failed', action='store_true', help='also grade what an attempt that failed had merged')
    args = parser.parse_args(argv)
    if args.command == 'download':
        download(args.suite.resolve(), args.tasks_dir.expanduser().resolve())
        return 0
    try:
        value = grade(args.attempt.expanduser().resolve(), Task.load(args.task_dir), args.include_failed)
    except TaskError as error:
        fail(str(error))
    if value is None:
        print(f'[tbscience] not graded: {args.attempt} holds no submission of an attempt that finished')
        return NOT_GRADED
    print(f'[tbscience] {value["status"]} {args.attempt} reward={value.get("reward")}', flush=True)
    return 0 if value['status'] == 'graded' else 1


if __name__ == '__main__':
    sys.exit(main())
