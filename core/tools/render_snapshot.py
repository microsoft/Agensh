#!/usr/bin/env python3
# Render prompts, profiles and Compose files for a checkout into a directory tree.
# Compare trees from two revisions to see exactly what a change does to them.

from __future__ import annotations

import argparse
import concurrent.futures
import functools
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

# Fixed inputs keep snapshots deterministic; none of these values are credentials.
TASK = 'jgm__pandoc.5caad90'
PROFILE = 'pbench-single-node-pandoc'
HOURS = 6
DEFAULT_WORKERS = range(1, 17)
# Exact releases avoid resolving `latest` from the npm registry.
DEFAULT_HARNESS_VERSIONS = {'copilot': '1.0.70', 'pi': '1.4.0', 'codex': '0.164.0',
                            'claude': '2.1.312'}
FIXED_PASSWORDS = {
    'GITEA_ADMIN_PASSWORD': 'FixtureGiteaAdmin000000',
    'MYSQL_ROOT_PASSWORD': 'FixtureMysqlRoot0000000000',
    'MYSQL_PASSWORD': 'FixtureMysqlUser0000000000',
    'SECRET_SERVICE_INTERNAL_AUTH': 'FixtureSecretAuth000000000',
    'MATTERMOST_ADMIN_PASSWORD': 'FixtureMattermost000000',
}
FIXTURE_ENV = {
    'LLM_UPSTREAM': 'https://gateway.invalid',
    'LLM_UPSTREAM_TOKEN': 'fixture-upstream-credential',
}
# Values the runner obtains from Mattermost at launch time.
MM_TEAM_ID = 'fixture-team-id'
TASK_CHANNEL_ID = 'fixture-channel-id'
REPO = 'main'
# The stacks of the Harbor benchmarks are rendered by their runners; their generated base is
# recorded for these team sizes.
RUNNER_WORKERS = (1, 2)
# The team's prompts a snapshot renders (each where the revision has it), and how a revision whose skills carry
# their own texts is asked for them: ProgramBench's skill pack, each as it renders it with the task's parts in.
SKILL_PROMPTS = ('agents', 'kickoff', 'idle', 'idle_delivery', 'deadline_45m', 'deadline_15m', 'deadline_5m',
                 'publish_nudge', 'silence_notice')
SKILL_TEXTS = """
import json, sys
from skills.infra.config import load_config_file
cfg = load_config_file('tasks/programbench/skill_pack.py')
print(json.dumps({name: cfg.render_prompt(name, {}, partial=True)
                  for name in json.loads(sys.argv[1]) if cfg.has_prompt(name)}))
"""


def run(command, *, env=None, cwd=None, stdin=None):
    result = subprocess.run(command, env=env, cwd=cwd, input=stdin, text=True,
                            capture_output=True)
    if result.returncode != 0:
        raise SystemExit(f'render_snapshot: {command[0]} failed ({result.returncode}):\n'
                         f'{result.stderr.strip()}')
    return result.stdout


def clean_env(home, **extra):
    env = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home), 'LANG': 'C.UTF-8',
           'PYTHONDONTWRITEBYTECODE': '1'}
    env.update(extra)
    return env


def envsubst(text, variables, names=None):
    # names=None mirrors unrestricted envsubst; a string mirrors the SHELL-FORMAT argument.
    command = ['envsubst'] if names is None else ['envsubst', names]
    return run(command, env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), **variables},
               stdin=text)


def mcp_tool_prefixes(harness):
    # This checkout's rule for how a harness names MCP tools (${MCP_BOARD}, ...), for either revision's prompts.
    spec = importlib.util.spec_from_file_location(
        'render_snapshot_harness_config', Path(__file__).resolve().parents[1] / 'agent/harness_config.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.mcp_tool_prefixes(harness)


def render_prompt(path, **variables):
    # Same restriction as render_prompt() in tasks/programbench/scripts/pbench_run.sh. The runner captures
    # the result with $(...), which drops trailing newlines.
    names = ''.join('${%s}' % name for name in variables)
    text = envsubst(path.read_text(), {k: str(v) for k, v in variables.items()}, names)
    return text.rstrip('\n')


def worker_counts(value):
    # Accept comma-separated counts and inclusive ranges, e.g. "1-4,8,16".
    counts = set()
    for part in value.split(','):
        low, _, high = part.strip().partition('-')
        try:
            low, high = int(low), int(high or low)
        except ValueError:
            raise argparse.ArgumentTypeError(f'invalid worker count list: {value!r}')
        if not 1 <= low <= high:
            raise argparse.ArgumentTypeError(f'invalid worker count range: {part!r}')
        counts.update(range(low, high + 1))
    return sorted(counts)


def harness_version(value):
    name, sep, version = value.partition('=')
    if not sep or name not in DEFAULT_HARNESS_VERSIONS or not version:
        raise argparse.ArgumentTypeError(
            f'expected HARNESS=VERSION with HARNESS in {", ".join(DEFAULT_HARNESS_VERSIONS)}')
    return name, version


class Snapshot:
    def __init__(self, root: Path, out: Path, harnesses, versions, workers, jobs):
        self.root = root.resolve()
        self.out = out
        self.harnesses = harnesses
        self.versions = versions
        self.workers = workers
        self.jobs = jobs
        self.scratch = Path(tempfile.mkdtemp(prefix='render-snapshot-'))
        # A revision from before the benchmark profiles (tasks/<benchmark>/compose_profile.py) made
        # its stack from a generated base and an overlay, and had a standalone single-agent
        # baseline. It is rendered the way it rendered itself, so it can be the base of a comparison.
        self.legacy = not (self.root / 'tasks/programbench/compose_profile.py').is_file()

    def normalize(self, text):
        text = text.replace(str(self.scratch), '<SCRATCH>')
        return text.replace(str(self.root), '<ROOT>')

    def write(self, relative, text):
        path = self.out / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.normalize(text))

    def fixtures(self):
        # Recording the inputs makes a diff caused by changed options self-explanatory.
        self.write('fixtures.json', json.dumps({
            'task': TASK, 'profile': PROFILE, 'hours': HOURS, 'workers': self.workers,
            'harness_versions': {name: self.versions[name] for name in self.harnesses},
        }, indent=2) + '\n')

    def _resolve(self, *candidates):
        for rel in candidates:
            path = self.root / rel
            if path.exists():
                return path
        return self.root / candidates[0]

    def _prompts_dir(self):
        # The prompts every task shared, in a revision from before the skills carried their own texts (in
        # an early one: prompts/).
        shared = self.root / 'skills/prompts'
        return shared if shared.is_dir() else (self.root / 'prompts')

    def _prompt_file(self, name):
        # ProgramBench's own prompts, then the ones every task shared. Before the tasks had theirs,
        # ProgramBench's were a directory of the shared ones.
        prompts = self._prompts_dir()
        for candidate in (self.root / 'tasks/programbench/prompts' / name, prompts / 'programbench' / name, prompts / name):
            if candidate.is_file():
                return candidate
        return prompts / name

    @functools.cached_property
    def skill_texts(self):
        """In a revision whose skills carry their own texts (skills/library/), every prompt of SKILL_PROMPTS that
        ProgramBench's skill pack has, as it renders it (the task's parts in it), asked of the revision once;
        None in an older revision, whose prompts are files. A pack that cannot render them stops the snapshot."""
        if not (self.root / 'skills/library/worker.py').is_file():
            return None
        done = subprocess.run([sys.executable, '-c', SKILL_TEXTS, json.dumps(SKILL_PROMPTS)], cwd=self.root,
                              capture_output=True, text=True, env=clean_env(self.scratch, PYTHONPATH=str(self.root)))
        if done.returncode != 0:
            raise SystemExit(f'render_snapshot: the skill pack of {self.root} cannot render its prompts:\n{done.stderr}')
        return json.loads(done.stdout)

    def _template(self, name):
        """A prompt's text: the skill pack's in a revision whose skills carry their own texts, else its file;
        None when it has no such prompt."""
        if self.skill_texts is not None:
            return self.skill_texts.get(name)
        path = self._prompt_file(f'{name}.txt')
        return path.read_text() if path.is_file() else None

    def _render(self, name, text=None, **variables):
        """As render_prompt(), of the text given or found: restricted to the names given, without the newlines at
        its end."""
        text = self._template(name) if text is None else text
        if text is None:
            raise SystemExit(f'render_snapshot: {self.root} has no prompt {name!r}')
        names = ''.join('${%s}' % key for key in variables)
        return envsubst(text, {k: str(v) for k, v in variables.items()}, names).rstrip('\n')

    def prompts(self):
        brief = render_prompt(self._prompt_file('task_brief.txt'), TASK=TASK, REPO=REPO,
                              MM_TEAM_ID=MM_TEAM_ID, TASK_CHANNEL_ID=TASK_CHANNEL_ID)
        self.write('team/task_brief.txt', brief)
        self.write('team/task_issue.json', json.dumps(
            {'title': f'[pbench] {TASK}', 'body': brief}, indent=2) + '\n')
        self.write('team/kickoff.txt', self._render('kickoff', TASK_BRIEF=brief))
        for name in SKILL_PROMPTS[2:]:
            text = self._template(name)
            if text is not None:
                variables = {}
                reminder = re.fullmatch(r'deadline_(\d+)m', name)
                if reminder and '${MINUTES}' in text:
                    # The deadline skill states the time left; these are its default settings.
                    variables = dict(MINUTES=reminder[1])
                if '${MCP_' not in text:
                    self.write(f'team/{name}.txt', self._render(name, text, **variables))
                    continue
                # It names MCP tools as the harness does: one rendering per harness.
                for harness in self.harnesses:
                    self.write(f'team/{name}.{harness}.txt',
                               self._render(name, text, **variables, **mcp_tool_prefixes(harness)))

    def worker_files(self, org, workers, harness):
        variables = {
            'AGENT_NAME': f'{org}-worker1',
            'GITEA_ORG': org,
            'GITEA_HOST': 'http://gitea:3000',
            'GITEA_TOKEN': '<GITEA_TOKEN>',
            'MATTERMOST_HOST': 'http://mattermost:8065',
            'MATTERMOST_TOKEN': '<MATTERMOST_TOKEN>',
            'BOARD_SERVICE_URL': 'http://board-service:8660',
            'BOARD_IDS': 'pbench-top',
            'MCP_TOOL_TIMEOUT_MS': '180000',
            'AGENT_NODE': '/opt/agentrt/bin/node',
            **mcp_tool_prefixes(harness),
        }
        if self.legacy:
            # $(cat) drops the brief's trailing newlines before it is exported.
            variables |= {'PBENCH_WORKERS': str(workers),
                          'PBENCH_BRIEF': self._prompt_file('pbench_brief.txt').read_text().rstrip('\n')}
            role = envsubst(self._prompt_file('agents.txt').read_text(), variables)
        else:
            # Mirror core/agent/entrypoint.sh: the role as the run's skills write it (in a revision whose
            # skills carry their own texts; before, the role prompt and the task's fragments of it), then
            # the run's skill briefs (none here: the runner writes them at launch), then the worker's and
            # the team's variables and the benchmark brief. The bridge fills in the Mattermost IDs for
            # each session (worker_session.py).
            profile = self.benchmark_profile('programbench')
            variables |= {'TEAM_WORKERS': str(workers), 'TASK_CHANNEL_NAME': profile['channel'], 'SKILL_BRIEFS': '',
                          'BENCHMARK_BRIEF': self._prompt_file('benchmark_brief.txt').read_text().rstrip('\n')}
            role = self.skill_texts['agents'] if self.skill_texts is not None else None
            if role is None:
                role = self._prompt_file('agents.txt').read_text()
                fragments = {f'ROLE_{path.stem.upper()}': path.read_text().rstrip('\n')
                             for path in sorted((self.root / 'tasks/programbench/prompts/role').glob('*.txt'))}
                if fragments:
                    # role/<name>.txt fills ${ROLE_<NAME>}.
                    role = envsubst(role, fragments, ' '.join('${%s}' % name for name in fragments))
            role = envsubst(role, variables, '${SKILL_BRIEFS}')
            role = envsubst(role, variables,
                            '${AGENT_NAME} ${TEAM_WORKERS} ${GITEA_ORG} ${TASK_CHANNEL_NAME} ${MCP_BOARD} ${MCP_GITEA} '
                            '${MCP_MATTERMOST} ${BENCHMARK_BRIEF}')
            role = role.replace('${MM_TEAM_ID}', MM_TEAM_ID).replace('${TASK_CHANNEL_ID}', TASK_CHANNEL_ID)
        self.write(f'worker/{harness}/w{workers:02d}/AGENTS.md', role)
        mcp = json.loads(envsubst(self._resolve('core/agent/config/mcp.json.tmpl', 'agent/config/mcp.json.tmpl').read_text(), variables))
        for server in mcp.get('mcpServers', {}).values():
            if 'timeout' in server:
                server['timeout'] = int(server['timeout'])
        self.write(f'worker/{harness}/w{workers:02d}/mcp.json', json.dumps(mcp, indent=2) + '\n')

    def benchmark_profile(self, benchmark):
        spec = importlib.util.spec_from_file_location(
            f'render_snapshot_profile_{benchmark}', self.root / f'tasks/{benchmark}/compose_profile.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.PROFILE

    def single_agent(self):
        # Only a legacy revision has the standalone baseline; one agent is now a team of one.
        prompts = self._prompts_dir() / 'single-agent'
        rendered = {}
        for name in ('brief', 'rules', 'resume'):
            text = (prompts / f'{name}.txt').read_text()
            text = text.replace('${TASK}', TASK).replace('${HOURS}', str(HOURS))
            rendered[name] = text.rstrip('\n') if name == 'resume' else text
        spec = importlib.util.spec_from_file_location('acp_driver', self._resolve('core/scripts/acp_driver.py', 'scripts/acp_driver.py'))
        driver = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(driver)
        self.write('single-agent/initial.txt',
                   driver.build_initial_prompt(rendered['brief'], rendered['rules']))
        self.write('single-agent/resume.txt', driver._resume_text(rendered['resume'], 0, 600))
        self.write('single-agent/resume_after_watchdog.txt',
                   driver._resume_text(rendered['resume'], 600, 600))
        self.write('single-agent/resume_near_deadline.txt',
                   driver._deadline_text(rendered['resume'], 60))

    def profile(self, harness, workers, directory):
        # Pre-seeded passwords are preserved by the generator, keeping output stable.
        env_file = directory / f'.env.{PROFILE}'
        env_file.write_text(''.join(f'{k}={v}\n' for k, v in FIXED_PASSWORDS.items()))
        env = clean_env(directory, ENV_DIR=str(directory), TASKS=TASK, WORKERS=str(workers),
                        **FIXTURE_ENV)
        run(['bash', str(self._resolve('tasks/programbench/scripts/pbench_gen_env.sh', 'scripts/pbench_gen_env.sh')),
             '--agent-harness', harness, '--harness-version', self.versions[harness]],
            env=env, cwd=self.root)
        text = env_file.read_text()
        values = dict(line.split('=', 1) for line in text.splitlines() if '=' in line)
        return env_file, values, re.sub(r'^(UPSTREAM_AUTH_TOKEN)=.*$', r'\1=<REDACTED>',
                                        text, flags=re.M)

    def compose(self, harness, workers, directory, env_file, values):
        generator = self._resolve('core/tools/gen_compose_prod.py', 'tools/gen_compose_prod.py')
        docker_dir = self._resolve('core/docker', 'docker')
        project = ['--project-name', f'agensh-{PROFILE}', '--env-file', str(env_file)]
        if self.legacy:
            # The profile's version is exported so the generator never resolves `latest` from npm.
            env = clean_env(directory, PBENCH_WORKERS_PER_TEAM=values['PBENCH_WORKERS_PER_TEAM'],
                            AGENT_HARNESS=values['AGENT_HARNESS'],
                            HARNESS_VERSION=values['HARNESS_VERSION'])
            base = run([sys.executable, str(generator)], env=env, cwd=self.root)
            # Compose resolves relative paths against the first file's directory.
            pbench_overlay = self._resolve('tasks/programbench/docker/docker_compose.pbench.yml', 'docker/docker_compose.pbench.yml')
            staged = docker_dir / f'_gen_prod.render-snapshot-{os.getpid()}-{harness}-{workers}.yml'
            staged.write_text(base)
            try:
                resolved = run(['docker', 'compose', '-f', str(staged), '-f', str(pbench_overlay), *project,
                                '--profile', PROFILE, 'config'], env=clean_env(directory))
            finally:
                staged.unlink()
        else:
            # Mirror `make -C tasks/programbench/scripts render` and its COMPOSE: the stack is rendered from
            # the profile alone and resolved against core/docker.
            stack = directory / 'stack.yml'
            run([sys.executable, str(generator), '--benchmark', 'programbench', '--env-file', str(env_file),
                 '--output', str(stack)], env=clean_env(directory), cwd=self.root)
            base = stack.read_text()
            resolved = run(['docker', 'compose', '--project-directory', str(docker_dir), '-f', str(stack),
                            *project, 'config'], env=clean_env(directory))
        return base, re.sub(r'(UPSTREAM_AUTH_TOKEN: ).*', r'\1<REDACTED>', resolved)

    def team(self, harness, workers):
        directory = self.scratch / f'{harness}-w{workers}'
        directory.mkdir()
        env_file, values, profile = self.profile(harness, workers, directory)
        base, resolved = self.compose(harness, workers, directory, env_file, values)
        prefix = f'compose/{harness}/w{workers:02d}'
        self.write(f'{prefix}/profile.env', profile)
        self.write(f'{prefix}/gen_prod.yml', base)
        self.write(f'{prefix}/resolved.yml', resolved)
        return values['ORG_NAME']

    def runner_stacks(self):
        generator = self.root / 'core/tools/gen_compose_prod.py'
        # The benchmarks this revision has besides ProgramBench, whose stacks are rendered in full.
        benchmarks = sorted(path.parent.name for path in (self.root / 'tasks').glob('*/compose_profile.py')
                            if path.parent.name != 'programbench')
        for benchmark in benchmarks:
            for workers in RUNNER_WORKERS:
                # A fixed release, as for ProgramBench's stacks: no registry lookup.
                self.write(f'stacks/{benchmark}/w{workers:02d}.yml', run(
                    [sys.executable, str(generator), '--benchmark', benchmark, '--workers', str(workers)],
                    env=clean_env(self.scratch, AGENT_HARNESS='copilot', HARNESS_VERSION=DEFAULT_HARNESS_VERSIONS['copilot']),
                    cwd=self.root))

    def build(self):
        if self.out.exists():
            shutil.rmtree(self.out)
        self.out.mkdir(parents=True)
        try:
            self.fixtures()
            self.prompts()
            if self.legacy:
                self.single_agent()
            else:
                self.runner_stacks()
            # Rendering is subprocess-bound, so threads overlap the generators and Compose.
            with concurrent.futures.ThreadPoolExecutor(self.jobs) as pool:
                jobs = [pool.submit(self.team, harness, workers)
                        for harness in self.harnesses for workers in self.workers]
                orgs = {job.result() for job in jobs}
            (org,) = orgs
            for harness in self.harnesses:
                for workers in self.workers:
                    self.worker_files(org, workers, harness)
        finally:
            shutil.rmtree(self.scratch, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(
        description='Render prompts, profiles and Compose files with fixed fixtures.')
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[2],
                        help='checkout to render (default: this checkout)')
    parser.add_argument('--out', type=Path, required=True, help='output directory (replaced)')
    parser.add_argument('--harness', action='append', choices=sorted(DEFAULT_HARNESS_VERSIONS),
                        help='harness to render (repeatable; default: all)')
    parser.add_argument('--harness-version', action='append', type=harness_version, default=[],
                        metavar='HARNESS=VERSION',
                        help='override a harness release (repeatable; defaults: '
                             + ', '.join(f'{k}={v}' for k, v in DEFAULT_HARNESS_VERSIONS.items())
                             + ')')
    parser.add_argument('--workers', type=worker_counts, default=list(DEFAULT_WORKERS),
                        help='worker counts, e.g. "1-4,8,16" (default: 1-16)')
    parser.add_argument('--jobs', type=int, default=os.cpu_count() or 4,
                        help='parallel renders (default: CPU count)')
    args = parser.parse_args()
    for tool in ('envsubst', 'docker'):
        if shutil.which(tool) is None:
            raise SystemExit(f'render_snapshot: {tool} is required')
    versions = dict(DEFAULT_HARNESS_VERSIONS, **dict(args.harness_version))
    Snapshot(args.root, args.out, args.harness or list(DEFAULT_HARNESS_VERSIONS), versions,
             args.workers, max(1, args.jobs)).build()


if __name__ == '__main__':
    main()
