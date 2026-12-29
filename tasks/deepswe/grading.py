#!/usr/bin/env python3
"""What DeepSWE's runner does with Harbor: fetch the pinned task packages, and grade a frozen submission
with the benchmark's own verifier. Neither makes a model call.

It runs in the pinned Harbor environment beside this file (pyproject.toml, uv.lock), where runner.py
starts it:

    uv run --project tasks/deepswe python tasks/deepswe/grading.py download --suite <file> --tasks-dir <new directory>
    uv run --project tasks/deepswe python tasks/deepswe/grading.py grade --attempt <directory> --task-dir <task>

`download` resolves the suite's dataset at its pinned ref with Harbor's own package resolver, exports the
suite's tasks into the directory, and records what it got in <tasks-dir>/dataset-lock.json (the packages'
refs and every file's hash).

`grade` replays the attempt's one frozen patch (<attempt>/model.patch, submission.json) in the task's own
image and has Harbor run the task's official verifier on it, in the verifier's own container:
PatchReplayAgent stands where an agent would, applies the patch to /app at the base commit and checks that
the tree is the one the team had. The grade is <attempt>/evaluation.json; Harbor's own records are in
<attempt>/harbor/. A submission is graded once: a grading that ended in an error, or that a killed grader
left running, is put aside and repeated.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import fcntl
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harbor.agents.base import BaseAgent  # noqa: E402

from tasks.deepswe.submission import created_paths  # noqa: E402
from tasks.deepswe.task import NAME, Task, TaskError, find_tasks, task_hashes  # noqa: E402

HARBOR_VERSION = '0.24.0'
# `grade` exits with this when there was nothing to grade (0: graded; anything else: the grading failed).
NOT_GRADED = 3
# Variables of the launching shell that must not reach Harbor and the containers it starts: credentials and
# settings of other tools.
SCRUBBED = ('COMPOSE_', 'COPILOT_', 'ANTHROPIC_', 'OPENAI_', 'CODEX_', 'CLAUDE_', 'PI_', 'LLM_', 'UPSTREAM_',
            'AGENSH_', 'DEEPSWE_', 'VIRTUAL_ENV')


def now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds')


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_json(path: Path, value) -> None:
    temporary = path.with_name(path.name + '.partial')
    temporary.write_text(json.dumps(value, indent=2) + '\n')
    temporary.replace(path)


def fail(text: str) -> None:
    sys.exit(f'grading.py: {text}')


# ---- the patch, replayed for the verifier

class PatchReplayAgent(BaseAgent):
    """In the place of an agent in a Harbor trial: the team's frozen patch, applied to the task's /app."""

    def __init__(self, *args, submission_dir: str, **kwargs):
        super().__init__(*args, **kwargs)
        self.source = Path(submission_dir).resolve()
        self.submission = json.loads((self.source / 'submission.json').read_text())
        self.patch = self.source / 'model.patch'
        if sha256(self.patch.read_bytes()) != self.submission['patch_sha256']:
            raise ValueError('the submission\'s patch is not the one that was frozen')

    @staticmethod
    def name():
        return 'agensh-patch-replay'

    def version(self):
        return '0.2.0'

    async def setup(self, environment):
        pass

    async def run(self, instruction, environment, context):
        base, tree = self.submission['base_commit'], self.submission['tree_id']
        if not re.fullmatch(r'[0-9a-f]{40,64}', base) or not re.fullmatch(r'[0-9a-f]{40,64}', tree):
            raise ValueError('the submission names no commit and tree')
        await environment.upload_file(self.patch, '/tmp/agensh-model.patch')
        # Every path and name here is this command's; the team's files arrive through `git apply` alone.
        command = ('set -eu; cd /app; '
                   'git config --global --add safe.directory /app; '
                   f'test "$(git rev-parse HEAD)" = {shlex.quote(base)}; '
                   'test -z "$(git status --porcelain --untracked-files=no)"; ')
        if self.submission['patch_bytes']:
            # A path the submission creates may hold an untracked file the image left there (the tracked ones
            # are the base's, checked above): the submission's version takes its place.
            created = created_paths(self.patch.read_bytes())
            if created:
                listing = self.logs_dir / 'agensh-created-paths'
                listing.write_bytes(b'\0'.join(created) + b'\0')
                await environment.upload_file(listing, '/tmp/agensh-created-paths')
                command += 'xargs -0 -r rm -rf -- < /tmp/agensh-created-paths; '
            command += 'git -c core.hooksPath=/dev/null apply --index --binary /tmp/agensh-model.patch; '
        command += (f'test "$(git write-tree)" = {shlex.quote(tree)}; '
                    'if ! git diff --cached --quiet; then '
                    'git -c core.hooksPath=/dev/null -c user.name=Agensh -c user.email=agensh@deepswe.local '
                    "commit -qm 'Agensh frozen submission'; fi")
        result = await environment.exec(command, user='root')
        if result.return_code != 0:
            raise RuntimeError('the patch could not be replayed: ' + (result.stderr or result.stdout or ''))
        try:
            attempt = json.loads((self.source / 'attempt.json').read_text())
        except (OSError, ValueError):
            attempt = {}
        usage = attempt.get('usage') or {}
        context.n_input_tokens = usage.get('input_tokens')
        context.n_cache_tokens = usage.get('cached_input_tokens')
        context.n_output_tokens = usage.get('output_tokens')
        context.metadata = dict(source_attempt=str(self.source), workers=attempt.get('workers'),
                                submitted_commit=self.submission['head_commit'],
                                patch_sha256=self.submission['patch_sha256'],
                                inference='an Agensh team\'s own sessions, outside this trial')
        (self.logs_dir / 'agensh-submission.json').write_text(json.dumps(context.metadata, indent=2) + '\n')


# ---- grade

def clean_environment() -> dict[str, str]:
    return {key: value for key, value in os.environ.items() if not key.startswith(SCRUBBED)}


def evaluation_config(attempt: Path, task: Task, model: str) -> dict:
    """One Harbor trial of the task: the replay in the agent's place, then the task's own verifier."""
    return dict(job_name='evaluation', jobs_dir=str(attempt / 'harbor'), n_attempts=1, n_concurrent_trials=1,
                retry=dict(max_retries=0), environment=dict(type='docker'),
                agents=[dict(import_path='tasks.deepswe.grading:PatchReplayAgent', model_name=model,
                             override_timeout_sec=300, kwargs=dict(submission_dir=str(attempt)))],
                tasks=[dict(path=str(task.path))])


def parse_result(path: Path) -> dict:
    result = json.loads(path.read_text())
    rewards = (result.get('verifier_result') or {}).get('rewards') or {}
    reward = rewards.get('reward')
    if result.get('exception_info') or type(reward) not in (int, float) or reward not in (0, 1):
        return dict(status='error', reward=None, rewards=rewards, exception=result.get('exception_info'),
                    result_path=str(path))
    return dict(status='graded', reward=reward, rewards=rewards, result_path=str(path))


def image_identity(image: str) -> str | None:
    docker = shlex.split(os.environ.get('AGENSH_DOCKER') or 'docker')
    done = subprocess.run([*docker, 'image', 'inspect', '--format', '{{.Id}}', image], capture_output=True, text=True)
    return done.stdout.strip() or None if done.returncode == 0 else None


def grade(attempt: Path, task: Task, include_failed: bool = False) -> dict | None:
    """Grade the attempt's frozen submission once. None when there is nothing to grade: no submission, or an
    attempt that did not finish (what it had merged is kept and graded only with `include_failed`; it is
    never the attempt's result)."""
    if importlib.metadata.version('harbor') != HARBOR_VERSION:
        fail(f'grading needs harbor=={HARBOR_VERSION} (uv run --project {ROOT / "tasks/deepswe"} --frozen ...)')
    submission_file = attempt / 'submission.json'
    if not submission_file.is_file():
        return None
    try:
        record = json.loads((attempt / 'attempt.json').read_text())
    except (OSError, ValueError):
        record = {}
    if record.get('task') and record['task'] != task.name:
        fail(f'{attempt} is an attempt at {record["task"]}, not at {task.name}')
    state = record.get('state') or 'unknown'
    if state != 'exported' and not include_failed:
        return None
    submission = json.loads(submission_file.read_text())
    if sha256((attempt / 'model.patch').read_bytes()) != submission['patch_sha256']:
        fail(f'the submission in {attempt} changed after it was frozen')
    if submission['base_commit'] != task.base_commit:
        fail(f'the submission in {attempt} is against {submission["base_commit"]}, not the task\'s base commit')
    output = attempt / 'evaluation.json'
    with (attempt / 'evaluation.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if output.exists():
            previous = json.loads(output.read_text())
            if previous.get('patch_sha256') != submission['patch_sha256']:
                fail(f'the evaluation in {attempt} is of another submission')
            if previous.get('status') == 'graded':
                return previous
            stamp = time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())
            output.rename(attempt / f'evaluation.{previous.get("status", "unknown")}-{stamp}.json')
            if (attempt / 'harbor').exists():
                (attempt / 'harbor').rename(attempt / f'harbor.{stamp}')
        # Harbor runs the task by its image's name, which may mean another image than when the team ran on it.
        try:
            ran_on = json.loads((attempt / 'run.json').read_text()).get('task_image_id')
        except (OSError, ValueError):
            ran_on = None
        present = image_identity(task.image)
        if present is None:
            fail(f'the task\'s image {task.image} is not on this host')
        if ran_on and ran_on != present:
            fail(f'{task.image} is not the image the team ran on any more ({present[:19]}, then {ran_on[:19]})')
        model = str(record.get('model') or 'unknown')
        config = evaluation_config(attempt, task, model)
        from harbor.models.job.config import JobConfig
        JobConfig.model_validate(config)
        write_json(attempt / 'harbor-config.json', config)
        value = dict(status='running', started_at=now(), patch_sha256=submission['patch_sha256'],
                     attempt_state=state, task=task.name)
        write_json(output, value)
        try:
            # Harbor's Docker backend runs `docker` itself: its user needs Docker access.
            with (attempt / 'evaluation.log').open('w') as stream:
                process = subprocess.Popen([str(Path(sys.executable).parent / 'harbor'), 'run', '--config',
                                            str(attempt / 'harbor-config.json')],
                                           cwd=attempt, env=dict(clean_environment(), PYTHONPATH=str(ROOT)), stdout=stream,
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
        except Exception as error:
            value.update(status='error', reward=None, error_type=type(error).__name__, error=str(error)[:500])
        value['finished_at'] = now()
        write_json(output, value)
        return value


# ---- download

def read_suite(path: Path) -> dict:
    """The suite: one Harbor dataset at an immutable ref, and the exact names of its tasks to run."""
    import yaml
    value = yaml.safe_load(path.read_text())
    datasets = value.get('datasets', []) if isinstance(value, dict) else []
    if len(datasets) != 1:
        fail(f'{path}: a suite names one pinned Harbor dataset')
    dataset = datasets[0]
    if not NAME.fullmatch(dataset.get('name', '')):
        fail(f'{path}: the dataset is named org/dataset')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', dataset.get('ref', '')):
        fail(f'{path}: the dataset must have an immutable sha256 ref')
    names = dataset.get('task_names', [])
    if not names or len(names) != len(set(names)) or any(not NAME.fullmatch(str(name)) for name in names):
        fail(f'{path}: task_names lists distinct, exact org/task names, without wildcards')
    return dataset


def download(suite_file: Path, directory: Path) -> None:
    """Fetch the suite's tasks with Harbor's package resolver, and record what was fetched."""
    from harbor.models.job.config import DatasetConfig
    from harbor.tasks.client import TaskClient

    suite = read_suite(suite_file)
    if directory.exists():
        fail(f'{directory} exists: a tasks directory holds one suite\'s download, and is not written over')

    async def resolve():
        dataset = DatasetConfig.model_validate(suite)
        configs = await dataset.get_task_configs()
        directory.mkdir(parents=True)
        result = await TaskClient().download_tasks([item.get_task_id() for item in configs],
                                                   output_dir=directory, export=True)
        found = find_tasks(directory)
        missing = [name for name in suite['task_names'] if name not in found]
        if missing:
            fail(f'the dataset did not give {", ".join(missing)}')
        selected = [Task.load(found[name]) for name in suite['task_names']]
        write_json(directory / 'dataset-lock.json', dict(
            dataset=suite, tasks=[item.model_dump(mode='json') for item in configs],
            downloads=[item.model_dump(mode='json') for item in result.results],
            task_hashes={task.name: task_hashes(task.path) for task in selected}))
        return selected

    try:
        selected = asyncio.run(resolve())
    except TaskError as error:
        fail(str(error))
    for task in selected:
        print(f'{task.name}: {task.image}')
    print(f'{len(selected)} task(s) in {directory}; no model calls made')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='grading.py', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    downloading = commands.add_parser('download', help='fetch a suite\'s pinned tasks')
    downloading.add_argument('--suite', type=Path, required=True)
    downloading.add_argument('--tasks-dir', type=Path, required=True)
    grading = commands.add_parser('grade', help='grade an attempt\'s frozen submission')
    grading.add_argument('--attempt', type=Path, required=True, help='the attempt\'s directory')
    grading.add_argument('--task-dir', type=Path, required=True, help='the task\'s directory')
    grading.add_argument('--include-failed', action='store_true',
                         help='also grade what an attempt that failed had merged (never a result)')
    args = parser.parse_args(argv)
    if args.command == 'download':
        download(args.suite.resolve(), args.tasks_dir.expanduser().resolve())
        return 0
    try:
        task = Task.load(args.task_dir)
    except TaskError as error:
        fail(str(error))
    attempt = args.attempt.expanduser().resolve()
    value = grade(attempt, task, args.include_failed)
    if value is None:
        print(f'[deepswe] not graded: {attempt} holds no submission of an attempt that finished')
        return NOT_GRADED
    print(f'[deepswe] {value["status"]} {attempt} reward={value.get("reward")}', flush=True)
    return 0 if value['status'] == 'graded' else 1


if __name__ == '__main__':
    sys.exit(main())
