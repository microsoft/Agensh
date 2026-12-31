"""The `agensh` command: what the skill calls.

    agensh start   --task <name> --request-file <file> [--continue] [--workers <n>] ...
    agensh wait    [<task>] [--timeout <seconds>]
    agensh result  [<task>]
    agensh status  [<task>]
    agensh watch   [<task>]
    agensh messages [<task>]
    agensh tell    <task> "<message>" | --file <file>
    agensh add     <task> <n>
    agensh remove  <task> <worker> ...
    agensh bar     [--json] [--session <id> ...] | --status-line | --mcp
    agensh stop    [<task>] [--now]
    agensh tasks
    agensh gitea   start | stop | status | use
    agensh doctor

`agensh <command> --help` says what each takes.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import json
import math
import os
from pathlib import Path
import secrets
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from typing import Any, NamedTuple

from . import __version__, bar, bootstrap, changes, paths, results, signin
from .bootstrap import Api
from .gitea import Gitea
from .run import (DONE, ENDED, FINISHING, REPOSITORY, RESERVED, RUNNING, STARTING, STOPPED, WORKERS_LIMIT, Run, Task,
                  check_task_name, new_run_name, organization_name, slot_names, socket_root, tasks, temporary_root)
from .util import (OWN_PYTHON, RUN_TAG, Failure, git_problem, git_version, http, kill_tagged, load_module, now_ms, read_json,
                   run as run_command, stamp, write_json, write_text)

# What the workers can run: the harnesses the skill is for, and Pi.
HARNESSES = ('claude', 'codex', 'copilot', 'pi')
HARNESS_NAMES = {'claude': 'Claude Code', 'codex': 'Codex', 'copilot': 'Copilot', 'pi': 'Pi'}
# The skill that sizes a team by its claims: a run that has it replaces every worker that retires.
ADAPTIVE = 'adaptive_n_agent'
DEFAULT_PACK = paths.ROOT / 'agensh/skill/skill_pack.py'
# What a kickoff message carries of a request: Mattermost takes 16383 characters in a post.
POST_CHARS = 16383
KICKOFF_CHARS = 12000
KICKOFF_MESSAGES = 20
START_SECONDS = 900
STOP_SECONDS = 480
TELL_SECONDS = 90
CHANGE_SECONDS = 540
STILL_RUNNING = 3
# `agensh wait`: the team stands still without having ended, and whoever launched it is to find out why.
TEAM_IDLE = 4
# How much of a worker's last message is said then.
IDLE_CHARS = 700
# And: errors have stopped one or more of its workers.
AGENTS_FAILING = 5
INTERRUPTED = 130
# What a request is given at its end for a team that starts from a repository with Git LFS in it
# (`agensh start --lfs-pointers`).
LFS_NOTE = ('\n[From the launcher: this repository keeps some files in Git LFS (the paths its .gitattributes marks '
            'with filter=lfs). The team\'s repository has no LFS: such a file is a small text pointer here, not its '
            'content, and what is written under such a path is committed as a plain file. Do not change or add '
            'files under those paths. If the task needs their content, say so on the board and in what you '
            'report.]\n')


def out(text: str = '') -> None:
    sys.stdout.write(text + '\n')
    sys.stdout.flush()


def detect_harness(environ=None) -> str | None:
    """The harness whose session this command runs in, from what each sets for the commands it runs."""
    env = os.environ if environ is None else environ
    if env.get('CLAUDECODE') or env.get('CLAUDE_CODE_ENTRYPOINT'):
        return 'claude'
    if env.get('CODEX_THREAD_ID') or env.get('CODEX_SESSION_ID') or env.get('CODEX_SANDBOX'):
        return 'codex'
    if env.get('COPILOT_CLI') or env.get('COPILOT_AGENT_SESSION_ID'):
        return 'copilot'
    return None


# The variable in which each harness gives the commands it runs its session's id.
SESSION_ID = {'claude': ('CLAUDE_CODE_SESSION_ID',), 'codex': ('CODEX_THREAD_ID', 'CODEX_SESSION_ID'),
              'copilot': ('COPILOT_AGENT_SESSION_ID',)}


def calling_session(environ=None) -> dict | None:
    """The harness session this command is run in: its harness, and the session's id as the harness gives it to
    the commands it runs; None in a terminal of the user's. A run is shown in the session that started it, and
    in no other."""
    env = os.environ if environ is None else environ
    harness = detect_harness(env)
    for name in SESSION_ID.get(harness, ()):
        if env.get(name):
            window = session_window(env) if harness == 'copilot' else None
            return dict(harness=harness, id=str(env[name]), **({'window': window} if window else {}))
    return None


def session_window(environ=None) -> str | None:
    """What names the Copilot this command is run by, whichever session it is in: after a `/clear` it goes on
    under a new session id, and the team it started before is still its own to show."""
    env = os.environ if environ is None else environ
    return f'copilot-{env["COPILOT_LOADER_PID"]}' if env.get('COPILOT_LOADER_PID') else None


def leave_session_directory(environ=None) -> None:
    """Have this command, and what it starts, use the system's temporary directory again where the harness
    session it is run in has given its commands one of the session's own (Copilot: /tmp/copilot-<id>): a
    team, and the Gitea that stays up, are not the session's."""
    env = os.environ if environ is None else environ
    harness, given = detect_harness(env), env.get('TMPDIR')
    if harness and given and Path(given).name.startswith(f'{harness}-') and os.access(Path(given).parent, os.W_OK | os.X_OK):
        env['TMPDIR'] = str(Path(given).parent)
        tempfile.tempdir = None


def first_use(args) -> None:
    """Have the Codex or Copilot this command is run from show a team's agents, when it was not on this system
    as the skill was installed (install.py, first_use). A worker's commands do not, nor those a harness runs
    for the lines; and nothing of it keeps this command from its work."""
    harness = detect_harness()
    if harness not in ('codex', 'copilot') or os.environ.get('AGENSH_WORKER') == '1' \
            or getattr(args, 'mcp', False) or getattr(args, 'status_line', False):
        return
    try:
        from . import install
        said = install.first_use(harness)
    except Exception as error:
        said = f"{HARNESS_NAMES[harness]} was not set up to show a team's agents: {error}"
    if said:
        sys.stderr.write(f'agensh: {said}\n')


def start_lock():
    """The lock of the starts of this installation, held: closing what is returned lets it go (and so does
    the end of this process)."""
    directory = paths.home() / 'tasks'
    directory.mkdir(parents=True, exist_ok=True)
    lock = (directory / '.start.lock').open('w')
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def harness_module():
    return load_module('agensh_harness_config', paths.CORE / 'agent/harness_config.py')


def settle(run: Run) -> Run:
    """A run whose supervisor went away without ending it is ended here: what it left is cleaned up, and its
    result is what its repository holds."""
    if run.abandoned():
        from .supervisor import recover
        sys.stderr.write(f'agensh: run {run.name} had lost its supervisor; cleaning up what it left\n')
        recover(run)
    return run


def running() -> list[Run]:
    """The runs that are going, of every task."""
    return [run for task in tasks() for run in [task.active_run()] if run is not None]


def resolve_run(name: str | None) -> Run:
    """The run a command is about: a task's (its running one, else its last), a run named itself, or, with
    no name, the only one running, else the newest."""
    return settle(find_run(name))


def find_run(name: str | None) -> Run:
    if name:
        if Task(name).exists():
            task = Task(name)
            run = task.active_run() or task.last_run()
            if run is None:
                raise Failure(f'task {name} has had no run yet')
            return run
        if Run(name).exists():
            return Run(name)
        raise Failure(f'there is no task or run named {name}: `agensh tasks` lists the tasks')
    candidates = running()
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise Failure('more than one task is running: name one of ' + ', '.join(run.spec['task'] for run in candidates))
    latest = [run for task in tasks() for run in [task.last_run()] if run is not None and run.exists()]
    if not latest:
        raise Failure('there is no task yet: `agensh start` starts one')
    return max(latest, key=lambda run: run.spec.get('created_ms') or 0)


# ---- start

def read_text(what: str, file: str | None, given: str | None) -> str:
    """What the user says to a team, from a file (`-`: standard input) or as it was given."""
    try:
        if file == '-':
            sys.stdin.reconfigure(encoding='utf-8', errors='strict')
            text = sys.stdin.read()
        elif file:
            text = Path(file).expanduser().read_text(encoding='utf-8')
        else:
            text = given or ''
            text.encode('utf-8')
    except OSError as error:
        raise Failure(f'the {what} file cannot be read: {error}') from None
    except UnicodeError as error:
        raise Failure(f'the {what} is not UTF-8 text ({error})') from None
    if not text.strip():
        raise Failure(f'the {what} is empty')
    return text


def read_request(args) -> str:
    if not args.request_file and not args.request:
        raise Failure('no request: give the task as --request-file <file> (or `-` for standard input) or --request <text>')
    return read_text('request', args.request_file, args.request).strip() + '\n'


def task_brief(request: str, messages: list[tuple[str, str]]) -> str:
    """The request, and after it what the user has told the team since (`agensh tell`): each message under the
    heading that says so."""
    return request + ''.join(f'\n{heading}\n\n{text}\n' for heading, text in messages)


def kickoff_brief(request: str, request_file: Path, messages: list[tuple[str, str]] = ()) -> str:
    """What the kickoff message carries of the request and the later messages: all of it, or, for more than a
    message holds, the newest messages and the beginning of what is too long, and where the whole of it is.
    Their headings stay as they are: by one, a worker's router knows that its kickoff has the message."""
    whole = task_brief(request, messages)
    if len(whole) <= KICKOFF_CHARS:
        return whole
    # The newest message has its room first; a third of the whole is the request's, when it needs so much.
    least = min(len(request), KICKOFF_CHARS // 3)
    cut, messages = len(messages) > KICKOFF_MESSAGES, messages[-KICKOFF_MESSAGES:]
    room, kept = KICKOFF_CHARS - sum(len(heading) for heading, _ in messages), []
    for heading, text in reversed(messages):
        if len(text) > max(0, room - least):
            cut, text = True, text[:max(0, room - least)].rstrip() + ' [...]'
        room -= len(text)
        kept.insert(0, (heading, text))
    room = max(room, least)
    if len(request) > room:
        # What the launcher added at the request's end (about files kept in Git LFS) is part of every kickoff.
        added = '\n' + LFS_NOTE if request.endswith('\n' + LFS_NOTE) else ''
        request = (request[:room].rstrip() + f'\n\n[The request goes on: it is longer than a message holds. '
                   f'Read all of it in {request_file} before you begin.]\n' + added)
    note = ('\n[The user has said more than a message holds: what ends in [...] goes on, and earlier messages may be '
            f'missing. Read all of it in {request_file} before you begin.]\n')
    return task_brief(request, kept) + (note if cut else '')


def given_params(params: list[str]) -> dict[str, str]:
    """The skill parameters given on the command line, as the run's configuration records them."""
    from skills.infra.config import parse_param_string
    return dict(parse_param_string(','.join(params))) if params else {}


class Pack(NamedTuple):
    """A run's skill pack as the run uses it: what it sets up, and its skills."""
    config: Any
    setup: dict
    selected: list[str]     # the skills the run turns on (what its skills' runtime is told to: skills/run.json)
    disabled: list[str]     # the ones it is told to leave off
    active: list[str]       # what that comes to


def pack_setup(pack: Path, skills: list[str], params: list[str], prompts: list[str], task: str | None = None) -> Pack:
    """The run's skill pack with the run's selection and parameters, checked: a run does not start on a
    configuration its skills could not use. `task` is the id the pack's settings for one task are looked up
    by (`config.for_task`). The run's skills are the pack's own (`setup(skills=...)`; a pack that names none
    has the ones it registers as on) and `skills`, the ones named for this run, without the ones the pack
    leaves off (`setup(disable_skills=...)`)."""
    if str(paths.ROOT) not in sys.path:
        sys.path.insert(0, str(paths.ROOT))
    from skills.infra.cli import active_skills
    from skills.infra.config import ALWAYS_ON, load_config_file
    from skills.infra.host import SkillError
    try:
        config = load_config_file(pack, prompt_dirs=prompts, validate=False)
        config.task = task
        if params:
            config.apply_params(','.join(params))
        setup = config.resolve_setup(task)
        disabled = list(setup.get('disable_skills') or [])
        own = setup.get('skills')
        if own is None:
            config.select_hooks(disabled=disabled)
            own = active_skills(config)
        selected = list(dict.fromkeys([*own, *skills]))
        config.select_hooks(enabled=selected, disabled=disabled)
        config.validate()
        config.worker_texts()
        chosen = Pack(config, setup, selected, disabled, active_skills(config))
    except SkillError as error:
        raise Failure(f'the skill configuration {pack} cannot be used: {error}') from None
    # A skill that is named for the run and would do nothing in it is the caller's to know about now.
    at_work = {name for hook in config.active_hooks() for name in (hook.name, hook.group) if name}
    for name in skills:
        if name == ALWAYS_ON or name in at_work:
            continue
        raise Failure(f'--skills {name}: the skill would do nothing in this run: '
                      + (f'{pack} leaves it off (its setup\'s disable_skills)' if name in disabled else
                         'with the run\'s parameters none of its hooks is on (skills/README.md says what it needs; '
                         f'`python3 -m skills describe --skill-config {pack}` lists the parameters)'))
    return chosen


def task_source(args) -> dict | None:
    """The repository a task's team starts from, as this call names it: --repo, else the repository this
    directory is in; none with --no-repo, or where there is no repository."""
    source = None
    if not args.no_repo:
        source = bootstrap.source_repository(args.repo or os.getcwd())
        if args.repo and source is None:
            raise Failure(f'{args.repo} is not in a git repository with a commit: the team needs one to start '
                          'from (or pass --no-repo)')
    if source and source.get('lfs') and not args.lfs_pointers:
        raise Failure(f'{source["path"]} keeps files in Git LFS (its .gitattributes has filter=lfs), and a '
                      'team\'s repository has no LFS: its workers would have small pointer files in the place '
                      'of those files, and what they wrote there would reach your branch as plain files. Pass '
                      '--lfs-pointers to start all the same (the workers are told to leave those paths alone, '
                      'and the result says when they did not), or --no-repo for a task that needs no repository.')
    return source


def refuse_clash(harness: str, clash: tuple | None) -> None:
    if clash:
        raise Failure(f'{clash[0]} has an MCP server named {" and ".join(clash[1])}, as a server of the team\'s is: '
                      f'{HARNESS_NAMES[harness]} would {"mix the two" if harness == "codex" else "use yours alone"} in '
                      'every worker\'s session. Give yours another name there, or run the team with another harness (--harness).')


def repository_clash(module, source: dict) -> tuple | None:
    """As `mcp_clashes`, for the Codex configuration that the repository brings: every worker's checkout has it."""
    said = run_command(['git', '-C', source['path'], 'show', f'{source["head"]}:.codex/config.toml'],
                       env=bootstrap.git_environment(), check=False)
    with tempfile.TemporaryDirectory() as directory:
        write_text(Path(directory) / 'config.toml', said.stdout if said.returncode == 0 else '')
        clash = module.mcp_clashes('codex', dict(CODEX_HOME=directory))
    return (Path(source['path']) / '.codex/config.toml', clash[1]) if clash else None


def moved_source(args, record: dict) -> dict:
    """The source of a task that goes on, in the place --repo names now: the result goes there."""
    named, base = task_source(args), (record.get('seed') or {}).get('base')
    if (record.get('seed') or {}).get('mode') == 'history' and run_command(
            ['git', '-C', named['path'], 'cat-file', '-e', f'{base}^{{commit}}'], env=bootstrap.git_environment(),
            check=False).returncode:
        raise Failure(f'--repo: {named["path"]} does not have the commit the task began from ({base[:12]}): it is another '
                      'repository. Leave --repo out, or start a new task.')
    return dict(record['source'], path=named['path'], git=named['git'])


def check_options(args) -> None:
    """What `agensh start` is told about the run's size and length, before anything is read or started."""
    if args.workers is not None and not 1 <= args.workers <= WORKERS_LIMIT:
        raise Failure(f'a team has 1 to {WORKERS_LIMIT} workers, not {args.workers}')
    if args.hours is not None and not (math.isfinite(args.hours) and args.hours > 0):
        raise Failure('--hours must be more than 0')
    if not (math.isfinite(args.stall_minutes) and args.stall_minutes >= 0):
        raise Failure('--stall-minutes is a number of minutes (0: the run is never taken to be stuck)')
    if not (math.isfinite(args.idle_minutes) and args.idle_minutes >= 0):
        raise Failure('--idle-minutes is a number of minutes (0: a run is not ended because its workers are idle)')


def cmd_start(args) -> int:
    if os.environ.get('AGENSH_WORKER') == '1':
        raise Failure('a worker of a team does not launch a team of its own: do your part of the task yourself')
    check_options(args)
    install = paths.Install()
    if install.missing():
        raise Failure(f'the skill is not installed here ({", ".join(install.missing())} missing): run install.sh')
    problem = git_problem()
    if problem:
        raise Failure(problem)
    harness = args.harness or detect_harness()
    if harness not in HARNESSES:
        raise Failure('which harness the workers run is not known: pass --harness claude, codex or copilot '
                      '(the one you are), or pi')
    module = harness_module()
    request = read_request(args)
    name = check_task_name(args.task or f'task-{time.strftime("%m%d-%H%M%S")}')
    if name in RESERVED:
        raise Failure(f'{name} is a name Gitea keeps for itself: give the task another')
    task = Task(name)

    # The pack and what it sets up, which this command's options outrank. What it sets for one task alone
    # (`config.for_task`) is looked up by the id this run is given, else by the task's name.
    pack = Path(args.skill_config).expanduser().resolve() if args.skill_config else DEFAULT_PACK
    wanted = [item for value in args.skills or [] for item in value.replace(',', ' ').split()]
    task_id = args.task_id or name
    prompts = [str(Path(item).expanduser().resolve()) for item in args.prompts or []]
    chosen = pack_setup(pack, wanted, args.param or [], prompts, task_id)
    setup = chosen.setup
    workers = args.workers if args.workers is not None else setup.get('workers')
    if workers is None:
        workers = paths.load_config()['default_workers']
    if not 1 <= int(workers) <= WORKERS_LIMIT:
        raise Failure(f'a team has 1 to {WORKERS_LIMIT} workers, not {workers}')
    hours = args.hours if args.hours is not None else setup.get('hours')
    if hours is not None and not 0 < float(hours) < math.inf:
        raise Failure('--hours must be more than 0, and have an end')
    if hours is None and 'deadline' in wanted:
        raise Failure('--skills deadline: its reminders come as the end of the run nears, and this run has no '
                      'time limit: give it one (--hours)')
    if 'token_budget' in wanted and not args.usage_url:
        raise Failure('--skills token_budget: it reads the tokens that a model proxy counted for the team, and this '
                      'run names none: say where the proxy reports them (--usage-url)')
    environment = {key: value for key, value in chosen.config.setup_env(task_id).items()
                   if key not in ('AGENT_HARNESS', 'AGENSH_WAKE_SCHEDULE')}
    if ADAPTIVE in chosen.active:
        environment.setdefault('REPLACE_RETIRED', 'adaptive')
    if hours is None and environment.get('REPLACE_RETIRED') == 'always':
        raise Failure('the pack replaces every worker that retires (replace_retired), and this run has no time limit: '
                      'it would never end. Give it one (--hours)')
    if args.model:
        environment['LLM_MODEL'] = args.model
    if args.effort:
        environment['REASONING_EFFORT'] = args.effort
    # What neither this command, nor the pack, nor the caller's environment names is as in the session that
    # calls: the workers are sessions of their own, which would have the harness's saved defaults.
    inherited = module.session_choice(harness) if detect_harness() == harness else (None, None)
    for variable, value in zip(('LLM_MODEL', 'REASONING_EFFORT'), inherited):
        if value and not environment.get(variable) and not os.environ.get(variable):
            environment[variable] = value
    if args.no_web:
        environment['AGENT_DISABLE_WEB_SEARCH'] = 'true'
    for item in args.env or []:
        key, separator, value = item.partition('=')
        if not separator or not key.isidentifier():
            raise Failure(f'--env takes NAME=VALUE, not {item!r}')
        environment[key] = value
    worker_environment = {}
    for item in args.worker_env or []:
        key, separator, value = item.partition('=')
        if not separator or not key.isidentifier():
            raise Failure(f'--worker-env takes NAME=VALUE, not {item!r}')
        worker_environment[key] = value
    # ACP_HARNESS_COMMAND, here or in the run's environment, names an ACP agent in the harness's place.
    if module.harness_binary(harness, dict(os.environ, **environment)) is None and not (environment.get('ACP_HARNESS_COMMAND')
                                                         or os.environ.get('ACP_HARNESS_COMMAND')):
        raise Failure(f'{HARNESS_NAMES[harness]} is not installed on this system: there is no `{harness}` on PATH '
                      f'({harness.upper()}_BIN names another)')
    try:
        module.load_config(overrides={'harness': harness}, environ=dict(os.environ, **environment))
    except (ValueError, OSError, TypeError) as error:
        raise Failure(f'the harness settings cannot be used: {error}') from None
    refuse_clash(harness, module.mcp_clashes(harness, dict(os.environ, **environment)))
    workspace = None
    if args.workspace_from:
        workspace = Path(args.workspace_from).expanduser().resolve()
        if not (workspace / '.git').exists():
            raise Failure(f'--workspace-from: {workspace} is not the top directory of a git checkout')
        if not bootstrap.own_git_directory(workspace):
            raise Failure(f'--workspace-from: {workspace} does not keep its repository in itself (a linked '
                          'worktree, or a submodule\'s checkout): a copy of it would share the repository of the '
                          'original, and the workers would work in yours. Give a clone of its own.')
        if args.no_repo:
            raise Failure('--workspace-from gives the workers a checkout of the repository the team starts from: '
                          'it does not go with --no-repo')
    # The commit statuses a pull request needs before it merges: the pack's, and the peer review's and the CI
    # gate's own when the run has the skill (it reports the status; the repository is what holds a merge for it).
    checks, latest_main = list(setup.get('required_checks') or []), False
    if 'peer_review' in chosen.active:
        from skills.library.peer_review import REVIEW_CHECK
        if REVIEW_CHECK not in checks:
            checks.append(REVIEW_CHECK)
    if 'ci_gate' in chosen.active:
        from skills.library.ci_gate import required_checks
        checks += [check for check in required_checks(chosen.config) if check not in checks]
        latest_main = bool(chosen.config.get('require_latest_main'))
    wake_schedule = args.wake_schedule or setup.get('wake_schedule')
    if wake_schedule:
        try:
            load_module('agensh_wake_schedule', paths.CORE / 'common/wake_schedule.py').parse(wake_schedule)
        except (ValueError, TypeError) as error:
            raise Failure(f'--wake-schedule: {error}') from None

    # The task: a new one, or an earlier one to go on with. One start at a time looks whether the task has a
    # run and gives it one: two at once would each find none, and two teams would work in one repository
    # and on one board.
    starting = start_lock()
    gitea = Gitea()
    if task.exists():
        record = task.record()
        for earlier in record.get('runs') or []:
            settle(Run(earlier))
        active = task.active_run()
        if active is not None:
            raise Failure(f'task {name} is running (run {active.name}): wait for it (`agensh wait {name}`) or '
                          f'stop it (`agensh stop {name}`) first')
        if not args.continue_task and record.get('provisioned'):
            raise Failure(f'there is already a task {name}: pass --continue to go on with it (its repository and '
                          'its shared context are kept), or give the new task another name')
        elsewhere = gitea.other_than(record.get('gitea'))
        if elsewhere and (record.get('provisioned') or record.get('org_claimed')):
            # Its repository is in the Gitea it was made in: in another it would begin from nothing.
            raise Failure(f'task {name} cannot be started here: {elsewhere}, or give the new work another task name')
        if not record.get('provisioned'):
            # No start of the task has got as far as its repository: this one is its first, from what this
            # call names, as it is now. A task of which nothing is in Gitea goes where tasks go now.
            record = task.update(source=task_source(args),
                                 **(dict(gitea=gitea.identity) if not record.get('org_claimed') else {}))
        elif args.repo and record.get('source'):
            record = task.update(source=moved_source(args, record))
    else:
        if args.continue_task:
            raise Failure(f'there is no task {name} to continue: `agensh tasks` lists the tasks there are')
        record = dict(task=name, org=organization_name(name), repository=REPOSITORY, created=stamp(),
                      source=task_source(args), provisioned=False, runs=[], gitea=gitea.identity)
        if any(other.name != name and other.record().get('org') == record['org'] for other in tasks()):
            raise Failure(f'the Gitea organization of {name} would be {record["org"]}, which another task has: '
                          'give the task another name')
        task.save(record)
    if harness == 'codex' and record.get('source') and not record.get('provisioned'):
        refuse_clash(harness, repository_clash(module, record['source']))
    if (record.get('source') or {}).get('lfs'):
        request = request.rstrip('\n') + '\n' + LFS_NOTE

    said = None if running() else gitea.renew()
    if said:
        out(said)
    run = Run(new_run_name(name))
    spec = dict(
        run=run.name, task=name, org=record['org'], repository=record['repository'],
        slots=slot_names(record['org'], int(workers)), harness=harness, created_ms=now_ms(), start_ms=now_ms(),
        seconds=None if hours is None else float(hours) * 3600, channel=setup.get('channel') or 'task',
        skill_config=str(pack), skills=chosen.selected, disabled_skills=chosen.disabled, task_id=task_id,
        params=given_params(args.param or []),
        prompts=prompts,
        environment=environment, worker_environment=worker_environment, usage_url=args.usage_url,
        agent_models=setup.get('agent_models') or {},
        required_checks=checks, latest_main=latest_main, task_issue=setup.get('task_issue'),
        workspace_from=None if workspace is None else str(workspace),
        wake_schedule=wake_schedule, stall_seconds=float(args.stall_minutes) * 60,
        idle_seconds=float(args.idle_minutes) * 60,
        preflight=not args.no_preflight, direct_calls=args.direct_calls, acp=str(socket_root(run.name)), tmp=str(temporary_root(run.name)),
        continued=bool(args.continue_task and record.get('provisioned')),
        session=calling_session())
    process = None
    try:
        run.dir.mkdir(parents=True)
        run.dir.chmod(0o700)
        write_json(run.spec_file, spec)
        write_text(run.request_file, request)
        write_text(run.kickoff_brief, kickoff_brief(request, run.request_file))
        write_text(task.requests / f'{run.name}.md', request)
        task.update(runs=[*(record.get('runs') or []), run.name])

        # The run's own process: it outlives this command, and everything of the run is started by it.
        run.logs.mkdir(parents=True, exist_ok=True)
        with (run.logs / 'supervisor.log').open('ab') as output:
            process = subprocess.Popen([*OWN_PYTHON, str(paths.ROOT / 'agensh/__main__.py'), 'supervise', run.name],
                                       stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True,
                                       cwd=str(paths.home()))
        starting.close()
        out(f'task {name}: run {run.name} with {workers} {HARNESS_NAMES[harness]} worker(s)'
            + (' (adaptive team size)' if ADAPTIVE in chosen.active else ''))
        settings = module.load_config(overrides={'harness': harness}, environ=dict(os.environ, **environment))
        own = "the harness's default"
        others = ''.join(f' ({worker}: {model})' for worker, model in spec['agent_models'].items())
        out(f'their model: {settings.model or own}{others}; their reasoning effort: {settings.reasoning_effort or own}')
        source = record.get('source')
        if spec['continued']:
            out("the team goes on from the task's Gitea repository and its shared context")
        elif source:
            out(f"the team's repository starts from {source['path']} at {source['head'][:12]}"
                + (f' ({source["uncommitted"]} uncommitted change(s) there are not part of it)'
                   if source.get('uncommitted') else ''))
            if source.get('lfs'):
                out('its files in Git LFS are pointer files for the team, which is told to leave them alone')
        else:
            out("the team's repository starts empty")
        return follow_start(run, process)
    except KeyboardInterrupt:
        starting.close()
        return give_up_start(run, process)


def follow_start(run: Run, process: subprocess.Popen) -> int:
    """Say how the run's start goes, until its team is at work (or it could not be started)."""
    deadline, shown = time.monotonic() + START_SECONDS, None
    while time.monotonic() < deadline:
        status = run.status()
        state, phase = status.get('state'), status.get('phase')
        if phase and phase != shown and state not in ENDED and status.get('pid'):
            shown = phase
            out(f'  {phase}')
        if state == RUNNING:
            out(f'the team is at work. Repository: {Gitea().public_url}/{run.spec["org"]}/{run.spec["repository"]}')
            for line in services(run):
                out(line)
            out(f'run files: {run.dir}')
            if detect_harness():
                out('before you wait: send the user a message with the two links above. They do not see what this command prints')
            out(f'wait for it with: agensh wait {run.spec["task"]} --timeout 540')
            return 0
        if state in ENDED:
            out(f'the run did not start: {status.get("reason") or phase}')
            out(f'log: {run.logs / "supervisor.log"}')
            return 1
        if process.poll() is not None and state not in ENDED:
            # It was killed: what it had started by then is stopped, and the run gets its result.
            from .supervisor import recover
            recover(run)
            continue
        time.sleep(0.5)
    out(f'the run is still starting after {START_SECONDS}s: `agensh status {run.spec["task"]}` says where it is')
    return STILL_RUNNING


def give_up_start(run: Run, process: subprocess.Popen | None) -> int:
    """Ctrl-C at `agensh start` ends the run it was starting, as `agensh stop` does: the run's own process is
    in a session of its own, where the Ctrl-C does not reach it."""
    reason = 'Ctrl-C at `agensh start`'
    out('\ninterrupted: the start is given up')
    if process is None:
        if run.exists():
            # Its process may be there already, not yet on record here: it finds the request.
            ask_to_stop(run, reason)
            run.set_status(state=STOPPED, phase=reason, reason=reason, ended_ms=now_ms())
        return INTERRUPTED
    try:
        end_run(run, reason, STOP_SECONDS)
    except KeyboardInterrupt:
        out(f'\nthe run is still ending: `agensh wait {run.spec["task"]}` waits for it')
    return INTERRUPTED


# ---- wait, status, result, stop

def services(run: Run) -> list[str]:
    """The two servers of a run that is going, asked now: where each is, whether it answers, and the link with
    which the user signs in to look at it (signin.py)."""
    gitea, chat = Gitea(), read_json(run.dir / 'mattermost.json') or {}

    def server(name: str, url: str, answers: bool, kept: str, link: str | None) -> list[str]:
        return [f'{name}: {url} ({"running" if answers else "NOT ANSWERING"}; {kept})',
                *([f'  sign in, the account is filled in: {link}'] if link and answers else [])]

    link = gitea.signin_link(f'{run.spec["org"]}/{run.spec["repository"]}')
    lines = server('Gitea', gitea.public_url, gitea.running(),
                   'stays up between tasks' if gitea.managed else 'your own', link)
    if gitea.managed and not link:
        lines.append('  sign in as its administrator: `agensh gitea status` says where the password is')
    if chat.get('url'):
        answers = http('GET', chat['url'] + '/api/v4/system/ping', timeout=5)[0] == 200
        link = signin.mattermost_link(chat)
        lines += server('Mattermost', chat['url'], answers, 'this run\'s own, gone when it ends', link)
        if answers and not link and chat.get('admin_user'):
            lines.append(f'  sign in as {chat["admin_user"]}; the password is in {run.dir / "mattermost.json"}')
    return lines


def headline(run: Run) -> str:
    """A run in one line: its task, how it is and for how long it has been going, what it is doing, and its
    name. What comes first is what is left of the line where it is cut to a terminal's width."""
    status, spec = run.status(), run.spec
    state = run.state()
    line = f'task {spec["task"]}: {state}'
    started = spec.get('start_ms')
    if started and state not in ENDED:
        line += f', {int((now_ms() - started) / 60000)} min in'
    if status.get('phase'):
        line += f' — {status["phase"]}'
    return f'{line} (run {run.name})'


def agents_of(run: Run) -> list[dict]:
    """The run's agents, for its bar; none when they cannot be read this once (the bar is for the eye, and
    what a command says of a run does not depend on it)."""
    try:
        return bar.agents(run)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        sys.stderr.write(f'agensh: the agents of {run.name} could not be listed: {type(error).__name__}: {error}\n')
        return []


def describe(run: Run) -> str:
    """Where a run is: its line, its agents' bar (what each has claimed, and the tokens it has used), and
    the newest of what the team wrote on the shared board."""
    lines = [headline(run)]
    if run.state() not in ENDED and run.out_of_sight(run.status()):
        lines.append('  (its supervisor runs where this command cannot see processes: the state is as it last wrote it)')
    lines += bar.render(agents_of(run), bar.width_of(sys.stdout), **bar.style(sys.stdout))
    notes = results.board_notes(run)
    if notes:
        lines.append(f'  shared board: {len(notes)} notes this run; the newest:')
        lines += [f'    {note["label"]} {note["type"]} ({note["worker"]}): {bar.clean(note["text"])[:160]}' for note in notes[-5:]]
    return '\n'.join(lines)


def print_result(run: Run) -> None:
    # A result whose repository could not be read as the run ended is read and delivered now.
    result = results.collect_again(run, Gitea())
    if result is None:
        status = run.status()
        out(f'task {run.spec["task"]} (run {run.name}): {run.state()}: {status.get("reason") or status.get("phase")}')
        out(f'there is no result on record; the log is {run.logs / "supervisor.log"}')
        return
    out(results.render(result))


def state_now(run: Run, shown: bar.Shown) -> str:
    """The state of a run a command waits for. One that has lost its supervisor is ended here, with what it
    left: what is said of that is not written into the bar."""
    if run.abandoned():
        shown.clear()
    return settle(run).state()


def idle_text(run: Run, idle: dict) -> str:
    """What whoever launched the team is told when it stands still without having ended (Supervisor.note_idle): what
    each worker that is left said last, where to look, and what there is to do."""
    task, seconds = run.spec['task'], float(run.spec.get('idle_seconds') or 0)
    lines = ['', 'THE TEAM STANDS STILL, AND THE RUN HAS NOT ENDED: every worker that is left has ended its turn without '
             f'retiring, and nothing had happened for {max(0, idle["at_ms"] - idle["since_ms"]) // 1000} seconds. The workers '
             'have been asked why, and are asked again, later each time. What each had said last:']
    said = {message['agent']: message['text'] for message in bar.messages(run)}
    for row in {row['slot']: row for row in agents_of(run) if row['slot'] in idle['left']}.values():
        lines.append(f'  {row["name"]}{" (has retired since)" if row["state"] == "retired" else ""}: '
                     + (bar.clip(bar.clean(said.get(row['name'], '')), IDLE_CHARS) or '(nothing)'))
        if idle['jobs'].get(row['slot']):
            lines.append('    it has a command running in the background: process '
                         + ', '.join(str(pid) for pid in idle['jobs'][row['slot']]))
    by_itself = (f' If nothing happens it ends by itself, {seconds / 60:g} minutes after the last worker stopped.'
                 if seconds and not idle['jobs'] else '')
    return '\n'.join(lines + [
        f'Find out what happened before you wait again: `agensh messages {task}` prints all that the workers said, also '
        f'to that question, and their sessions are recorded in {run.trajectories}. Then:',
        '- they go on, or retire: wait again.',
        f'- a worker waits for an answer, or has misunderstood what is left: `agensh tell {task} "<what is to be done>"`, and '
        'wait again.',
        f'- the task is done: `agensh stop {task}` ends the run now, with what is on the team\'s main as its result.' + by_itself])


def failing_text(run: Run, failing: dict) -> str:
    """What whoever launched the team is told when errors have stopped workers (Supervisor.note_failing): what the harness of
    each said, where to look, and what there is to do."""
    task, prefix = run.spec['task'], f'{run.spec["org"]}-'
    names = {slot: slot.removeprefix(prefix) for slot in failing['workers']}
    names.update({row['slot']: row['name'] for row in agents_of(run) if row['slot'] in names})
    one = next(iter(names))
    return '\n'.join([
        '', ('AN AGENT IS STOPPED BY AN ERROR' if len(names) == 1 else f'{len(names)} AGENTS ARE STOPPED BY ERRORS')
        + ', AND THE RUN HAS NOT ENDED. What the harness said:', *(f'  {names[slot]}: {bar.clip(bar.clean(error), IDLE_CHARS)}' for slot, error in failing['workers'].items()),
        'The turn of each is tried again by itself, after a longer wait each time, five minutes at most. Find out what is wrong '
        f'before you wait again: {run.acp / one / "notices.jsonl"} has all that the harness of {names[one]} said of itself, and '
        f'{run.logs / f"{one}.bridge.log"} what the harness printed. Then:',
        '- it passes by itself (a provider that is busy, a limit that is lifted soon): wait again.',
        '- only the user can mend it (a login that has run out, a budget that is spent, a model that they may not use): tell '
        'them, with what the harness said. The workers go on by themselves once it is mended.',
        f'- it is about one worker\'s session (a request that is refused, or too long): `agensh tell {task} "<what is to be done>"`, or '
        f'`agensh add {task} 1` for a new one and `agensh remove {task} {names[one]}`.',
        f'- the team cannot go on: `agensh stop {task}` ends the run, with what is on the team\'s main as its result.'])


def cmd_wait(args) -> int:
    run = resolve_run(args.task)
    deadline = time.monotonic() + max(0.0, float(args.timeout))
    # The team's agents while the command waits: what each has claimed, and the tokens it has used.
    shown = bar.Shown(run, headline)
    told, idle = read_json(run.idle_told_file), None
    said, failing = read_json(run.failing_told_file), None
    try:
        while True:
            state = state_now(run, shown)
            idle = read_json(run.idle_file) if state == RUNNING else None
            if idle and idle['number'] == told:
                idle = None
            failing = read_json(run.failing_file) if state == RUNNING else None
            if failing and failing['number'] == said:
                failing = None
            if state in ENDED or idle or failing or time.monotonic() >= deadline:
                break
            shown.show()
            time.sleep(min(shown.seconds, max(0.1, deadline - time.monotonic())))
    finally:
        shown.close()
    if state in ENDED:
        print_result(run)
        return 0 if state in (DONE, STOPPED) else 1
    out(describe(run))
    if idle or failing:
        # What stops a worker goes first: a team that stands still beside it is said by the next `agensh wait`.
        out(failing_text(run, failing) if failing else idle_text(run, idle))
        try:
            write_json(run.failing_told_file if failing else run.idle_told_file, (failing or idle)['number'], 0o644)
        except OSError as error:        # said again by the next `agensh wait`, then
            out(f'(that this was said could not be written down: {error})')
        return AGENTS_FAILING if failing else TEAM_IDLE
    out(f'still working: run `agensh wait {run.spec["task"]} --timeout {int(float(args.timeout))}` again')
    return STILL_RUNNING


def cmd_watch(args) -> int:
    run = resolve_run(args.task)
    shown = bar.Shown(run, headline)
    try:
        while True:
            state = state_now(run, shown)
            shown.show(last=state in ENDED)
            if state in ENDED:
                break
            time.sleep(shown.seconds)
    finally:
        shown.close(keep=True)
    status = run.status()
    out(f'the run has ended ({state}): {status.get("reason") or status.get("phase")}')
    out(f'result: agensh result {run.spec["task"]}')
    return 0 if state in (DONE, STOPPED) else 1


def cmd_messages(args) -> int:
    """What the agents of a task said, whole: in every run of it, or in the one that is named."""
    task = Task(args.task) if args.task and Task(args.task).exists() else None
    runs = [Run(name) for name in task.record().get('runs') or []] if task else [find_run(args.task)]
    found = [dict(message, run=run.name) for run in runs if run.exists() for message in bar.messages(run)]
    if args.json:
        out(json.dumps([dict(run=message['run'], worker=message['worker'], agent=message['agent'],
                             at=results.when(message['at_ms']), text=message['text']) for message in found], indent=2))
        return 0
    if not found:
        out('no message of its agents is on record')
    for message in found:
        moment = datetime.datetime.fromtimestamp(message['at_ms'] / 1000)
        lines = [bar.clean(line) for line in message['text'].splitlines()]
        out(f'{moment:%Y-%m-%d %H:%M:%S} [worker {bar.clean(message["worker"])}]: ' + '\n    '.join(lines))
    return 0


def started_from(run: Run, sessions: list[str] | None) -> bool:
    """Whether the run was started from one of the harness sessions of these ids (any run, when none is
    named). A run that was started from no session, in a terminal, is none of theirs."""
    if not sessions:
        return True
    try:
        started = run.spec.get('session')
    except Failure:
        return False
    return isinstance(started, dict) and bool({started.get('id'), started.get('window')} & set(sessions))


def status_line() -> int:
    """The bars of the runs that were started from one session, for the interface that runs this command for
    its status line and says on standard input which session that is (Copilot). Nothing, where there is
    none, or where something goes wrong: this is run every few seconds, in every session."""
    try:
        given = json.loads(sys.stdin.read(1 << 20))
        sessions = [name for name in (given.get('session_id'), session_window()) if name]
        runs = [run for run in running() if started_from(run, sessions)] if sessions else []
        lines = bar.status_line(runs, headline) if runs else []
        for run in runs:
            bar.note_drawn(run)
    except (Failure, OSError, ValueError, KeyError, TypeError, AttributeError):
        return 0
    if lines:
        out('\n'.join(lines))
    return 0


def cmd_bar(args) -> int:
    """The agents of every run that is going, and nothing else: read again and again by an interface that
    shows them (the band of the Claude Code skill, which names its session: it is shown the runs that were
    started from it, and no other session's). It changes nothing: a run that has lost its supervisor is
    left for the next command that is about it."""
    if args.status_line:
        return status_line()
    if args.mcp:
        from . import footer
        return footer.serve(lambda session: sorted((run for run in running() if started_from(run, [session])),
                                                   key=lambda run: float(run.spec.get('start_ms') or 0)))
    runs = [run for run in running() if started_from(run, args.session)]
    going = []
    for run in runs:
        try:
            going.append(bar.record(run, headline(run)))
        except (Failure, OSError, ValueError, KeyError, TypeError):
            pass  # a run whose files are being written: it is there at the next reading
    if args.json:
        for run in runs if args.session else ():
            bar.note_drawn(run)
        out(json.dumps(dict(home=str(paths.home()), runs=going)))
        return 0
    printed = 0
    for run in runs:
        try:
            lines = [headline(run), *bar.render(agents_of(run), bar.width_of(sys.stdout), **bar.style(sys.stdout))]
        except (Failure, OSError, ValueError, KeyError, TypeError):
            continue  # as above
        out(('\n' if printed else '') + '\n'.join(lines))
        printed += 1
    if not printed:
        out('no run that was started from there is going' if args.session else 'no run is going')
    return 0


def cmd_status(args) -> int:
    run = resolve_run(args.task)
    if args.json:
        out(json.dumps(dict(run.status(), state=run.state(), run=run.name, task=run.spec['task'],
                            agents=agents_of(run)), indent=2))
    else:
        out(describe(run))
        if run.state() in ENDED:
            out(f'result: agensh result {run.spec["task"]}')
        else:
            for line in services(run):
                out(line)
    return 0


def cmd_result(args) -> int:
    run = resolve_run(args.task)
    state = run.state()
    if state not in ENDED:
        out(describe(run))
        out('the run has not ended: there is no result yet')
        return STILL_RUNNING
    if args.json:
        out(json.dumps(results.collect_again(run, Gitea()) or dict(state=state, reason=run.status().get('reason')),
                       indent=2))
    else:
        print_result(run)
    return 0 if state in (DONE, STOPPED) else 1


def cmd_stop(args) -> int:
    if os.environ.get('AGENSH_WORKER') == '1':
        raise Failure('a worker does not stop a run: the user does')
    run = resolve_run(args.task)
    if run.status().get('state') in ENDED:
        # Ended by its supervisor, which leaves nothing running; what is found all the same is stopped.
        left = kill_tagged(RUN_TAG, run.name, grace=2)
        out(f'task {run.spec["task"]} is not running (run {run.name}: {run.state()})'
            + (f'; {left} process(es) it had left were stopped' if left else ''))
        return 0
    return end_run(run, args.reason or 'the user asked for it', float(args.timeout), args.now)


def ask_to_stop(run: Run, reason: str) -> None:
    write_json(run.stop_file, dict(mode='finalize', by='user', reason=reason, at_ms=now_ms()), 0o644)


def end_run(run: Run, reason: str, seconds: float, now: bool = False) -> int:
    """Ask a run that is going to end, and wait up to `seconds` for its result."""
    # The request comes first: a supervisor that has not said yet where it is finds it when it begins.
    ask_to_stop(run, reason)
    out(f'stopping task {run.spec["task"]}: the workers are stopped and the result is collected')
    deadline, signalled = time.monotonic() + seconds, False
    while time.monotonic() < deadline:
        if settle(run).state() in ENDED:
            print_result(run)
            return 0
        # The supervisor reads the request while it looks after the team, and between the steps of a start.
        # One that is starting the run is signalled as well, as --now signals one at any time: the step that
        # is under way is given up.
        supervisor = run.supervisor()
        if not signalled and supervisor is not None and (now or run.status().get('state') == STARTING):
            signalled = True
            try:
                os.kill(supervisor, signal.SIGTERM)
            except ProcessLookupError:
                pass  # it has just ended: how, is found above
        time.sleep(0.5)
    out(f'the run is still ending: `agensh wait {run.spec["task"]}` waits for it')
    return STILL_RUNNING


def cmd_tasks(args) -> int:
    gitea = Gitea()
    listed = []
    for task in tasks():
        record = task.record()
        last = task.last_run()
        # A task is in the Gitea it was made in: another than tasks go to now is named by what the task recorded.
        base = gitea.public_url if record.get('gitea') in (None, gitea.identity) else \
            ('the skill\'s own Gitea (`agensh gitea use --managed`)' if record['gitea'] == 'managed' else record['gitea'])
        listed.append(dict(
            task=task.name, organization=record.get('org'),
            repository=f'{base}/{record.get("org")}/{record.get("repository")}',
            runs=len(record.get('runs') or []),
            state=last.state() if last and last.exists() else 'the last run\'s record was removed' if last else 'never run',
            last_run=last.name if last else None, started_from=(record.get('source') or {}).get('path')))
    if args.json:
        out(json.dumps(listed, indent=2))
        return 0
    if not listed:
        out('no task yet')
        return 0
    for entry in listed:
        out(f'{entry["task"]}: {entry["state"]}, {entry["runs"]} run(s); {entry["repository"]}'
            + (f'; started from {entry["started_from"]}' if entry['started_from'] else ''))
    out(f'Gitea: {gitea.public_url} (`agensh gitea status` says how to sign in)')
    return 0


# ---- tell

def going_run(name: str, options: str = '', then: str = '') -> Run:
    """The run of a task whose team works. For one that has ended it says how to go on with the task, with
    which `options` and what beside them."""
    run = resolve_run(name)
    task, state = run.spec['task'], run.state()
    if state in ENDED or state == FINISHING:
        raise Failure(f'task {task} is ' + ('being ended' if state == FINISHING else f'not running (run {run.name}: {state})')
                      + f': go on with it with `agensh start --task {task} --continue{options}`{then}')
    return run


def cmd_tell(args) -> int:
    if os.environ.get('AGENSH_WORKER') == '1':
        raise Failure('a worker does not speak for the user: write to the team in its chat, or on its board')
    text = read_text('message', args.file, args.message).strip('\r\n')
    if len(text) > POST_CHARS:
        raise Failure(f'the message has {len(text)} characters, and a post in the team\'s chat holds {POST_CHARS}: put '
                      'what is long into a file, and say in the message where it is')
    run = going_run(args.task, then=' and this as its request')
    post = tell(run, text, later=not args.once)
    if post is None:
        out(f'the team of task {run.spec["task"]} is still being started: every worker gets the message with its kickoff')
        return 0
    return follow_message(run, post, float(args.timeout))


def tell(run: Run, text: str, later: bool = True) -> dict | None:
    """Give a running team a message of the user's. It is first added to what a kickoff carries, for every
    worker that begins from now on, and then posted in the team's channel, marked with its heading there:
    each worker's router takes it from there, ends the turn its worker is in and begins the next one with it
    (core/mini-router). Returns the post; None where there is no chat yet, and so no kickoff was sent. Without
    `later` it is for the workers that are there now, and no kickoff carries it."""
    with (run.control / '.tell.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        request = (run.task.requests / f'{run.name}.md').read_text(encoding='utf-8')
        earlier = [(heading, said) for heading, said in read_json(run.messages_file) or []]
        at = datetime.datetime.now().replace(microsecond=0)
        while (heading := f'## A later message from the user to the whole team ({at})') in dict(earlier):
            at += datetime.timedelta(seconds=1)

        def record(messages: list[tuple[str, str]]) -> None:
            write_json(run.messages_file, messages)
            write_text(run.request_file, task_brief(request, messages))
            write_text(run.kickoff_brief, kickoff_brief(request, run.request_file, messages))

        if later:
            record([*earlier, (heading, text)])
        channel = ((read_json(run.clock_file) or {}).get('mattermost') or {}).get('channel_id')
        if not channel:
            if not later:
                raise Failure('the message was not sent: no worker is there yet')
            return None
        try:
            return post_as_administrator(run, dict(channel_id=channel, message=text, props=dict(agensh_tell=heading)))
        except Failure as error:
            if later:
                record(earlier)
            raise Failure(f'the message was not sent: {error}') from None


def post_as_administrator(run: Run, post: dict) -> dict:
    # Under an id of its own: one that is sent again because the answer to it was lost is not posted twice.
    post = dict(post, pending_post_id=secrets.token_hex(13))
    for wait in (1, 3, None):
        try:
            chat = read_json(run.dir / 'mattermost.json') or {}
            if not chat.get('url'):
                raise Failure('the run has no chat any more')
            status, _, headers = http('POST', chat['url'] + '/api/v4/users/login',
                                      dict(login_id=chat['admin_user'], password=chat['admin_password']))
            if status != 200 or not headers.get('Token'):
                raise Failure(f'the chat administrator could not log in (HTTP {status})')
            return Api(chat['url'] + '/api/v4', 'Bearer ' + headers['Token'], 'Mattermost').call('POST', '/posts', post)
        except Failure:
            if wait is None:
                raise
            time.sleep(wait)


def without_message(run: Run, post: dict) -> tuple[int, int, dict[str, str]]:
    """Which workers have a message: how many of those that are left were given it, how many were not started
    yet and get it with their kickoff, and the others, each with why, as far as that is known."""
    status, rows = run.status(), {}
    try:
        connection = sqlite3.connect(f'file:{run.task.database}?mode=ro', uri=True, timeout=10)
        try:
            rows = {slot: row for slot, *row in connection.execute(
                'SELECT agent, sent_at, state, last_error FROM events WHERE dedup_key = ?', (f'user-message:{post["id"]}',))}
        finally:
            connection.close()
    except sqlite3.Error:
        pass  # it is being written: read again the next time
    given, later, waiting = 0, 0, {}
    for slot in run.slots:
        identity = read_json(run.identities / slot / 'current.json') or {}
        worker = (status.get('workers') or {}).get(slot) or {}
        if identity.get('retired') or worker.get('state') == 'closed':
            continue
        sent, state, error = rows.get(slot) or (None, None, None)
        # One that took a retired worker's place since has it from its kickoff: its router takes in no earlier post.
        if sent is not None or (identity.get('wake_created_at') or 0) > post['create_at']:
            given += 1
        elif state is None and worker.get('state') == 'not started' and (status.get('updated_ms') or 0) > post['create_at']:
            later += 1
        else:
            waiting[slot] = str(error or worker.get('error') or (
                'its router has not taken the message in' if state is None else 'its turn has not ended'))[:300]
    return given, later, waiting


def follow_message(run: Run, post: dict, seconds: float) -> int:
    """Wait until every worker that is left has the message, and say so, or who has not and why."""
    deadline = time.monotonic() + seconds
    while True:
        given, later, waiting = without_message(run, post)
        ended = settle(run).state() in ENDED
        if ended or not waiting or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    if ended or not given + later + len(waiting):
        out('the run ended before every worker had the message' if ended else 'no worker is left: the run is ending')
        return 1
    out(f'{given} of {given + len(waiting)} workers have the message'
        + (f'; {later} not started yet will have it with the kickoff' if later else ''))
    for slot, why in waiting.items():
        out(f'  {slot} not yet: {why}')
    return STILL_RUNNING if waiting else 0


# ---- add, remove

def cmd_add(args) -> int:
    if os.environ.get('AGENSH_WORKER') == '1':
        raise Failure('a worker does not change the team: the user does')
    if args.number < 1:
        raise Failure('the number of agents to add is 1 or more')
    run = going_run(args.task, ' --workers <n>')
    return follow_change(run, dict(number=args.number), float(args.timeout), 'being started',
                         lambda worker: worker.get('state') not in (None, 'not started'))


def cmd_remove(args) -> int:
    if os.environ.get('AGENSH_WORKER') == '1':
        raise Failure('a worker does not change the team: the user does')
    run = going_run(args.task, ' --workers <n>')
    workers = list(dict.fromkeys(slot_named(run, name) for name in args.worker))
    return follow_change(run, dict(workers=workers), float(args.timeout), 'being stopped', lambda worker: 'left' in worker)


def slot_named(run: Run, name: str) -> str:
    """The worker the user means: by the name the bars show, by its number, or by its worker ID. An agent that
    took a retired one's place stands for the place."""
    prefix = f'{run.spec["org"]}-'
    wanted = f'worker{int(name)}' if name.isdecimal() else name.removeprefix(prefix)
    for slot in run.slots:
        if slot == prefix + wanted:
            return slot
    for agent in agents_of(run):
        if wanted == agent['name']:
            return agent['slot']
    raise Failure(f'there is no worker {name} in the team of task {run.spec["task"]}: '
                  + ', '.join(slot.removeprefix(prefix) for slot in run.slots))


def follow_change(run: Run, request: dict, seconds: float, doing: str, done) -> int:
    """Ask the run's supervisor for a change of the team, wait until it is `done` with each worker that it is
    about, and say what came of it."""
    file, deadline, prefix = changes.ask(run, **request), time.monotonic() + seconds, f'{run.spec["org"]}-'
    workers, waiting = {}, None
    while True:
        answer = read_json(file) or {}
        status, ended = run.status(), settle(run).state() in ENDED
        if 'refused' in answer:
            file.unlink(missing_ok=True)
            raise Failure(answer['refused'])
        if 'taken' in answer:
            workers = {name: (status.get('workers') or {}).get(name) or {} for name in answer['taken']}
            waiting = [name for name, worker in workers.items() if not done(worker)]
        if ended or waiting == [] or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    file.unlink(missing_ok=True) if 'taken' in answer or ended else None
    failed = False
    for name, worker in workers.items():
        name = name.removeprefix(prefix)
        if prefix + name in waiting:
            continue
        if worker.get('error'):
            failed = True
            out(f'{name} could not be started: {worker["error"]}')
        elif 'left' in worker:
            out(f'{name} is removed; ' + ('what it had not merged:' if worker['left'] else 'it had nothing that is not merged'))
            for line in worker['left']:
                out(f'  - {line}')
        elif worker.get('state') == 'closed':
            failed = True
            out(f'{name} was not started: ' + ('the run has ended' if ended else 'it has left already'))
        else:
            out(f'{name} is started')
    if ended and waiting != []:
        raise Failure('the run ended before ' + (', '.join(name.removeprefix(prefix) for name in waiting) + ' was done with'
                                                 if waiting else 'the request was taken'))
    if waiting is None or waiting:
        out((f'{", ".join(name.removeprefix(prefix) for name in waiting)} still {doing}' if waiting else
             'the request has not been taken yet: the run is still being started')
            + f': `agensh status {run.spec["task"]}` shows when that is done')
    out(describe(run))
    return 1 if failed else STILL_RUNNING if waiting is None or waiting else 0


# ---- gitea, doctor

def cmd_gitea(args) -> int:
    if os.environ.get('AGENSH_WORKER') == '1' and args.action != 'status':
        raise Failure('a worker does not change the Gitea that its team works in: the user does')
    gitea = Gitea()
    # A run that is going has its repository, its accounts and its workers' sessions in the Gitea it began
    # with: that Gitea is not stopped, moved or changed for another under it.
    going = [run.spec['task'] for run in running()]
    busy = (f'task {", ".join(going)} is running: wait for it or stop it first (`agensh stop <task>`)'
            if going and not args.force else None)
    if args.action == 'start':
        if any(value is not None for value in (args.host, args.port, args.root_url)):
            if args.root_url is not None:
                # Before it is saved: an address that is none would fail this start and every later one.
                from .gitea import check_address
                args.root_url = check_address(args.root_url, '--root-url')
            if not gitea.managed:
                raise Failure(f'the tasks go to a Gitea of yours, {gitea.url}, whose address is not set here: '
                              '`agensh gitea use --managed` goes back to the skill\'s own')
            if busy:
                raise Failure(f'Gitea is not given another address now: {busy}')
            if gitea.pid() is not None:
                raise Failure('Gitea is running: stop it (`agensh gitea stop`) before giving it another address')
            earlier = paths.load_config()
            gitea.use_managed(args.host, args.port, args.root_url)
            gitea = Gitea()
            if args.port is not None and gitea.port_taken():
                paths.save_config(earlier)
                raise Failure(f'port {args.port} is taken by something else: give Gitea another')
        said = gitea.renew(going=bool(going))
        if said:
            out(said)
        gitea.start(foreground=args.foreground)
    if args.action == 'stop':
        if busy:
            raise Failure(f'Gitea is not stopped now: {busy}, or pass --force (the run then starts Gitea again)')
        out('Gitea stopped' if gitea.stop() else 'Gitea was not running')
        return 0
    if args.action == 'use':
        if busy:
            raise Failure(f'tasks are not sent to another Gitea now: {busy}')
        if args.managed:
            gitea.use_managed()
            out("tasks go to the skill's own Gitea again")
            return 0
        if not args.url:
            raise Failure('`agensh gitea use` takes --url <address> and --token-file <file> (or AGENSH_GITEA_TOKEN), '
                          'or --managed')
        token = os.environ.get('AGENSH_GITEA_TOKEN', '')
        if args.token_file:
            try:
                token = Path(args.token_file).expanduser().read_text().strip()
            except OSError as error:
                raise Failure(f'the token file cannot be read: {error}') from None
        if not token:
            raise Failure('give an administrator\'s token: --token-file <file>, or AGENSH_GITEA_TOKEN')
        stops = gitea.managed and gitea.pid() is not None
        user = gitea.use(args.url, token)
        out(f'tasks go to {args.url.rstrip("/")} as its administrator {user["login"]}')
        if stops:
            out("the skill's own Gitea was stopped; its tasks are kept, and `agensh gitea use --managed` goes back to it")
        return 0
    status = gitea.status()
    if args.json:
        out(json.dumps(status, indent=2))
        return 0
    out(f'Gitea: {status["public_url"]} ({gitea.state()}; '
        + ("the skill's own" if status['managed'] else "the user's own") + ')')
    if status['managed']:
        out(f'  its data: {status["directory"]}')
    if status.get('admin'):
        record = read_json(status['admin_file']) or {}
        out(f'  administrator: {status["admin"]}'
            + (f'; password: {record["password"]}' if args.show_password and record.get('password')
               else f'; the password is in {status["admin_file"]} (`agensh gitea status --show-password` prints it)'
               if record.get('password') else ''))
        link = gitea.signin_link() if status['running'] else None
        if link:
            out(f'  sign in, the account is filled in: {link}')
        out('  signed in as the administrator, every task\'s repository is under its organization: '
            f'{status["public_url"]}/<task>/main')
    return 0


def cmd_doctor(args) -> int:
    from .install import check
    install = paths.Install()
    problems = check(install)
    out(f'agensh {__version__}; home {paths.home()}; app {paths.ROOT}')
    out('installation: ' + ('ok' if not problems else 'NOT usable'))
    for problem in problems:
        out(f'  {problem}')
    version = git_version()
    out('Git: ' + ('.'.join(map(str, version)) if version else 'not installed'))
    module = harness_module()
    for harness in HARNESSES:
        binary = module.harness_binary(harness)
        out(f'{HARNESS_NAMES[harness]}: {binary or "not installed"}')
    detected = detect_harness()
    out(f'this session: {HARNESS_NAMES[detected] if detected else "no harness detected (pass --harness to start)"}')
    gitea = Gitea()
    state = gitea.state()
    out(f'Gitea: {gitea.public_url} ({state + "; `agensh start` starts it" if state == "not running" else state})')
    return 1 if problems else 0


def cmd_supervise(args) -> int:
    from .supervisor import supervise
    return supervise(args.name)


# ---- the command line

def parser() -> argparse.ArgumentParser:
    top = argparse.ArgumentParser(prog='agensh', description=__doc__,
                                  formatter_class=argparse.RawDescriptionHelpFormatter)
    top.add_argument('--version', action='version', version=f'agensh {__version__}')
    commands = top.add_subparsers(dest='command', metavar='<command>')
    named = "the task, or one run of it (default: the one that is running, else the last one)"
    data = 'print it as JSON'

    start = commands.add_parser('start', help='start a run of a task: its services, its workers and their kickoff',
                                description='Start a run of a task. Returns once the team is at work; Ctrl-C before that '
                                'ends the run, as `agensh stop` does.')
    start.add_argument('--task', help='the task\'s name: lower-case letters, digits and hyphens, at most 32')
    start.add_argument('--task-id', help="the id the skill pack's settings for one task are looked up by "
                       '(`config.for_task`), when it is not the task\'s name: a benchmark\'s own id of its task')
    start.add_argument('--continue', dest='continue_task', action='store_true',
                       help='go on with an earlier task: its Gitea repository and shared context are kept')
    start.add_argument('--request-file', help='the file that holds the user\'s request (`-`: standard input)')
    start.add_argument('--request', help='the user\'s request, as text')
    start.add_argument('--harness', choices=HARNESSES, help='the harness the workers run (default: the one this '
                       'command is called from)')
    start.add_argument('--workers', type=int, help='the team\'s size (default: 4, or `default_workers` in the '
                       'home\'s config.json)')
    begins = start.add_mutually_exclusive_group()
    begins.add_argument('--repo', help='the git repository the team\'s repository starts from, for a new task '
                        '(default: the one this directory is in)')
    begins.add_argument('--no-repo', action='store_true', help='start a new task from an empty repository')
    start.add_argument('--workspace-from', metavar='DIR', help="start each worker's checkout as a copy of this "
                       'checkout of the repository, not as a new clone: what is installed or built in it and '
                       "not committed (dependencies, build output) is then in every worker's own")
    start.add_argument('--lfs-pointers', action='store_true', help='start from a repository that keeps files in '
                       'Git LFS all the same: the team has pointer files in their place and is told to leave '
                       'them alone')
    start.add_argument('--hours', type=float, help='end the run after this many hours (default: no limit)')
    start.add_argument('--skills', action='append', help='skills to turn on besides the worker skill, by name '
                       '(comma-separated; agensh/skill/skill_pack.py lists them)')
    start.add_argument('--param', action='append', help='a skill parameter, name=value (repeatable)')
    start.add_argument('--model', help="the workers' model (default: the calling session's, else the "
                       "harness's own)")
    start.add_argument('--effort', help="the workers' reasoning effort (default: the calling session's, else "
                       "the harness's own)")
    start.add_argument('--no-web', action='store_true', help='leave the web tools out of the workers\' sessions')
    start.add_argument('--env', action='append', help='a variable for the team\'s processes, NAME=VALUE (repeatable)')
    start.add_argument('--worker-env', action='append', help="a variable for each worker's own processes, "
                       'NAME=VALUE with {worker} for the worker\'s name and {workspace} for its checkout '
                       '(repeatable): a per-worker key for a model proxy that meters by it, say')
    start.add_argument('--usage-url', help="where a model proxy reports the team's token use, for the "
                       'token_budget skill (core/proxy/model_proxy.py: http://<proxy>/usage)')
    start.add_argument('--skill-config', help='a skill pack, or a file that builds on one (default: agensh/skill/skill_pack.py)')
    start.add_argument('--prompts', action='append', help="a directory of prompts that take the place of the "
                       "skills' own texts where the pack has none of that name (repeatable)")
    start.add_argument('--wake-schedule', help='how far apart the workers start, such as 30:-60,3:61- '
                       '(seconds:first-last minute)')
    start.add_argument('--idle-minutes', type=float, default=3.0,
                       help='end the run, as done, when every worker that is left has ended its turn and nothing has '
                       'happened for this long (0: never; default 3)')
    start.add_argument('--stall-minutes', type=float, default=60.0,
                       help='end the run, as failed, when no worker has said or done anything for this long, or '
                       'none has got anything done for this long while prompts fail (0: never; default 60)')
    start.add_argument('--no-preflight', action='store_true', help='do not check first that the harness answers')
    start.add_argument('--direct-calls', action='store_true', help='have Copilot workers call a model provider of your own '
                       'directly, whatever it does not cache, and Copilot and Pi workers do without the pictures that your '
                       'configuration does not say the model takes')
    start.set_defaults(run=cmd_start)

    wait = commands.add_parser('wait', help='wait for a run to end; shows its agents meanwhile and prints its result',
                               description='Wait for a run to end and print its result. Meanwhile the run\'s agents '
                               'are shown, one line each, as `agensh watch` shows them. Exit status 0: it ended '
                               '(done or stopped); 3: still working after the timeout; 4: the team stands still '
                               'without having ended (every worker that is left has ended its turn, and nothing has '
                               'happened for five seconds; they are asked why), said then, and once more when that has '
                               'not helped; 5: errors have stopped one or more of its workers, said once for each; 1: it failed.')
    wait.add_argument('task', nargs='?', help=named)
    wait.add_argument('--timeout', type=float, default=540.0, help='seconds to wait (default 540)')
    wait.set_defaults(run=cmd_wait)

    status = commands.add_parser('status', help='where a run is: its agents, what each has claimed and the '
                                 'tokens it has used')
    status.add_argument('task', nargs='?', help=named)
    status.add_argument('--json', action='store_true', help=data)
    status.set_defaults(run=cmd_status)

    watch = commands.add_parser('watch', help='the run\'s agents, live, until the run ends (in a terminal)',
                                description='Show the agents of a run until the run ends, one line each: what the '
                                'agent has claimed on the shared board (`Exploring...` before its first claim, '
                                '`retired` once its session is over) and, at the right, the tokens it has used. An '
                                'agent that replaces a retired one gets a line of its own. In a terminal the '
                                'lines are drawn in place, with the agents\' newest messages in a box '
                                'below them; elsewhere they are printed again when they change. '
                                'Exit status as `wait`.')
    watch.add_argument('task', nargs='?', help=named)
    watch.set_defaults(run=cmd_watch)

    said = commands.add_parser('messages', help='what the agents of a task said, whole',
                               description='Print what the agents of a task said, the oldest first: the text a user of '
                               'each one\'s session would read between its tool calls. It is kept with the runs: also when no '
                               'team is at work.')
    said.add_argument('task', nargs='?', help='the task, for all its runs, or one run of it (default: the run that is '
                      'going, else the last one)')
    said.add_argument('--json', action='store_true', help=data)
    said.set_defaults(run=cmd_messages)

    told = commands.add_parser('tell', help='give every worker of a run a message from the user, now',
                               description='Give the team a message from the user: every worker is interrupted, whatever '
                               'it is doing, and goes on with its work with the message before it. A worker that '
                               'begins later has it with its kickoff. Waits until every worker has it. Exit '
                               'status 0: all have it; 3: not all have it yet, and which; 1: it was not sent, '
                               'or the run has ended.')
    told.add_argument('task', help='the task whose team is at work')
    message = told.add_mutually_exclusive_group(required=True)
    message.add_argument('message', nargs='?', help='the message, as text')
    message.add_argument('--file', help='the file that holds the message (`-`: standard input)')
    told.add_argument('--once', action='store_true', help='only for the workers that are there now: one that begins later '
                      'does not have it with its kickoff')
    told.add_argument('--timeout', type=float, default=TELL_SECONDS,
                      help=f'seconds to wait for every worker to have it (default {TELL_SECONDS})')
    told.set_defaults(run=cmd_tell)

    add = commands.add_parser('add', help='add agents to a team while it works',
                              description='Add agents to a running team. Each is a worker like the others, with the next '
                              'free number, and is started as they were, one after another; the others go on. Exit status '
                              '0: all are started; 3: not all yet, and which; 1: refused, or one could not be started.')
    add.add_argument('task', help='the task whose team is at work')
    add.add_argument('number', type=int, metavar='n', help='how many')
    remove = commands.add_parser('remove', help='remove agents from a team while it works',
                                 description='Remove agents from a running team, at once and whatever they are doing. '
                                 'Nobody takes their place, and what they had claimed is free. Says what each had not '
                                 'merged, and where that is. Exit status 0: all are gone; 3: not all yet, and which; 1: '
                                 'refused.')
    remove.add_argument('task', help='the task whose team is at work')
    remove.add_argument('worker', nargs='+', help='as the bars name it (worker5), its number (5) or its worker ID')
    for changed, command in ((add, cmd_add), (remove, cmd_remove)):
        changed.add_argument('--timeout', type=float, default=CHANGE_SECONDS,
                             help=f'seconds to wait until it is done (default {CHANGE_SECONDS})')
        changed.set_defaults(run=command)

    shown = commands.add_parser('bar', help='the agents of every run that is going, for an interface that shows them',
                                description='The agents of every run that is going, as `agensh status` shows a '
                                'run\'s. With --json: for an interface that draws the lines itself (the band of '
                                'the Claude Code skill reads it while a run is going). With --session: of the '
                                'runs that were started from that session of a harness, and of no other.')
    shown.add_argument('--json', action='store_true', help=data)
    shown.add_argument('--session', metavar='ID', action='append',
                       help='only the runs started from the harness session of this id (the id the harness gives '
                       'the commands it runs: Claude Code\'s CLAUDE_CODE_SESSION_ID, Codex\'s CODEX_THREAD_ID); '
                       'repeatable')
    shown.add_argument('--status-line', action='store_true',
                       help='the lines for the status line of an interface that gives this command its session as JSON '
                       'on standard input (Copilot: agensh/skill/status-line.sh)')
    shown.add_argument('--mcp', action='store_true',
                       help='be the provider of Codex\'s status line, until its input is closed (agensh/footer.py)')
    shown.set_defaults(run=cmd_bar)

    result = commands.add_parser('result', help='the result of a run that has ended')
    result.add_argument('task', nargs='?', help=named)
    result.add_argument('--json', action='store_true', help=data)
    result.set_defaults(run=cmd_result)

    stop = commands.add_parser('stop', help='stop a run: its workers are stopped and its result collected')
    stop.add_argument('task', nargs='?', help=named)
    stop.add_argument('--reason', help='why, for the record')
    stop.add_argument('--now', action='store_true', help='signal the run\'s supervisor as well as asking it '
                      '(a run that is still starting is signalled anyway)')
    stop.add_argument('--timeout', type=float, default=STOP_SECONDS,
                      help=f'seconds to wait for the run to end (default {STOP_SECONDS})')
    stop.set_defaults(run=cmd_stop)

    listed = commands.add_parser('tasks', help='every task, with its repository and its runs')
    listed.add_argument('--json', action='store_true', help=data)
    listed.set_defaults(run=cmd_tasks)

    gitea = commands.add_parser('gitea', help='the long-running Gitea that keeps every task\'s repository')
    gitea.add_argument('action', choices=('start', 'stop', 'status', 'use'))
    gitea.add_argument('--host', help='start: the address it listens on (default 127.0.0.1; 0.0.0.0 for every interface)')
    gitea.add_argument('--port', type=int, help='start: its port (default 3180)')
    gitea.add_argument('--root-url', help='start: the address users reach it at, when that is not http://<host>:<port>')
    gitea.add_argument('--foreground', action='store_true', help='start: run it in this process (for a service manager)')
    gitea.add_argument('--url', help='use: the address of a Gitea you run yourself')
    gitea.add_argument('--token-file', help='use: a file with an administrator\'s token of that Gitea')
    gitea.add_argument('--managed', action='store_true', help='use: go back to the skill\'s own Gitea')
    gitea.add_argument('--show-password', action='store_true', help='status: print the administrator\'s password')
    gitea.add_argument('--force', action='store_true', help='start, stop, use: do it although a run is going')
    gitea.add_argument('--json', action='store_true', help='start, status: print it as JSON')
    gitea.set_defaults(run=cmd_gitea)

    doctor = commands.add_parser('doctor', help='check the installation, the harnesses and Gitea')
    doctor.set_defaults(run=cmd_doctor)

    supervise = commands.add_parser('supervise')  # a run's own process (agensh start starts it)
    supervise.add_argument('name')
    supervise.set_defaults(run=cmd_supervise)

    commands.add_parser('help', help='this help').set_defaults(run=lambda args: top.print_help() or 0)
    return top


def main(argv: list[str] | None = None) -> int:
    top = parser()
    args = top.parse_args(argv)
    if not getattr(args, 'run', None):
        top.print_help()
        return 2
    if args.command != 'supervise':
        # A reader that has read enough (`agensh status | head`) ends the command quietly.
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
        # Where the locale's character set lacks what is written, it is replaced.
        with contextlib.suppress(AttributeError):
            sys.stdout.reconfigure(errors='replace')
        leave_session_directory()
        first_use(args)
    try:
        return int(args.run(args) or 0)
    except Failure as error:
        sys.stderr.write(f'agensh: {error}\n')
        return 1
    except KeyboardInterrupt:
        if args.command == 'start':
            sys.stderr.write('\nagensh: interrupted: nothing was started\n')
        elif args.command in ('wait', 'watch'):
            sys.stderr.write('\nagensh: the run goes on: `agensh stop` ends it\n')
        return INTERRUPTED
