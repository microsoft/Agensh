"""One run of a task, from its start to its result (`agensh start` starts this as a process of its own, which
outlives the command that started it).

    start    the long-running Gitea (left running afterwards), a new Mattermost, the task's organization and
             repository and the run's accounts, the shared context board on the task's database, the identity
             service and the run's skills; then the workers, a stagger apart, each with the request as its
             kickoff
    watch    a worker slot whose account was retired without a replacement is closed, and so is one whose
             bridge can serve no further session; what stopped without being asked to is started again.
             Workers are added and removed as the user asks for it (changes.py). The
             run lasts until every worker slot is closed (each worker retired with nothing left to do, or
             was terminated), the workers that are left are idle and nothing is under way that could wake
             one, its time limit passes, one of its skills ends it (a token budget that is spent), it is
             asked to stop, or it is taken to be stuck: nothing has happened in it for too long, or for as
             long no worker has got anything done while prompts fail. A team that has finished waits for
             the skills that have something to do then (the testers' last suite), for a bounded time
    end      the workers that are left are stopped and their accounts retired, the result is collected
             (results.py) and delivered, and everything of the run but Gitea is stopped; its copies of the
             Gitea administrator's token are removed

Where the run is, is in <run>/status.json; what this process says, in <run>/logs/supervisor.log; and that it is
alive, in <run>/supervisor.beat (for a command in another container or sandbox, which cannot see this process).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import stat
import sys
import threading
import time
import traceback

from . import bootstrap, results
from .changes import Changes
from .gitea import Gitea
from .mattermost import ADMIN_USER as CHAT_ADMIN, Mattermost
from .model_route import ModelRoute, find as find_provider
from .paths import CORE, ROOT, Install
from .run import BEAT_SECONDS, BOARD, DONE, ENDED, FAILED, FINISHING, RUNNING, STARTING, STOPPED, Run
from .team import (CATCHUP_SECONDS, LARGE_TEAM_SETUP_SECONDS, RESTART_DELAYS, RESTART_LIMIT, SETTLED_SECONDS,
                   STARTING_WORKERS, Slot, Team, close_accounts)
from .util import (OWN_PYTHON, RUN_TAG, Failure, boot_id, git_problem, kill_tagged, load_module, log,
                   no_proxy_for_this_host, now_ms, pid_namespace, private_dir, read_json, write_json)

TICK = 1.0
# How long what the loop writes may fail (a disk that is full) before the run ends for it.
DISK_SECONDS = 600.0
# The wall clock ahead of the time that passed by more than this, between two looks at the run: the system was
# suspended (a laptop's lid), or its clock was set.
CLOCK_JUMP = 30.0
# A sub-agent of which no end was said, and whose worker has shown no sign of life for this long, is gone.
LOST_AGENT_SECONDS = 4 * 3600
# How long nothing has happened, with every worker that is left between turns, when whoever launched the team is told
# (`agensh wait`); how long it is when a worker has a command running in the background, which it may be waiting for; and how
# long after one was last seen running: its harness then has the worker go on, which is seen once the model answers.
IDLE_TOLD, IDLE_TOLD_JOB, IDLE_TOLD_JOB_DONE = 5.0, 600.0, 60.0
# The workers that are left are asked as well, once a waiting `agensh wait` has had the time to see that the team stands still
# (ASK_AFTER: it looks every two seconds), and then after a longer wait each time, from ASK_AGAIN to ASK_AGAIN_MOST. A team
# that has not been asked for twice the longest is asked as if for the first time.
ASK_AFTER, ASK_AGAIN, ASK_AGAIN_MOST = 5.0, 10.0, 600.0
# A team that goes on for longer than this after it stood still does more than answer: how long it stands still counts anew.
ANSWERED = 300.0
# How long the turns of a worker have ended in errors when whoever launched the team is told, and how long after that it is
# told of the same worker again, when it has gone on meanwhile and is stopped anew.
FAILING_TOLD, FAILING_AGAIN = 5.0, 600.0
ASK_IDLE = '''\
This is from the team's launcher, not from the user. Every worker that is left has ended its turn without calling `retire`,
and nothing has happened since: nobody is at work. Find out what happened. If you wait for a peer or for an answer, look on
the board and in the chat whether it has come, or whether the peer has left. If something of the task is still to be done, go
on with it. If you wait for a command of your own, look at how far it is. If nothing is left for you to do, call `retire`.
'''
PREFLIGHT_PROMPT = 'Reply with the single word READY and nothing else. Do not use any tool.'
PREFLIGHT_SECONDS = 240


def base_environment() -> dict[str, str]:
    """What a run's processes start from: this process's environment without the harness session the team was
    launched from, and with this host among the hosts no proxy is used for."""
    harness_config = load_module('agensh_harness_config', CORE / 'agent/harness_config.py')
    env = no_proxy_for_this_host(harness_config.clean_environment())
    # Which tools the workers have, what a message to one does and who is replaced is the pack's to say, not the caller's
    # environment's.
    for name in ('AGENSH_WORKER', 'AGENSH_WORKER_TAG', 'AGENT_HARNESS_TOOLS', 'DIRECT_MESSAGES', 'BOARD_EDITS',
                 'REPLACE_RETIRED', 'QUICK_RETIREMENT_SECONDS'):
        env.pop(name, None)
    return env


def length_text(seconds: float) -> str:
    """How long a run is, for the workers: `2 hours`, `1 hour 30 minutes`."""
    hours, minutes = divmod(max(1, round(seconds / 60)), 60)
    return ' '.join(f'{number} {name}{"s" * (number != 1)}' for number, name in ((hours, 'hour'), (minutes, 'minute')) if number)


def preflight(run: Run, environment: dict[str, str], model: str | None = None) -> None:
    """One short session of the harness, as a worker's will be started: a harness that is not installed, not
    logged in or cannot reach its model says so here, before anything is started for a team that could not
    work. `model` is that of a worker which has one of its own."""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from skills.infra.acp import AcpClient
    harness = run.spec['harness']
    directory = run.dir / 'preflight'
    directory.mkdir(parents=True, exist_ok=True)
    # With the run's own settings, as a worker's session has them.
    settings = {str(key): str(value) for key, value in (run.spec.get('environment') or {}).items()}
    if model:
        settings['LLM_MODEL'] = model
    command = json.loads(settings.get('ACP_HARNESS_COMMAND') or environment.get('ACP_HARNESS_COMMAND') or 'null') or [
        *OWN_PYTHON, str(CORE / 'agent' / harness / 'acp.py')]
    client = AcpClient([str(part) for part in command], str(directory), transcript=directory / 'acp.jsonl',
                       stderr=directory / 'stderr.log', env=dict(environment, **settings, AGENT_HARNESS=harness))
    try:
        reply = client.prompt(PREFLIGHT_PROMPT, PREFLIGHT_SECONDS, grace=10)
    finally:
        client.close()
    asked = f'{harness} with {model}' if model else harness
    if reply.ok and 'ready' not in reply.text.lower():
        # A harness that cannot reach its model may say so in the model's place (Copilot: "Error: This session is
        # not signed in.").
        hint = (' A model of a provider of your own is named <provider>/<model>, as /model shows it.'
                if harness == 'copilot' and '/' not in settings.get('LLM_MODEL', '/') else '')
        raise Failure(f'{asked} answered a test prompt, which asks for the word READY, with '
                      f'{reply.text.strip()[:300]!r}: a team of it could not work. Check its login and its model.{hint} '
                      '(--no-preflight starts a team without this check.)')
    if not reply.ok:
        said = ''
        try:
            said = (directory / 'stderr.log').read_text(errors='replace').strip()[-1500:]
        except OSError:
            pass
        raise Failure(f'{asked} did not answer a test prompt ({reply.error}): a team of it could not work. '
                      'Check that it is installed and logged in for this user.' + (f'\n{said}' if said else ''))


def skill_settings(run: Run, channel: str, start_ms: int) -> dict:
    """What the run's skills are started with (<run>/skills/run.json), with the selection `agensh start` checked."""
    spec = run.spec
    return dict(
        task=spec['task'], data=str(run.dir), directory=str(run.skills), start_ms=start_ms,
        seconds=spec.get('seconds'), org=spec['org'], repository=spec['repository'],
        base=(run.task.record().get('seed') or {}).get('base'), board=BOARD,
        channel=channel, workers=run.slots, harness=spec['harness'], acp=str(run.acp),
        services=str(run.services_file), workspace_from=spec.get('workspace_from'),
        prompts=spec.get('prompts') or [], config_file=spec['skill_config'], task_id=spec.get('task_id'),
        params=spec.get('params') or {}, enabled=list(spec.get('skills') or []),
        disabled=list(spec.get('disabled_skills') or []))


class Stopped(BaseException):
    """The supervisor was told to stop while it was starting the run. Like KeyboardInterrupt it is no
    Exception: it is raised in whatever step is under way, and none may take it for a failure of its own."""


def stop_outcome(request: dict) -> tuple[str, str]:
    """How a run ends on a request to stop it (<run>/control/stop.json): the state and the reason. A skill of the
    run that finalizes it (a token budget that is spent) ends it as done, as its time limit does; the user, or
    a skill that pauses it, stops it."""
    reason = str(request.get('reason') or '').strip()
    if request.get('by') == 'skill':
        if request.get('mode') == 'finalize':
            return DONE, 'a skill of the run ended it' + (f': {reason}' if reason else '')
        return STOPPED, 'a skill of the run stopped it' + (f': {reason}' if reason else '')
    return STOPPED, 'stopped on request' + (f': {reason}' if reason else '')


class Progress:
    """What a worker's events (<acp>/<worker>/events.jsonl) say of whether it gets anything done: when it last
    did (a tool call, a turn it ended itself, a new session), and how many turns or sessions have failed since.
    A harness that fails every prompt, or opens no session any more, is busy all the time and gets nothing
    done. The worker's processes can write in the file's directory: it is never read through a link, and
    reading it never waits."""

    def __init__(self, path: Path):
        self.path, self.offset, self.rest = path, 0, b''
        self.at = 0.0
        self.prompted = False
        self.failures = 0
        self.error: str | None = None
        # The last of the worker's own events (its turns, tools and sessions), and its sub-agents that are at work:
        # one may go on after the worker's turn, and the harness wakes the worker when it is done.
        self.last: dict = {}
        self.agents: set[str] = set()

    def read(self) -> 'Progress':
        try:
            descriptor = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return self
        try:
            found = os.fstat(descriptor)
            if not stat.S_ISREG(found.st_mode):
                return self
            if found.st_size < self.offset:
                self.offset, self.rest, self.last, self.agents = 0, b'', {}, set()
            data = b''
            if found.st_size > self.offset:
                os.lseek(descriptor, self.offset, os.SEEK_SET)
                data = os.read(descriptor, min(found.st_size - self.offset, 8 << 20))
        except OSError:
            return self
        finally:
            os.close(descriptor)
        self.offset += len(data)
        lines = (self.rest + data).split(b'\n')
        self.rest = lines.pop()
        for line in lines:
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            event = record.get('event')
            if event == 'turn.begin':
                self.prompted = True
            if event == 'agent.begin':
                self.agents.add(str(record.get('call')))
            elif event == 'agent.end':
                self.agents.discard(str(record.get('call')))
            else:
                self.last = record
                if event in ('session.begin', 'session.end'):
                    self.agents.clear()
            if (event == 'turn.end' and record.get('stop') in ('error', 'interrupted')) or event == 'session.error':
                self.failures += 1
                self.error = str(record.get('error') or '')[:300] or self.error
            elif event in ('tool.begin', 'tool.end', 'turn.end', 'session.begin', 'agent.begin', 'agent.end'):
                self.at, self.failures, self.error = float(record.get('at_ms') or 0) / 1000, 0, None
        return self


class Supervisor:
    def __init__(self, run: Run):
        self.run = run
        self.spec = run.spec
        self.task = run.task
        self.install = Install()
        self.gitea = Gitea()
        self.environment = base_environment()
        self.environment[RUN_TAG] = run.name
        self.chat: Mattermost | None = None
        self.team: Team | None = None
        self.stopping = threading.Event()
        self.signalled: str | None = None
        self.ramp: threading.Thread | None = None
        self.ramp_error: str | None = None
        self.ramp_done = threading.Event()
        self.changes = Changes(self)
        self.service_failures: dict[str, int] = {}
        self.service_retry: dict[str, float] = {}
        self.started = time.time()
        # When the system was last found to have been suspended: quiet time is counted from then at the earliest.
        self.resumed = 0.0
        self.clock: tuple[float, float] | None = None
        self.progress: dict[str, Progress] = {}
        self.job_seen = 0.0
        # Whether the team stands still without having ended, as this process has recorded it, and how often it has.
        self.idle = False
        self.idles = 0
        # Since when, how long it had stood still before that, and when that ended: its answers to the question are no work.
        self.still_since, self.stood, self.stirred = 0.0, 0.0, 0.0
        # When the workers were last asked why, how often in a row, and when and after what wait they are asked again.
        self.asked: float | None = None
        self.asks, self.ask_at, self.pause = 0, 0.0, ASK_AGAIN
        # The workers that errors have stopped: since when, when the launcher was told of each, and how often it was.
        self.failing: dict[str, float] = {}
        self.failing_told: dict[str, float] = {}
        self.failings = 0
        self.status_written = 0.0
        self.launching = False
        self.gitea_checked = 0.0
        self.gitea_failures = 0
        self.status_lock = threading.Lock()
        self.ended = threading.Event()
        # The hooks that run once the team has finished, and how long the run's end waits for each at most; how often
        # it has finished, and since when they are waited for now.
        self.last_hooks: dict[str, float] = {}
        self.finishes = 0
        self.waits_since: float | None = None

    # ---- status
    def beat(self) -> None:
        """Say that this process is alive, until the run has ended (in a thread of its own)."""
        while True:
            try:
                self.run.beat()
            except OSError:
                pass
            if self.ended.wait(BEAT_SECONDS):
                return

    def set_status(self, **fields) -> dict:
        """Record where the run is. The wake ramp's thread records too: one writer at a time."""
        with self.status_lock:
            return self.run.set_status(**fields)

    def phase(self, text: str, **fields) -> None:
        """A step of the start begins; the start is given up here when the run was asked to stop meanwhile
        (`agensh stop` leaves its request before it looks for this process, which may not have begun yet)."""
        log(text)
        self.set_status(phase=text, pid=os.getpid(), **fields)
        if self.launching and self.run.stop_file.exists():
            self.launching = False
            raise Stopped('asked to stop while starting')

    def mark_running(self) -> None:
        """The team is at work: said once, by the wake ramp when its first worker is awake, and never over
        the end of a run that began meanwhile."""
        with self.status_lock:
            if not self.stopping.is_set() and self.run.status().get('state') == STARTING:
                self.run.set_status(state=RUNNING, phase='the team is at work')

    def progress_of(self, slot) -> Progress:
        """What the worker's events say of it, up to now."""
        return self.progress.setdefault(slot.name, Progress(self.run.acp / slot.name / 'events.jsonl')).read()

    def last_sign(self, name: str) -> float:
        """When the worker last said or did anything (0: never)."""
        found = 0.0
        for file in ('activity', 'events.jsonl'):
            try:
                found = max(found, (self.run.acp / name / file).stat().st_mtime)
            except OSError:
                pass
        return found

    def waits_for_agent(self, slot) -> bool:
        """Whether a sub-agent of the worker is at work, whatever the worker's own turn is at."""
        return bool(self.progress_of(slot).agents) and time.time() - self.last_sign(slot.name) < LOST_AGENT_SECONDS

    def snapshot(self) -> dict:
        """What each worker is doing, for `agensh status`."""
        workers = {}
        team = self.team
        if team is None:
            return workers
        for slot in team.slots.values():
            identity = team.identity_of(slot.name)
            entry = dict(account=identity.get('username'),
                         state='closed' if slot.closed else 'idle' if slot.woken else 'not started')
            if slot.closed:
                entry['ended'] = slot.reason
                if slot.error:
                    entry['error'] = slot.error
                if slot.left is not None:
                    entry['left'] = slot.left
            elif slot.woken:
                progress = self.progress_of(slot)
                if progress.agents or progress.last.get('event') in ('turn.begin', 'tool.begin', 'tool.end'):
                    entry['state'] = 'working'
                if progress.failures:
                    # Its prompts fail, and its router tries again: not at work, whatever it is doing now.
                    entry['state'] = 'failing'
                    entry['error'] = progress.error or 'its last turn ended in an error'
                try:
                    entry['quiet_s'] = int(time.time() - (self.run.acp / slot.name / 'activity').stat().st_mtime)
                except OSError:
                    pass
            workers[slot.name] = entry
        return workers

    def heartbeat(self) -> None:
        if time.monotonic() - self.status_written >= 5:
            self.status_written = time.monotonic()
            try:
                self.set_status(workers=self.snapshot(), pid=os.getpid())
            except OSError as error:
                # A disk that is full for a moment: tried again.
                log(f'WARNING: where the run is could not be written down: {error}')

    def heartbeat_soon(self) -> None:
        """Have the next look at the run write down where it is: for the other threads, which do not write it."""
        self.status_written = 0.0

    # ---- start
    def launch(self) -> None:
        run, spec = self.run, self.spec
        for directory in (run.logs, run.control, run.skills, run.agents, run.work, run.trajectories):
            directory.mkdir(parents=True, exist_ok=True)
        if run.acp.parent != run.dir:
            # The sockets are outside the run's directory (its path is too long for one): in a directory of
            # this user's own.
            private_dir(run.acp.parent)
        private_dir(run.acp)
        private_dir(run.tokens)
        # The workers' temporary directories, at a short path of this user's own.
        private_dir(run.tmp.parent)
        private_dir(run.tmp)
        missing = self.install.missing()
        if missing:
            raise Failure(f'the skill is not fully installed ({", ".join(missing)} missing): run install.sh')
        problem = git_problem(self.environment)
        if problem:
            raise Failure(problem)
        if spec.get('preflight', True):
            self.phase(f'checking that {spec["harness"]} answers')
            preflight(run, self.environment)
            for model in dict.fromkeys((spec.get('agent_models') or {}).values()):
                preflight(run, self.environment, model)
        route = self.model_route()

        self.phase('starting Gitea')
        self.gitea.start()
        admin = self.gitea.admin()

        self.phase('starting a new Mattermost')
        self.chat = Mattermost(run.dir, self.install, self.environment)
        self.chat.start()
        write_json(run.dir / 'mattermost.json', self.chat.record())

        self.phase("creating the task's repository and the workers' accounts")
        record = self.task.record()
        source = record.get('source')
        # A start of the task that failed after it had made the organization left it there: it is this task's.
        created = bootstrap.provision_gitea(
            self.gitea.url, admin['token'], spec['org'], spec['repository'], run.slots, run.tokens,
            task=spec['task'], new=not (record.get('provisioned') or record.get('org_claimed')),
            initialize=not source, claim=lambda: self.task.update(org_claimed=True))
        if source and not record.get('seed') and not self.has_main():
            self.phase(f"starting the team's repository from {source['path']}")
            seed = bootstrap.seed_repository(source, self.gitea.url, admin['username'], admin['token'], spec['org'],
                                             spec['repository'])
            self.task.update(seed=seed)
            if seed['mode'] == 'snapshot' and not source['shallow']:
                self.phase("the team starts from one commit, without the repository's history, which could not be pushed: "
                           + seed['reason'].splitlines()[-1][:300])
        elif created and not source:
            self.task.update(seed=dict(mode='empty', base=None))
        # From here on the task has begun: until its repository is filled, the same `agensh start` begins it again.
        self.task.update(provisioned=True)
        bootstrap.protect_main(self.gitea.url, admin['token'], admin['username'], spec['org'], spec['repository'],
                               run.slots, run.tokens, spec.get('required_checks'))
        if spec.get('task_issue'):
            bootstrap.open_task_issue(self.gitea.url, admin['token'], spec['org'], spec['repository'],
                                      spec['task_issue'].replace('${TASK}', spec['task_id']),
                                      run.request_file.read_text(encoding='utf-8'))
        chat_ids = bootstrap.provision_mattermost(self.chat.url, CHAT_ADMIN, self.chat.admin_password, run.slots,
                                                  run.tokens, spec['channel'])
        if spec.get('workspace_from'):
            self.phase(f"copying {spec['workspace_from']} for each worker")
            bootstrap.copy_checkouts(Path(spec['workspace_from']), [run.work / slot for slot in run.slots])

        # The run's clock starts here: what came before was setting up (which the stall guard does not
        # count either).
        start_ms = now_ms()
        self.started = start_ms / 1000
        spec['start_ms'] = start_ms
        write_json(run.spec_file, spec)
        run_control = load_module('agensh_run_control', CORE / 'common/run_control.py')
        run_control.write_control(run.clock_file, start_ms, spec.get('seconds'),
                                  mattermost=dict(team_id=chat_ids['team_id'], channel_id=chat_ids['channel_id']))

        self.phase("writing the workers' role and the kickoff")
        self.team = Team(run, self.environment, self.install, self.gitea, self.chat)
        self.team.chat_ids = chat_ids
        if route is not None:
            self.team.route = route
            if route.needed:
                route.service.start()
        self.write_skills(chat_ids['channel_id'], start_ms)

        self.phase('starting the shared context board, the identity service and the skills')
        self.team.start_board()
        self.team.start_identity()
        self.team.write_services()
        self.team.start_skills()

        self.phase('waking the workers')
        self.ramp = threading.Thread(target=self.wake_all, name='wake', daemon=True)
        self.ramp.start()

    def main_head(self) -> str | None:
        """The commit the team's main is at; None when it has none, or cannot be read."""
        status, branch = self.gitea.api('GET', f'/repos/{self.spec["org"]}/{self.spec["repository"]}/branches/main')
        if status != 200 or not isinstance(branch, dict):
            return None
        return (branch.get('commit') or {}).get('id') or None

    def has_main(self) -> bool:
        return self.main_head() is not None

    def write_skills(self, channel: str, start_ms: int) -> None:
        """The run's skill configuration (skills/run.json), and what the workers' sessions begin with as its
        skills give it: the role, the kickoff and the skills' briefs (skills/shared/)."""
        run, spec = self.run, self.spec
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from skills.infra.cli import active_skills, load_skill_config
        from skills.infra.config import evaluate_time
        from skills.infra.host import RunConfig, SkillError
        settings = skill_settings(run, channel, start_ms)
        write_json(run.skills / 'run.json', settings, 0o644)
        try:
            config = load_skill_config(run_cfg=RunConfig.from_dict(settings))
            written = config.export_prompts(run.skills / 'shared')
            if config.has_prompt('benchmark_brief'):
                # A pack may have the request itself in it (${TASK_BRIEF}): each worker's instructions then hold the
                # task, and not the kickoff alone.
                (run.skills / 'shared/prompts/benchmark_brief.txt').write_text(
                    config.render_prompt('benchmark_brief', dict(TASK_BRIEF=run.request_file.read_text(encoding='utf-8')),
                                         partial=True), encoding='utf-8')
            if spec.get('seconds') and config.get('tell_time'):
                end = time.localtime(start_ms / 1000 + spec['seconds'])
                with written['prompts/kickoff.txt'].open('a', encoding='utf-8') as kickoff:
                    kickoff.write('\n' + config.render_prompt('kickoff_time', dict(
                        LENGTH=length_text(spec['seconds']), END=time.strftime('%Y-%m-%d %H:%M %Z', end))))
            log('skills: ' + (', '.join(active_skills(config)) or 'none'))
            self.last_hooks = {hook.name: evaluate_time(hook.within, config, float(spec.get('seconds') or 'inf'))
                               for hook in config.active_hooks() if hook.event == 'team.finished'}
        except SkillError as error:
            raise Failure(f"the run's skill configuration {spec['skill_config']} cannot be used: {error}") from None

    def stagger(self, elapsed: float) -> int:
        """The seconds after a worker's wake that began `elapsed` seconds after the first one's."""
        schedule = load_module('agensh_wake_schedule', CORE / 'common/wake_schedule.py')
        return schedule.stagger_at(schedule.parse(self.spec.get('wake_schedule') or None), elapsed)

    def wait_for_startup(self, slot: Slot) -> None:
        """A listening bridge can still be cloning the repository or starting the harness. Give the workers
        already woken time to reach their first prompt before starting more. Only the watch thread reads the
        event files. A worker that never gets there stops counting after the chat catch-up and setup budgets."""
        while not slot.closed and not self.stopping.is_set():
            cutoff = time.monotonic() - (CATCHUP_SECONDS + LARGE_TEAM_SETUP_SECONDS)
            starting = 0
            for other in self.team.slots.values():
                if other.woken and not other.closed and other.woken_at > cutoff:
                    progress = self.progress.get(other.name)
                    if progress is None or not progress.prompted:
                        starting += 1
            if starting < STARTING_WORKERS:
                return
            self.stopping.wait(0.5)

    def wake_all(self) -> None:
        """Wake the workers one after another, a stagger apart (core/common/wake_schedule.py): the first ones
        have read the task and claimed their part of it when the next ones begin."""
        team = self.team
        try:
            began = time.monotonic()
            for slot in team.slots.values():
                self.wait_for_startup(slot)
                if self.stopping.is_set():
                    return
                if slot.closed:
                    continue        # the user removed it
                # Workers that all found nothing left to do before the last ones began: the rest would only
                # find the same.
                woken = [other for other in team.slots.values() if other.woken]
                if woken and all(other.closed and other.reason == 'no_more_work' for other in woken):
                    log(f'every worker so far has finished: {slot.name} and the ones after it are not started')
                    return
                wake_began = time.monotonic()
                try:
                    team.wake(slot, self.stopping)
                except Exception:
                    if slot.closed and not self.stopping.is_set():
                        continue
                    raise
                self.mark_running()
                if self.stopping.wait(max(0.0, self.stagger(wake_began - began) - (time.monotonic() - wake_began))):
                    return
        except Exception as error:
            if self.stopping.is_set():
                log(f'the run is ending: the workers that were not woken yet are not ({error})')
                return
            self.ramp_error = f'{type(error).__name__}: {error}' if not isinstance(error, Failure) else str(error)
            log(f'the workers could not all be woken: {self.ramp_error}\n{traceback.format_exc()}')
        finally:
            self.ramp_done.set()

    # ---- watch
    def tend_service(self, name: str, service, restart) -> None:
        """A shared service that stopped is started again; one that keeps stopping ends the run."""
        if service is None or service.running():
            return
        now = time.monotonic()
        if not self.service_retry.get(name):
            if now - service.started_at > SETTLED_SECONDS:
                self.service_failures[name] = 0
            failures = self.service_failures[name] = self.service_failures.get(name, 0) + 1
            if failures > RESTART_LIMIT:
                raise Failure(f'{name} stopped {failures} times in a row (exit {service.exit_code()}):\n'
                              f'{service.describe()}')
            delay = RESTART_DELAYS[min(failures, len(RESTART_DELAYS)) - 1]
            self.service_retry[name] = now + delay
            log(f'{name} stopped (exit {service.exit_code()}); starting it again in {delay}s')
        if now >= self.service_retry[name]:
            self.service_retry[name] = 0.0
            restart()

    def note_clock(self) -> None:
        """Start the team's quiet time again when the clock is far ahead of the time that has passed since the last
        look: the system was suspended, or its clock set."""
        wall, passed = time.time(), time.monotonic()
        if self.clock is not None:
            jump = (wall - self.clock[0]) - (passed - self.clock[1])
            if jump > CLOCK_JUMP:
                log(f'the clock is {jump:.0f}s ahead of the time that passed since the last look (the system '
                    'was suspended, or its clock set): the team\'s quiet time starts again')
                self.resumed = wall
        self.clock = (wall, passed)

    def stuck(self, stall: float) -> str | None:
        """Why the team is taken to be stuck although its workers are busy: for `stall` seconds none of the
        workers that are left has got anything done, and prompts fail. None when one still gets things done,
        or none of them fails (a quiet team is the idle rule's and the stall guard's)."""
        left = [slot for slot in self.team.slots.values() if slot.woken and not slot.closed]
        failing, now = [], time.time()
        for slot in left:
            progress = self.progress_of(slot)
            done = progress.at
            if progress.failures:
                failing.append((slot.name, progress.error))
            elif self.waits_for_agent(slot):
                return None
            else:
                # A long turn without a tool call is work, as long as the harness says anything in it.
                try:
                    done = max(done, (self.run.acp / slot.name / 'activity').stat().st_mtime)
                except OSError:
                    pass
            if now - max(done, self.started, self.resumed) <= stall:
                return None
        if not failing:
            return None
        said = next((error for _, error in failing if error), None)
        return (f'no worker has got anything done for {stall / 60:g} minutes, and the prompts of '
                f'{", ".join(name for name, _ in failing)} fail' + (f' ({said})' if said else '')
                + ': the harness may have reached a usage limit, lost its login or stopped opening sessions')

    def quiet_seconds(self) -> float:
        """How long no worker has said or done anything (since the run's start, when none has yet; since the
        system was last suspended, when it was). One that waits for a sub-agent of its own is not quiet."""
        if any(self.waits_for_agent(slot) for slot in self.team.slots.values() if slot.woken and not slot.closed):
            return 0.0
        return time.time() - max(self.started, self.resumed, *(self.last_sign(slot) for slot in self.run.slots))

    def turns_ended(self) -> bool:
        """Whether every worker that is left has ended its turn itself. One in a turn, one whose turn ended in
        an error (its router tries again) and one that has not had its first turn yet have not."""
        left = [slot for slot in self.team.slots.values() if slot.woken and not slot.closed]
        return bool(left) and all(self.turn_ended(slot) for slot in left)

    def turn_ended(self, slot) -> bool:
        last = self.progress_of(slot).last
        if last.get('event') == 'turn.end':
            return last.get('stop') == 'end_turn'
        # Copilot keeps a turn open until the commands that the worker left running are done: once it has said nothing for as
        # long as such a command is waited for (IDLE_TOLD_JOB), with no tool at work, its turn is over but for them.
        return (self.spec['harness'] == 'copilot' and last.get('event') == 'tool.end' and self.quiet_seconds() > IDLE_TOLD_JOB
                and bool(self.team.jobs(slot)))

    def team_is_idle(self, idle: float) -> bool:
        """Whether nothing more would happen, though not every worker has retired: those that are left have ended
        their turns, nothing has happened for `idle` seconds, none has a command running in the background
        that it would go on from, and no message to one is on its way. Only the workers wake one another."""
        if min(self.quiet_seconds(), time.time() - self.job_seen) <= idle or not self.turns_ended() or self.message_waits():
            return False
        if any(self.team.jobs(slot) for slot in self.team.slots.values() if slot.woken and not slot.closed):
            self.job_seen = time.time()
            return False
        return True

    def stood_before(self) -> float:
        """How long the team had stood still before it fell quiet now, when it has done no more in between than answer why."""
        return self.stood if time.time() - self.quiet_seconds() - self.stirred <= ANSWERED else 0.0

    def note_idle(self, settled: bool) -> None:
        """Record that the team stands still though the run has not ended (<run>/control/idle.json), and that it goes on
        again. The workers that are left wait, and nobody is at work who would wake them: they are asked why, and
        whoever launched the team is to find out (`agensh wait` returns with it), when it happens and once more when the
        first question has not helped."""
        if self.idle:
            if settled and self.quiet_seconds() > IDLE_TOLD and self.turns_ended() and not self.message_waits():
                if time.monotonic() >= self.ask_at:
                    self.ask_idle()
                return
            self.idle, self.stirred = False, time.time()
            self.stood += max(0.0, self.stirred - self.still_since)
            self.run.idle_file.unlink(missing_ok=True)
            self.phase('the team is at work')
        elif settled and (self.team_is_idle(IDLE_TOLD) and time.time() - self.job_seen > IDLE_TOLD_JOB_DONE
                          or self.quiet_seconds() > IDLE_TOLD_JOB and self.turns_ended() and not self.message_waits()):
            self.idle, self.stood = True, self.stood_before()
            self.still_since = time.time() - self.quiet_seconds()
            if self.asked is None or time.monotonic() - self.asked >= 2 * ASK_AGAIN_MOST:
                self.asks, self.pause = 0, ASK_AGAIN
            if self.asks < 2:
                self.idles += 1
            self.ask_at = max(self.ask_at, time.monotonic() + ASK_AFTER)
            left = [slot for slot in self.team.slots.values() if slot.woken and not slot.closed]
            idle = dict(number=self.idles, at_ms=now_ms(), since_ms=now_ms() - int(self.quiet_seconds() * 1000),
                        left=[slot.name for slot in left], jobs={slot.name: jobs for slot in left if (jobs := self.team.jobs(slot))})
            try:
                write_json(self.run.idle_file, idle, 0o644)
                self.phase('the team stands still: every worker that is left has ended its turn without retiring')
            except OSError as error:        # a disk that is full: tried again
                self.idle = False
                log(f'WARNING: that the team stands still could not be written down: {error}')

    def note_failing(self) -> None:
        """Record the workers that errors have stopped (<run>/control/failing.json): those whose last turns ended in errors, as
        the bars show them. The router of each tries again by itself, but what is wrong may be nothing that this mends: whoever
        launched the team is to find out (`agensh wait` returns with it)."""
        now, found = time.monotonic(), {}
        for slot in self.team.slots.values():
            progress = self.progress_of(slot) if slot.woken and not slot.closed else None
            # (The first failure is tried again at once, and whether that works is seen only when the worker does something.)
            if progress is not None and progress.failures > 1:
                found[slot.name] = progress.error or 'its last turns ended in errors'
        self.failing = {name: self.failing.get(name, now) for name in found}
        # (One that is told of is so until it goes on.)
        new = [name for name, since in self.failing.items()
               if self.failing_told.get(name, -FAILING_AGAIN) < since and now - self.failing_told.get(name, -FAILING_AGAIN) >= FAILING_AGAIN]
        if not found:
            self.run.failing_file.unlink(missing_ok=True)
        elif any(now - self.failing[name] >= FAILING_TOLD for name in new):
            try:
                write_json(self.run.failing_file, dict(number=self.failings + 1, at_ms=now_ms(), workers=found), 0o644)
            except OSError as error:        # a disk that is full: tried again
                log(f'WARNING: that errors have stopped {", ".join(new)} could not be written down: {error}')
                return
            self.failings += 1
            self.failing_told.update(dict.fromkeys(new, now))
            log('errors have stopped ' + ', '.join(f'{name} ({found[name]})' for name in new))

    def ask_idle(self) -> None:
        """Ask the workers that are left why the team stands still. (Not in the kickoff of a worker that takes a place later:
        it would find a team at work.)"""
        from . import cli
        log('the workers that are left are asked why the team stands still')
        try:
            cli.tell(self.run, ASK_IDLE, later=False)
        except (Failure, OSError, ValueError) as error:
            log(f'WARNING: they were not asked: {error}')
        self.asked, self.asks = time.monotonic(), self.asks + 1
        self.ask_at, self.pause = self.asked + self.pause, min(2 * self.pause, ASK_AGAIN_MOST)

    def model_route(self) -> ModelRoute | None:
        """The way to a model provider of the user's own that gains the team something (model_route.py); None: its workers
        reach it as the user's own sessions do."""
        if self.spec.get('direct_calls'):
            return None
        environment = dict(self.environment, **{str(key): str(value) for key, value in (self.spec.get('environment') or {}).items()})
        provider, why = find_provider(self.spec['harness'], environment.get('LLM_MODEL'), environment)
        if provider is None:
            log(f'the workers reach their model directly: {why}')
            return None
        name = f'the model provider {provider["name"]}'.rstrip()
        self.phase(f'asking {name} what it caches and takes')
        route = ModelRoute(provider, environment, self.run.logs / 'model_route.log',
                           behind_proxy=bool(self.spec.get('usage_url')))
        try:
            gained = route.check()
        except (Failure, OSError, ValueError, KeyError) as error:
            log(f'WARNING: the workers reach their model directly: {error}')
            return None
        if not gained:
            log(f'{name} is reached directly: it needs nothing else')
        else:
            self.phase(f'{name} is reached {"through this run" if route.needed else "directly"}: {" and ".join(gained)}')
        return route

    def message_waits(self) -> bool:
        """Whether a message that interrupts (`agensh tell`, a peer's) is still to be delivered to a worker that is left."""
        left = [slot.name for slot in self.team.slots.values() if slot.woken and not slot.closed]
        try:
            with contextlib.closing(sqlite3.connect(f'file:{self.task.database}?mode=ro', uri=True, timeout=10)) as board:
                return board.execute("SELECT 1 FROM events WHERE state IN ('pending', 'sending') AND sent_at IS NULL "
                                     "AND json_extract(payload, '$.interrupts') = 1 "
                                     f"AND agent IN ({', '.join('?' * len(left))}) LIMIT 1", left).fetchone() is not None
        except sqlite3.Error:
            return False

    def answers(self) -> dict[str, bool]:
        """What the hooks that run once the team has finished have answered: whether each gave it more to do."""
        record = read_json(self.run.finished_file) if self.waits_since is not None else None
        return (record.get('answers') or {}) if isinstance(record, dict) and record.get('number') == self.finishes else {}

    def let_go(self, answers: dict[str, bool], final: bool = False) -> bool:
        """Whether a team that has finished may go: the skills' hooks for that moment have run, or have had their time.
        One that gave the team more to do keeps the run going, unless it is `final` (the goal was closed)."""
        if not self.last_hooks:
            return True
        if self.waits_since is None:
            write_json(self.run.finished_file, dict(number=self.finishes + 1, final=final), 0o644)
            self.finishes += 1
            self.waits_since = time.monotonic()
            self.phase(f'the team has finished; its skills do what they do last ({", ".join(self.last_hooks)})')
            return False
        silent = {name: within for name, within in self.last_hooks.items() if name not in answers}
        if any(time.monotonic() < self.waits_since + within for within in silent.values()):
            return False
        if silent:
            log(f'WARNING: {", ".join(silent)} did not end in its time: the run goes on without it')
        if final or not any(answers.values()):
            return True
        self.waits_since, self.job_seen = None, time.time()
        self.run.finished_file.unlink(missing_ok=True)      # skills that are started again do not take it for the end
        self.phase('the team is at work')
        return False

    def tend_gitea(self) -> None:
        """Gitea outlives the run, and something else may stop it meanwhile: it is started again. One that
        stays away ends the run, whose workers could do nothing without it."""
        if time.monotonic() - self.gitea_checked < 15:
            return
        self.gitea_checked = time.monotonic()
        if self.gitea.running():
            self.gitea_failures = 0
            return
        self.gitea_failures += 1
        log(f'Gitea does not answer ({self.gitea_failures})')
        if self.gitea_failures >= 20:
            raise Failure(f'Gitea at {self.gitea.url} has not answered for five minutes')
        if self.gitea.managed and self.gitea_failures >= 2 and self.gitea.pid() is None:
            try:
                self.gitea.start()
            except Failure as error:
                log(f'Gitea could not be started again: {error}')

    def watch(self) -> tuple[str, str]:
        """Look after the run until it ends; returns how (the state and the reason)."""
        since = None
        while True:
            try:
                outcome, since = self.look(), None
            except OSError as error:
                # A disk that is full for a moment, above all: the workers go on, and so does the next look.
                if since is None:
                    since = time.monotonic()
                    log(f'WARNING: the run could not be looked after, and is again in a moment: {error}')
                elif time.monotonic() - since > DISK_SECONDS:
                    raise
                outcome = None
            if outcome is not None:
                return outcome
            self.heartbeat()
            time.sleep(TICK)

    def look(self) -> tuple[str, str] | None:
        """One look at everything of the run: what has stopped is started again; how the run ends, once it does."""
        run, spec, team = self.run, self.spec, self.team
        seconds, stall = spec.get('seconds'), float(spec.get('stall_seconds') or 0)
        idle = float(spec.get('idle_seconds') or 0)
        self.note_clock()
        request = read_json(run.stop_file)
        closed = isinstance(request, dict) and bool(request.get('finished'))
        if isinstance(request, dict) and not closed:
            return stop_outcome(request)
        if self.signalled:
            return STOPPED, f'the supervisor was stopped ({self.signalled})'
        if self.ramp_error:
            return FAILED, f'the workers could not be woken: {self.ramp_error}'
        if seconds is not None and now_ms() >= spec['start_ms'] + seconds * 1000:
            limit = f'{seconds / 3600:g} h' if seconds >= 3600 else f'{seconds / 60:g} min'
            return DONE, f'the run reached its time limit of {limit}'
        self.tend_service('the shared context board', team.board, team.board.start)
        self.tend_service('the identity service', team.identity, team.identity.start)
        self.tend_service("the run's skills", team.skills, team.skills.start)
        self.tend_service('PostgreSQL', self.chat.postgres, self.chat.postgres.start)
        self.tend_service('Mattermost', self.chat.server, self.chat.server.start)
        if team.route is not None and team.route.needed:
            self.tend_service('the way to the model provider', team.route.service, team.route.service.start)
        self.tend_gitea()
        for slot in team.slots.values():
            team.tend(slot)
        answers = self.answers()        # before the changes: what a hook asked for came before its answer
        self.changes.take()
        woken = [slot for slot in team.slots.values() if slot.woken]
        settled = self.ramp_done.is_set() and not self.changes.under_way()
        outcome = None
        if closed:
            outcome = stop_outcome(request)
        elif settled and woken and all(slot.closed for slot in woken):
            outcome = closed_outcome(woken)
        elif idle and settled and self.team_is_idle(max(IDLE_TOLD, idle - self.stood_before())):
            outcome = DONE, (f'every worker that was left had ended its turn, and nothing had happened for '
                             f'{idle / 60:g} minutes')
        if outcome is not None:
            return outcome if self.let_go(answers, final=closed) else None
        if self.waits_since is not None:        # it has begun again (the user told it something)
            self.waits_since = None
            run.finished_file.unlink(missing_ok=True)
            self.phase('the team is at work')
        self.note_failing()
        self.note_idle(settled)
        if stall and settled:
            reason = self.stuck(stall)
            if reason:
                return FAILED, reason
        ended = bool(idle) and settled and self.turns_ended()
        if stall and self.quiet_seconds() + (self.stood_before() if ended else 0.0) > stall:
            if ended:
                return DONE, (f'every worker that was left had ended its turn, and nothing had happened for '
                              f'{stall / 60:g} minutes but a command that one had left running')
            return FAILED, (f'no worker has said or done anything for {stall / 60:g} minutes: the team is taken '
                            'to be stuck (its harness may have stopped answering)')
        return None

    # ---- end
    def finish(self, state: str, reason: str) -> None:
        run, team = self.run, self.team
        self.stopping.set()
        log(f'ending the run: {state}: {reason}')
        try:
            self.set_status(state=FINISHING, phase=f'ending the run ({reason})', pid=os.getpid())
        except OSError:
            pass
        # The run's result is the team's main as it is now, when the run ends: what a worker merges while the
        # team is being stopped is not part of it.
        pinned = None
        try:
            if team is not None:
                if self.gitea.managed and not self.gitea.running():
                    # The result is in Gitea: one that was stopped meanwhile is started for it.
                    try:
                        self.gitea.start()
                    except Failure as error:
                        log(f'WARNING: Gitea does not answer and could not be started: {error}')
                pinned = self.main_head()
        except Exception as error:
            log(f'WARNING: the team\'s main could not be read at the end of the run: {type(error).__name__}: {error}')
        if self.ramp is not None:
            # A wake that is under way gives up at its next step (it is told that the run is ending).
            self.ramp.join(timeout=180)
            if self.ramp.is_alive():
                log('WARNING: a worker was still being woken after three minutes; the run is ended beside it')
        result = None
        try:
            if team is not None:
                if team.skills is not None:
                    team.skills.stop()
                # The workers that are still there are stopped together: each bridge archives its generation.
                for slot in team.slots.values():
                    if not slot.closed:
                        team.close(slot, 'run_end' if slot.woken else 'not_started')
                team.settle(360)
                self.changes.settle(180)
                if team.identity is not None and team.identity.running():
                    for slot in team.slots.values():
                        if slot.name in team.members and not team.identity_of(slot.name).get('retired'):
                            team.close_account(slot, slot.reason or 'run_end')
            if self.chat is not None or team is not None:
                # What the identity service did not close (it was down, a request of its failed, the start
                # did not get as far as it) is closed in Gitea itself; what cannot be closed now is named in
                # the result, and closed when the result is asked for again.
                still_open = close_accounts(run, self.gitea)
                chat = None
                if self.chat is not None and team is not None and team.chat_ids.get('channel_id'):
                    token = self.chat.login(CHAT_ADMIN, self.chat.admin_password)
                    if token:
                        chat = dict(url=self.chat.url, token=token, channel=team.chat_ids['channel_id'])
                result = results.collect(run, self.gitea, state, reason, chat, pinned, accounts_open=still_open)
        except Exception as error:
            log(f'WARNING: the run was not ended cleanly: {type(error).__name__}: {error}\n{traceback.format_exc()}')
        finally:
            if team is not None:
                for service in (team.identity, team.board, team.route and team.route.service):
                    if service is not None:
                        service.stop()
            if self.chat is not None:
                self.chat.stop()
            (run.dir / 'mattermost.json').unlink(missing_ok=True)
            forget_secrets(run)
            keep_records(run)
            left = kill_tagged(RUN_TAG, run.name, grace=5)
            if left:
                log(f'{left} process(es) of the run were still there and were stopped')
        if result is None:
            # Nothing was started, or collecting failed: the result still says how the run ended.
            result = dict(task=self.spec['task'], run=run.name, state=state, reason=reason,
                          harness=self.spec['harness'], repository={}, delivery=dict(kind='none'), workers=[],
                          notes=[], files=dict(run=str(run.dir), logs=str(run.logs)))
            write_json(run.result_file, result, 0o644)
        try:
            self.task.update(last_run=run.name, last_state=state)
        except Failure:
            pass
        self.ended.set()
        self.set_status(state=state, phase=reason, reason=reason, workers=self.snapshot(), pid=None, ended_ms=now_ms())
        log(f'the run has ended: {state}')

    # ---- the whole run
    def main(self) -> int:
        def stop(number, _frame):
            self.signalled = signal.Signals(number).name
            if self.launching:
                # Whatever step of the start is under way is given up.
                self.launching = False
                raise Stopped(f'stopped while starting ({self.signalled})')
        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)
        if self.run.status().get('state') in ENDED:
            log('the run was ended before this process began: nothing is started')
            return 1
        try:
            try:
                # From here a signal gives the start up: nobody signals this process before its status names it.
                self.launching = True
                self.run.beat()
                self.set_status(state=STARTING, phase='starting', pid=os.getpid(), started_ms=now_ms(),
                                task=self.spec['task'], run=self.run.name, pid_namespace=pid_namespace(),
                                boot=boot_id())
                threading.Thread(target=self.beat, name='beat', daemon=True).start()
                self.launch()
            finally:
                self.launching = False
            state, reason = self.watch()
        except Stopped as error:
            # Asked to stop while it was starting (`agensh stop` signals a run that has no team yet).
            request = read_json(self.run.stop_file)
            state, reason = STOPPED, (stop_outcome(request)[1] + ', while the run was starting'
                                      if isinstance(request, dict) else str(error))
        except Failure as error:
            state, reason = FAILED, str(error)
        except Exception as error:
            state, reason = FAILED, f'{type(error).__name__}: {error}'
            log(traceback.format_exc())
        self.finish(state, reason)
        return 0 if state in (DONE, STOPPED) else 1


def forget_secrets(run: Run) -> None:
    """What a run that has ended no longer needs and nobody should find in its directory: the Gitea
    administrator's token (the identity service's copy, and the skills') and the workers' temporary files."""
    for path in (run.tokens / 'admin.token', run.services_file):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    shutil.rmtree(run.tmp, ignore_errors=True)


def recover(run: Run) -> dict:
    """End a run whose supervisor is gone (it was killed, or the system was restarted): stop what it left
    running, retire its workers' accounts, remove its chat's data and collect what result there is. One
    command does it: another that finds the same run waits, and has its result."""
    with (run.dir / 'recover.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if run.status().get('state') in ENDED:
            return run.status()
        return clean_up(run)


def clean_up(run: Run) -> dict:
    status = run.status()
    starting = f' while the run was starting ({status.get("phase")})' if status.get('state') == STARTING else ''
    reason = f'its supervisor stopped unexpectedly{starting}; what the run left was cleaned up'
    left = kill_tagged(RUN_TAG, run.name)
    gitea = Gitea()
    result = None
    try:
        if results.elsewhere(run, gitea) is None:
            # The task's own Gitea, which holds what the team merged: the skill's own is started for it.
            try:
                gitea.start()
            except Failure as error:
                log(f'WARNING: Gitea does not answer and could not be started: {error}')
        # A Gitea that does not answer now, or is not the task's any more, leaves the accounts open and the
        # result to be collected (its delivery is `pending`): `agensh result` does both later.
        still_open = close_accounts(run, gitea)
        result = results.collect(run, gitea, FAILED, reason, patience=(), accounts_open=still_open)
    except Exception as error:
        log(f'WARNING: the run was not fully cleaned up: {type(error).__name__}: {error}')
    Mattermost(run.dir, Install(), {}).stop()
    (run.dir / 'mattermost.json').unlink(missing_ok=True)
    forget_secrets(run)
    keep_records(run)
    if result is None:
        write_json(run.result_file, dict(task=run.spec['task'], run=run.name, state=FAILED, reason=reason,
                                         harness=run.spec['harness'], repository={}, delivery=dict(kind='none'),
                                         workers=[], notes=[], files=dict(run=str(run.dir), logs=str(run.logs))), 0o644)
    workers = {name: dict(worker, state='stopped') for name, worker in (run.status().get('workers') or {}).items()}
    try:
        run.task.update(last_run=run.name, last_state=FAILED)
    except Failure:
        pass
    run.set_status(state=FAILED, phase=reason, reason=reason, workers=workers, pid=None, left_running=left,
                   ended_ms=run.status().get('ended_ms') or now_ms())
    return run.status()


def closed_outcome(slots) -> tuple[str, str]:
    """How a run ends whose every worker's slot is closed, and why: failed when all of them were closed because
    their bridge could serve no session."""
    reasons = {slot.reason for slot in slots}
    if reasons <= {'no_more_work'}:
        return DONE, 'every worker retired with nothing left to do'
    each = ', '.join(f'{slot.name}: {results.CLOSED.get(slot.reason, slot.reason)}' for slot in slots)
    if reasons <= {'blocked'}:
        return FAILED, f'no worker could go on ({each})'
    return DONE, f'every worker has finished ({each})'


def keep_records(run: Run) -> None:
    """Move the bridges' records into the run's directory, when they were kept outside it for the sockets' sake."""
    kept = run.dir / 'acp'
    if run.acp == kept or not run.acp.is_dir():
        return
    try:
        for directory in run.acp.iterdir():
            if directory.is_symlink() or not directory.is_dir():
                continue
            target = kept / directory.name
            target.mkdir(parents=True, exist_ok=True)
            for entry in directory.iterdir():
                if entry.is_file() and not entry.is_symlink():
                    shutil.copy2(entry, target / entry.name)
        shutil.rmtree(run.acp, ignore_errors=True)
    except OSError as error:
        log(f'WARNING: the bridge records in {run.acp} were not kept: {error}')


def supervise(name: str) -> int:
    run = Run(name)
    if not run.exists():
        sys.stderr.write(f'agensh: there is no run {name}\n')
        return 1
    return Supervisor(run).main()
