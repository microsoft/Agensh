"""On the host, what every benchmark's runner does with Docker (tasks/README.md, "How a benchmark runs a
team"): it builds a task's team image, and for a run it starts the model proxy and the team's container,
follows the container and takes its output.

A run's team works in ONE container of the task's team image, as a team works on a user's system: the
agensh skill starts its Gitea, a new Mattermost and the shared context board inside the container and
launches the workers there, as processes of one unprivileged user. The image is built once for a task and a
harness, outside any worker: it is the same whatever the team's size. The container is on a network with no
route out (but for a task that has the Internet: run_team); the only other thing on it, beside the services a task
has, is the model proxy (core/proxy/model_proxy.py), which holds the gateway's credential, meters the team's tokens
and takes a model call with the run's own key alone. The container's entry point is the benchmark's own
(tasks/<benchmark>/team_entry.py, on tasks/common/entry.py); what it reads and writes is

    /run/agensh/config.json        the run's settings, as the runner wrote them (<out>/config.json)
    /run/agensh/skill_config.py    the run's skill configuration, when it is not the benchmark's pack
    /out                           what the run leaves: copied to <out>/ when the container ends

and beside it <out>/ gets run.json (the run's name, image and settings), team.log and proxy.log (what the
two containers printed) and usage/ (the proxy's token ledger, one line for every model call).

A runner that is interrupted (Ctrl-C, SIGTERM, a closed terminal) stops the team's container, takes its output
and removes the containers (end_on_signals, end_run).

AGENSH_DOCKER names the docker command when it is not `docker` (`sudo docker`, say).
"""

from __future__ import annotations

import fnmatch
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

if sys.version_info < (3, 11):
    sys.exit(f'the benchmarks\' runners need Python 3.11 or later, and this is {sys.version.split()[0]}: start them with a newer one')

ROOT = Path(__file__).resolve().parents[2]
DOCKER = shlex.split(os.environ.get('AGENSH_DOCKER') or 'docker')
HARNESSES = ('claude', 'codex', 'copilot', 'pi')
PROXY_PORT = 4180
PROXY_NAME = 'model-proxy'
PROXY_URL = f'http://{PROXY_NAME}:{PROXY_PORT}'
# Where a run's settings and its skill configuration are in the team's container.
CONFIG_PATH = '/run/agensh/config.json'
SKILL_CONFIG_PATH = '/run/agensh/skill_config.py'
# Nothing in a container of a team image gains privileges (a setuid program, an image's sudo rules): the
# team stays the unprivileged user it starts as.
ISOLATION = ('--security-opt', 'no-new-privileges')
# Where the proxy keeps its token ledger in its container.
USAGE_DIR = '/tmp/agensh-usage'
# Tools that ask a human; no one answers in a team run, so the proxy removes them from requests.
# (`message_user.`: as Codex names it for a model that it does not know.)
DISABLED_TOOLS = ('functions.request_user_input,functions.request_user_input_async,message_user.request_user_input,'
                  'request_user_input,request_user_input_async')
# The proxy's settings that one gateway needs and another does not (core/proxy/README.md): a run's proxy has them from
# the runner's environment.
PROXY_OPTIONS = ('UPSTREAM_STRIP_REASONING', 'UPSTREAM_RESPONSE_VERBOSITY', 'UPSTREAM_CODE_MODE_OUTPUT_TOKENS',
                 'UPSTREAM_RETRY_ATTEMPTS', 'UPSTREAM_CONNECT_TIMEOUT_SECONDS', 'UPSTREAM_KEEP_INSTRUCTIONS')
# What a pack may set of the sessions' limits. The harness has them from its settings in the container
# (`agensh start` reads the pack there, tasks/common/entry.py), and the proxy those it holds the requests to.
BUDGETS = ('prompt_tokens', 'output_tokens', 'tool_output_bytes', 'compact_fraction')
# After a run's time the team is stopped and its result exported: the container is given this long for it
# before it is stopped from outside, and then this long to end.
END_SECONDS = 1800
# How long the gateway's first answer may take, with the proxy's own tries.
ASK_SECONDS = 900
STOP_SECONDS = 600
# Docker may not say for a while what a container is doing (a busy or restarting daemon), while the team goes
# on in it: it is asked again for this long before the runner gives the run up.
UNANSWERED_SECONDS = 600
# How often a run's container is looked at.
POLL_SECONDS = 5
# The share of the Docker host's memory that containers have by their default limits (memory_limit).
HOST_SHARE = 0.8
# In a team image: the skill's Python, and the proxy.
PYTHON = '/opt/agensh/opt/venv/bin/python'
PROXY_SCRIPT = '/opt/agensh/app/core/proxy/model_proxy.py'
# So many model calls refused in a row at the end of a run's ledger, over this long at least: the gateway had
# stopped serving the team (a credential that ran out, a gateway that went away), and what the run did after
# is no measure of the team. A request the gateway found invalid (400) is the request's fault: it counts as
# neither served nor refused.
GATEWAY_LOST = 20
GATEWAY_LOST_SECONDS = 300
# Docker's first release whose bridge networks have the gateway mode `isolated`. An earlier one ignores the
# option (before 27) or refuses its value (27).
ISOLATED_SINCE = 28
# Set when the runner is told to end: every run under way stops its team and takes its output.
STOP = threading.Event()
# The runs under way (the calls of run_team that have not returned), and whether the main thread is in the
# ending of one: what a signal does depends on both (end_on_signals).
UNDER_WAY = dict(runs=0, main_ending=0, said=False)
UNDER_WAY_LOCK = threading.Lock()


class Interrupted(BaseException):
    """The runner was told to end while a run was under way. Like KeyboardInterrupt it is no Exception."""


def end_on_signals() -> None:
    """A runner that is told to end by a signal (SIGTERM; SIGHUP, when its terminal is closed) ends as on
    Ctrl-C: each run under way stops its team and takes the output. A runner's main() calls it once.

    The ending of a run is not broken off: a signal that comes while the main thread is in one, or while
    runs that were told to end are still ending, only notes that the runner is to end. A signal that is
    ignored when the runner starts stays ignored: that is how `nohup`, and a shell that starts a job in the
    background, keep a command running."""
    def end(number, _frame):
        first = not STOP.is_set()
        STOP.set()
        if UNDER_WAY['main_ending'] or (not first and UNDER_WAY['runs']):
            if not UNDER_WAY['said']:
                UNDER_WAY['said'] = True
                say(f'{signal.Signals(number).name}: the team is being stopped and its output taken, which is '
                    f'not broken off (up to {STOP_SECONDS // 60} minutes)')
            return
        raise KeyboardInterrupt(signal.Signals(number).name)
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(number) is not signal.SIG_IGN:
            signal.signal(number, end)


def told_to_end() -> None:
    """Raise what a signal that came during a run's ending did not raise then: the runner was told to end,
    and what it would do next is not begun."""
    if STOP.is_set():
        raise KeyboardInterrupt('told to end')


def say(text: str) -> None:
    """A line for the runner's output, written at once and without Python's buffer (a signal's handler may
    run in the middle of a `print`). An output that is gone is no reason to stop."""
    try:
        os.write(sys.stdout.fileno(), f'[bench {time.strftime("%H:%M:%S")}] {text}\n'.encode())
    except (OSError, ValueError):
        pass


def log(text: str) -> None:
    """A line of the runner's own. The terminal it was started on may be gone (a connection that dropped):
    the runner goes on without it, to the end of what it is doing."""
    try:
        print(f'[bench {time.strftime("%H:%M:%S")}] {text}', flush=True)
    except (OSError, ValueError):
        pass


def die(text: str) -> None:
    sys.exit(f'{Path(sys.argv[0]).name}: {text}')


def docker(*arguments: str, check: bool = True, capture: bool = False, env: dict | None = None,
           apart: bool = False, **options):
    """One docker command. `apart`: in a process group of its own, where a signal the terminal sends to the
    runner and its children (Ctrl-C, a hang-up) does not reach it: the commands of a run's ending."""
    if apart:
        options['process_group'] = 0
    done = subprocess.run([*DOCKER, *arguments], text=True, errors='replace', capture_output=capture, env=env, **options)
    if check and done.returncode:
        detail = (done.stderr or done.stdout or '').strip()[-800:] if capture else ''
        die(f'docker {" ".join(arguments[:3])} ... failed (exit {done.returncode})' + (f':\n{detail}' if detail else ''))
    return done


def image_id(image: str) -> str | None:
    """The image's identity on this host; None when it is not here."""
    done = docker('image', 'inspect', '--format', '{{.Id}}', image, check=False, capture=True)
    return done.stdout.strip() or None if done.returncode == 0 else None


def harness_config():
    """The workers' harness settings module (core/agent/harness_config.py): the releases this tree was
    verified with, and how a harness's latest release is found."""
    spec = importlib.util.spec_from_file_location('agensh_harness_config', ROOT / 'core/agent/harness_config.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def harness_release(harness: str, version: str | None) -> str:
    """The exact release of the harness an image is built with: the one named, the harness's latest, or the
    one this tree was verified with."""
    module = harness_config()
    version = version or module.VERIFIED_VERSIONS[harness]
    return module.latest_version(harness) if version == 'latest' else version


def load_pack(pack: str | Path):
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from skills.infra.config import load_config_file
    from skills.infra.host import SkillError
    try:
        return load_config_file(pack)
    except SkillError as error:
        die(f'the skill configuration cannot be used: {error}')


def pack_setup(pack: str | Path, task: str | None = None) -> dict:
    """What a run's pack sets up, also for this task alone (`config.for_task`), which a runner's options outrank.
    The runner reads the team's size, the run's length and the harness's settings from it; the rest is read in
    the team's container (tasks/common/entry.py)."""
    return load_pack(pack).resolve_setup(task)


def pack_skills(pack: str | Path) -> set[str]:
    """The skills a pack registers, by name."""
    return {hook.group or hook.name for hook in load_pack(pack).hooks}


def run_name(benchmark: str, task: str) -> str:
    """A run's name, which its containers and its network carry: agensh-<benchmark>-<task>-<time>-<4 hex>."""
    return f'agensh-{benchmark}-{task}-{time.strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(2)}'


# ---- the options every runner takes

def image_options(command) -> None:
    command.add_argument('--harness', choices=HARNESSES, help='the harness the workers run (default: the '
                         'skill pack\'s own, else claude)')
    command.add_argument('--harness-version', help='an exact release, or latest (default: the skill pack\'s own, '
                         'else the one this tree was verified with)')
    command.add_argument('--skill-config', help='a file that builds on the benchmark\'s skill pack')
    command.add_argument('--tag', help='the team image\'s name (default: the benchmark\'s own for the task and '
                         'the harness)')


def team_options(command, *, workers: str | None) -> None:
    """The team's settings; `workers` is the help of --workers (None: the command names team sizes its own way)."""
    if workers:
        command.add_argument('--workers', type=int, help=workers)
    command.add_argument('--model', help='the workers\' model (Codex, Copilot and Pi need one)')
    command.add_argument('--effort', help='the workers\' reasoning effort')
    command.add_argument('--wake-schedule', help='how far apart the workers start (30:-60,3:61-)')
    command.add_argument('--skills', action='append', help='a skill to turn on besides the pack\'s (repeatable)')
    command.add_argument('--param', action='append', help='a skill parameter, name=value (repeatable)')
    command.add_argument('--max-tokens', type=int, help='the team\'s token budget (input plus output): the '
                         'proxy refuses model calls past it, and the token_budget skill ends the run')
    command.add_argument('--copilot-provider-type', choices=('openai', 'anthropic'))


def gateway_options(command) -> None:
    command.add_argument('--upstream', required=True, help='the model gateway, without the API path')
    command.add_argument('--upstream-token-env', default='UPSTREAM_AUTH_TOKEN',
                         help='the environment variable that holds the gateway\'s credential')
    command.add_argument('--no-upstream-token', action='store_true', help='the gateway needs no credential')
    command.add_argument('--upstream-auth-style', choices=('bearer', 'api-key', 'x-api-key'), default='bearer')
    command.add_argument('--upstream-model', help='the model name Messages requests carry to the gateway, '
                         'when it differs from --model')
    command.add_argument('--upstream-network', default='bridge',
                         help='the Docker network the proxy reaches the gateway through (default bridge)')


def container_options(command, *, memory: str, cpus: str = '') -> None:
    """The team container's limits; `memory` and `cpus` are what the help says of their defaults."""
    command.add_argument('--memory', help=f'the team container\'s memory limit (docker run --memory; {memory}, within '
                         '80 %% of the host\'s memory; 0: no limit)')
    command.add_argument('--cpus', help='its CPU limit (docker run --cpus)' + cpus)
    command.add_argument('--pids', help='its process limit (docker run --pids-limit)')
    command.add_argument('--docker-arg', action='append', help='one more argument for the team '
                         'container\'s `docker create` (repeatable; --docker-arg=--shm-size=8g)')
    command.add_argument('--keep', action='store_true', help='keep the containers and the network afterwards')
    command.add_argument('--verbose-proxy', action='store_true', help='print the proxy\'s log as it comes')


def pack_harness(args, setup: dict | None = None) -> None:
    """The harness of a runner's command, and its release: the ones named, else the pack's own
    (`config.setup(harness=..., harness_version=...)`), else Claude Code at the release this tree was verified
    with."""
    setup = setup or {}
    own = setup.get('harness') or 'claude'
    args.harness = args.harness or own
    if args.harness_version is None and args.harness == own:
        args.harness_version = setup.get('harness_version')


def check_prompt_dirs(pack: str | Path) -> None:
    """A run's own skill configuration is given to the team's container as the one file: the prompt directories
    it names must be in the image, which holds this tree and nothing beside it."""
    for directory in load_pack(pack).prompt_dirs:
        if not Path(directory).resolve().is_relative_to(ROOT):
            die(f'{pack} names the prompt directory {directory}, which the team\'s container does not have: only '
                'the file itself is given to it. Put the texts in the file (config.prompt(name, text)), or the '
                'directory in this tree, and build the image again')


def team_settings(args, setup: dict, pack: str | Path) -> dict:
    """The part of a run's settings every benchmark's entry point reads (tasks/common/entry.py): the harness and
    where its model calls go, the workers' model and effort, the skills. What the pack sets up stands where
    the runner was given no option."""
    for option, key in (('model', 'model'), ('effort', 'reasoning_effort'), ('wake_schedule', 'wake_schedule'),
                        ('max_tokens', 'max_model_tokens')):
        if getattr(args, option) is None and setup.get(key):
            setattr(args, option, setup[key])
    if args.max_tokens is not None and args.max_tokens < 0:
        die('--max-tokens is a number of tokens (0: no budget)')
    if args.max_tokens and 'token_budget' not in pack_skills(pack):
        # The proxy refuses model calls past the budget: without the skill the run would go on, with every
        # call refused, to the end of its time.
        die(f'a token budget needs the token_budget skill, which ends the run when it is spent, and {pack} does '
            'not register it: register_token_budget(config, enabled=False, stop="finalize")')
    if args.skill_config:
        check_prompt_dirs(pack)
    if args.upstream_model and setup.get('agent_models'):
        die(f'--upstream-model is the one name every Messages request carries to the gateway, and {pack} gives '
            'workers models of their own (agent_models)')
    return dict(harness=args.harness, proxy=PROXY_URL, model=args.model, effort=args.effort,
                agent_models=setup.get('agent_models') or {},
                **{key: setup[key] for key in BUDGETS if setup.get(key)},
                wake_schedule=args.wake_schedule, skills=args.skills or [], params=args.param or [],
                max_tokens=args.max_tokens, copilot_provider_type=args.copilot_provider_type,
                skill_config=SKILL_CONFIG_PATH if args.skill_config else None)


# ---- a task's team image

def tree_digest() -> str:
    """What a team image takes from this tree, by .dockerignore and without the documents: an image is labelled with
    it, so that a run can tell whether the image has the tree as it is now."""
    lines, digest = (ROOT / '.dockerignore').read_text().splitlines(), hashlib.sha256()
    left_out = ['*.md', *(line.removeprefix('**/') for line in lines if line.startswith('**/'))]
    for part in (ROOT / line[1:] for line in lines if line.startswith('!')):
        for path in sorted(part.rglob('*')) if part.is_dir() else [part]:
            name = path.relative_to(ROOT)
            if path.is_file() and not any(fnmatch.fnmatch(step, pattern) for step in name.parts for pattern in left_out):
                digest.update(f'{name}\0{hashlib.sha256(path.read_bytes()).hexdigest()}\n'.encode())
    return digest.hexdigest()


def image_current(image: str) -> bool:
    """Whether the team image was built from this tree as it is now."""
    return docker('image', 'inspect', '--format', '{{index .Config.Labels "agensh.tree"}}', image, check=False,
                  capture=True).stdout.strip() == tree_digest()


def build_image(*, dockerfile: Path, base: str, image: str, harness: str, version: str,
                arguments: dict | None = None) -> None:
    """Build a benchmark's team image on a task's image."""
    log(f'building {image} from {base} with {harness} {version}')
    extra = [item for key, value in (arguments or {}).items() for item in ('--build-arg', f'{key}={value}')]
    docker('build', '-f', str(dockerfile), '--build-arg', f'TASK_IMAGE={base}',
           '--build-arg', f'AGENT_HARNESS={harness}', '--build-arg', f'HARNESS_VERSION={version}', *extra,
           '--label', f'agensh.tree={tree_digest()}', '-t', image, str(ROOT), env=dict(os.environ, DOCKER_BUILDKIT='1'))


def probe(image: str, script: str, *arguments: str):
    """Run a shell script in a container of the image that has no network, as the image's own user."""
    return docker('run', '--rm', '--network', 'none', *ISOLATION, '--entrypoint', 'sh', image, '-c', script,
                  'probe', *arguments, check=False, capture=True)


def check_harness(image: str, args, pack: str | Path, task: str) -> None:
    """Have the image's harness take what the pack's settings give a worker's session: what this release does not
    know ends the build, not a run (tasks/common/docker/check_harness.py)."""
    config = load_pack(pack)
    setup, environment = config.resolve_setup(task), config.setup_env(task)
    if getattr(args, 'effort', None):
        environment['REASONING_EFFORT'] = args.effort
    given = dict(harness=args.harness, model=getattr(args, 'model', None) or setup.get('model'), environment=environment,
                 copilot_provider_type=getattr(args, 'copilot_provider_type', None),
                 **{key: setup[key] for key in BUDGETS if setup.get(key)})
    done = docker('run', '--rm', '--network', 'none', *ISOLATION, '--entrypoint', PYTHON, image,
                  '/opt/agensh/app/tasks/common/docker/check_harness.py', json.dumps(given), check=False, capture=True)
    if done.returncode:
        die(f'{image} is not usable: its {args.harness} does not take the settings of {pack}:\n'
            f'{(done.stderr or done.stdout).strip()[-1500:]}')


# ---- a run

def follow(container: str, path: Path, echo: bool = True) -> threading.Thread:
    """Copy what a container prints into a file, and with `echo` onto this command's output, as it comes."""
    def copy() -> None:
        with path.open('ab') as output:
            # In a process group of its own: what the container prints while it ends (its export) is
            # followed too, after a Ctrl-C that the terminal sends to every process of the runner's group.
            process = subprocess.Popen([*DOCKER, 'logs', '--follow', container], stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, process_group=0)
            shown = echo
            for line in process.stdout:
                output.write(line)
                output.flush()
                if shown:
                    try:
                        sys.stdout.write(line.decode('utf-8', 'replace'))
                        sys.stdout.flush()
                    except (OSError, ValueError):
                        shown = False               # the terminal is gone: the file still gets every line
            process.wait()
    thread = threading.Thread(target=copy, daemon=True)
    thread.start()
    return thread


def docker_release() -> int | None:
    """The Docker server's major release; None when it does not say one."""
    done = docker('version', '--format', '{{.Server.Version}}', check=False, capture=True)
    digits = done.stdout.strip().split('.')[0] if done.returncode == 0 else ''
    return int(digits) if digits.isdigit() else None


def create_network(name: str) -> None:
    """A network with no route out: the team's container reaches the proxy on it and nothing else. Where
    Docker can (28 and later), the network has no address on the host either: an internal network's gateway
    address is otherwise the host's own, and what the host serves on every interface could be reached there."""
    release = docker_release()
    if release is not None and release >= ISOLATED_SINCE:
        isolated = docker('network', 'create', '--internal', '-o',
                          'com.docker.network.bridge.gateway_mode_ipv4=isolated', name, check=False, capture=True)
        if isolated.returncode == 0:
            return
        docker('network', 'rm', name, check=False, capture=True)
    docker('network', 'create', '--internal', name, capture=True)
    log(f'this Docker ({"release " + str(release) if release is not None else "which does not say its release"}) '
        f'has no isolated gateway mode, which Docker {ISOLATED_SINCE} and later have: the team\'s container can '
        'reach what this host serves on every interface')


def container_state(container: str, apart: bool = False) -> tuple[str, int] | None:
    """A container's status and exit code; None when Docker did not say."""
    done = docker('inspect', '--format', '{{.State.Status}} {{.State.ExitCode}}', container, check=False,
                  capture=True, apart=apart)
    fields = done.stdout.split() if done.returncode == 0 else []
    try:
        return (fields[0], int(fields[1])) if len(fields) == 2 else None
    except ValueError:
        return None


def container_gone(container: str) -> bool:
    """Whether Docker says that there is no such container (`container_state` does not tell that from no answer)."""
    done = docker('ps', '--all', '--filter', f'name=^/{container}$', '--format', '{{.Names}}', check=False, capture=True)
    return done.returncode == 0 and not done.stdout.strip()


def ask_gateway(args, image: str, config: dict, settings: list[str], secret: str) -> None:
    """Ask the gateway for one short answer before anything of a run is started: for each of the team's models a
    call as the harness makes it, through a proxy with the run's `settings`. A run whose gateway does not give one
    is not begun."""
    def ask(path: str, body: dict | None) -> dict:
        container = f'agensh-ask-{secrets.token_hex(6)}'
        try:
            done = docker('run', '--rm', '--name', container, '--network', args.upstream_network, *settings, *ISOLATION, '--entrypoint', PYTHON,
                          image, PROXY_SCRIPT, '--ask', path, json.dumps(body) if body else '', check=False, capture=True, input=secret,
                          timeout=ASK_SECONDS)
        except subprocess.TimeoutExpired:
            docker('rm', '--force', container, check=False, capture=True)
            die(f'the proxy in {image} gave no answer of the gateway within {ASK_SECONDS / 60:g} minutes. An image from before this '
                'tree has a proxy that does not know the question: build the image again. The team was not started.')
        try:
            return json.loads(done.stdout.splitlines()[-1])
        except (ValueError, IndexError):
            return dict(status=None, said=(done.stderr or done.stdout).strip()[-600:])

    if args.harness != 'claude' and not config.get('model'):
        die(f'a run with {args.harness} needs a model (--model)')
    messages = args.harness == 'claude' or config.get('copilot_provider_type') == 'anthropic'
    calls = '/v1/messages' if messages else '/v1/responses'
    # Every call of a harness declares tools: a gateway may answer without them and refuse one that has them.
    tool, schema = dict(name='read_file', description='Read a file'), dict(type='object', properties=dict(path=dict(type='string')))
    for model in dict.fromkeys([config.get('model'), *(config.get('agent_models') or {}).values()]):
        path, said, effort = calls, 'Reply with the word READY.', config.get('effort')
        # As Claude Code sends it: a `[1m]` in the name is for Claude Code alone.
        named = re.sub(r'\[1m\]$', '', model or '') if args.harness == 'claude' else model
        if model is None:
            # Claude Code's own default, which only it knows: the gateway is asked for its models. It may have no such list.
            path, body = '/v1/models', None
        elif messages:
            body = dict(model=named, max_tokens=2000, messages=[dict(role='user', content=said)],
                        tools=[dict(tool, input_schema=schema)],
                        **({'output_config': dict(effort=effort)} if effort else {}))
        else:
            body = dict(model=model, max_output_tokens=2000, input=said,
                        tools=[dict(tool, type='function', parameters=schema)], **({'reasoning': dict(effort=effort)} if effort else {}))
        answer = ask(path, body)
        if answer['status'] == 400 and args.harness == 'claude' and body and body.pop('output_config', None):
            # Claude Code leaves the effort out for a model that has none.
            answer = ask(path, body)
        if not (served(answer['status']) or model is None and answer['status'] in (404, 405)):
            die(f'the gateway {args.upstream} gave no answer to a call of {path}'
                + (f' for {model}' if model else '') + f' (status {answer["status"]}): {answer["said"]}\n'
                'The team was not started.')
    log(f'the gateway answers ({path})')


def run_team(args, *, image: str, name: str, out: Path, config: dict, seconds: float, leaves, limits=(),
             environment: dict | None = None, record: dict | None = None, echo: bool = True, internet: bool = False,
             isolation=ISOLATION, services=None) -> int:
    """One run of a team: a network with no route out, the model proxy on it, and the team's container, whose
    entry point reads `config` and leaves the run's output in /out. Returns the container's exit status, with
    its output in `out`. Interrupted, it ends the run (end_run) and raises what interrupted it.

    `args` holds the runner's gateway and container options; `seconds` is the run's length (the container is
    stopped from outside when it has not ended END_SECONDS after it); `leaves` are the names of what the entry point
    leaves in /out, which alone is taken (save_output); `limits` are `docker create` arguments;
    `environment` is the container's own; `record` goes into <out>/run.json with the settings; without
    `echo` what the containers print goes to their logs in <out>/ only. For a task that has it, `internet` puts the
    team's container on the network that reaches the gateway too, and an empty `isolation` lets its user have sudo. `services` are the
    task's own beside the team, on the run's network: started before it (`start()`), which is then where they say
    (`network`, and `container` when that is the network of one of them); they are asked again and again whether the
    team has ended and there is something to run in its container before that ends (`finish()`); their records are taken
    when it has ended (`save(out)`), and they are removed with the run, by its name as their Compose project."""
    if image_id(image) is None:
        die(f'the team image {image} is not built: build it first (the runner\'s `image` command)')
    token = '' if args.no_upstream_token else os.environ.get(args.upstream_token_env, '')
    if not token and not args.no_upstream_token:
        die(f'the gateway\'s credential is not in the environment: set {args.upstream_token_env} '
            '(or pass --upstream-token-env NAME, or --no-upstream-token for a gateway without one)')
    # The run's own key: the proxy takes a model call only with it. The proxy is also on the network that
    # reaches the gateway, where other containers and the host's users could call it with the credential it holds.
    key = secrets.token_hex(16)
    proxy_env = dict(
        # Without the API's own path, which one may have been given with.
        UPSTREAM=args.upstream.rstrip('/').removesuffix('/v1'), UPSTREAM_AUTH_STYLE=args.upstream_auth_style,
        LISTEN_HOST='0.0.0.0', LISTEN_PORT=str(PROXY_PORT), UPSTREAM_AGENT_HARNESS=args.harness,
        UPSTREAM_DISABLED_TOOLS=DISABLED_TOOLS, UPSTREAM_MAX_MODEL_TOKENS=str(args.max_tokens or 0),
        # Copilot asks for 48,000 tokens in a Messages request whatever it is told: raised as well.
        UPSTREAM_MAX_OUTPUT_TOKENS=str(config.get('output_tokens') or 0),
        MESSAGES_MAX_TOKENS=str(config.get('output_tokens') or 0),
        UPSTREAM_TOOL_OUTPUT_BYTES=str(config.get('tool_output_bytes') or 0))
    if args.upstream_model:
        proxy_env['UPSTREAM_ANTHROPIC_MODEL'] = args.upstream_model
    options = {name: os.environ[name] for name in PROXY_OPTIONS if os.environ.get(name)}
    proxy_env.update(options)
    # The credential and the run's key go to the proxy as an environment file on Docker's standard input:
    # never onto a command line, and not through this command's environment, which a docker command of
    # the user's own (`sudo docker`) does not pass on.
    secret = f'UPSTREAM_CLIENT_KEY={key}\n' + (f'UPSTREAM_AUTH_TOKEN={token}\n' if token else '')
    settings = [*[item for variable, value in proxy_env.items() for item in ('-e', f'{variable}={value}')],
                '--env-file', '/dev/stdin']
    current = image_current(image)
    if not current:
        log(f'WARNING: {image} was not built from this tree as it is now, and the team runs with the image\'s copy: '
            'build it again (the runner\'s `image` command) to run with what is here')
    ask_gateway(args, image, config, settings, secret)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'config.json').write_text(json.dumps(config, indent=2) + '\n')
    (out / 'config.json').chmod(0o644)
    (out / 'run.json').write_text(json.dumps(dict(
        name=name, image=image, image_current=current, upstream=args.upstream, proxy_options=options,
        started=time.strftime('%Y%m%d-%H%M%S'),
        **(record or {}), **config), indent=2) + '\n')
    network, proxy, team = name, f'{name}-proxy', f'{name}-team'

    # The handler of a signal runs in the main thread: it is told when that thread's own run is ending.
    in_main, marked = threading.current_thread() is threading.main_thread(), []

    def ending() -> None:
        if in_main and not marked:
            with UNDER_WAY_LOCK:
                UNDER_WAY['main_ending'] += 1
            marked.append(True)

    with UNDER_WAY_LOCK:
        UNDER_WAY['runs'] += 1
    code, created, saved, proxy_log, failure = 1, False, False, None, None
    try:
        try:
            create_network(network)
            docker('run', '-d', '--name', proxy, '--network', network, '--network-alias', PROXY_NAME,
                   '-e', f'UPSTREAM_USAGE_LOG={USAGE_DIR}/usage.jsonl', *settings, *ISOLATION, '--entrypoint', 'sh', image, '-c',
                   f'mkdir -p {USAGE_DIR} && exec {PYTHON} {PROXY_SCRIPT}', capture=True, input=secret)
            given = docker('inspect', '--format', '{{range .Config.Env}}{{println .}}{{end}}', proxy, check=False,
                           capture=True).stdout.splitlines()
            if f'UPSTREAM_CLIENT_KEY={key}' not in given or (token and f'UPSTREAM_AUTH_TOKEN={token}' not in given):
                die('the gateway\'s credential did not reach the proxy\'s container: the docker command '
                    f'({" ".join(DOCKER)}) does not pass its standard input on')
            # The proxy alone is also on a network that reaches the gateway.
            docker('network', 'connect', args.upstream_network, proxy, capture=True)
            proxy_log = follow(proxy, out / 'proxy.log', echo) if args.verbose_proxy else None

            mounts = ['-v', f'{out / "config.json"}:{CONFIG_PATH}:ro']
            if args.skill_config:
                # A copy that the team's user can read, whatever the file's own mode is.
                (out / 'skill_config.py').write_bytes(Path(args.skill_config).read_bytes())
                (out / 'skill_config.py').chmod(0o644)
                mounts += ['-v', f'{out / "skill_config.py"}:{SKILL_CONFIG_PATH}:ro']
            variables = [item for variable, value in (environment or {}).items() for item in ('-e', f'{variable}={value}')]
            # An init process: it reaps what the team's processes leave behind and passes a stop on to the entry.
            # The proxies that Docker's own configuration gives every container are out of the team's reach.
            direct = [item for name in ('NO_PROXY', 'no_proxy') for item in ('-e', f'{name}={PROXY_NAME},localhost,127.0.0.1')]
            if services:
                services.start()
            docker('create', '--name', team, '--init', *(services.network if services else ['--network', network]), *isolation, *limits, *mounts, *direct, *variables,
                   '--env-file', '/dev/stdin', *(args.docker_arg or []), image, capture=True,
                   input=f'AGENSH_PROXY_KEY={key}\n')
            created = True
            if internet:
                docker('network', 'connect', args.upstream_network, services and services.container or team, capture=True)
            docker('start', team, capture=True)
            team_log = follow(team, out / 'team.log', echo)
            deadline = time.monotonic() + float(seconds) + END_SECONDS
            unanswered, told = None, False
            while True:
                if STOP.is_set():
                    raise Interrupted('the runner was told to end')
                state = container_state(team)
                if state is None:
                    unanswered = unanswered or time.monotonic()
                    if time.monotonic() - unanswered > UNANSWERED_SECONDS:
                        raise Interrupted(f'Docker has not said for {UNANSWERED_SECONDS // 60} minutes what the '
                                          'team\'s container is doing')
                else:
                    unanswered = None
                    if state[0] in ('exited', 'dead'):
                        code = state[1]
                        break
                    if services:
                        services.finish()
                if time.monotonic() > deadline:
                    # As `docker stop` does, but for the wait: the services have something to do in it meanwhile.
                    if not told:
                        log('the team did not end in its time: stopping its container')
                    docker('kill', *([] if told else ['--signal', 'TERM']), team, check=False, capture=True)
                    told, deadline = True, time.monotonic() + STOP_SECONDS
                STOP.wait(POLL_SECONDS)
            ending()
            team_log.join(timeout=30)
            log(f'the team\'s container ended (exit {code})')
        except BaseException as error:
            # Whatever ended the run early, its ending is the same, and what ended it is raised after.
            ending()
            failure = error
        if services and created:
            try:
                services.save(out)
            except (OSError, SystemExit, subprocess.TimeoutExpired) as error:
                log(f'the records of the task\'s services were not kept: {error}')
        saved = end_run(args, name, out, created, proxy_log is None, leaves,
                        stop=created and isinstance(failure, (KeyboardInterrupt, Interrupted)), why=failure)
    finally:
        with UNDER_WAY_LOCK:
            UNDER_WAY['runs'] -= 1
            UNDER_WAY['main_ending'] -= len(marked)
    if failure is not None:
        raise failure
    if not saved:
        die(f'the run\'s output is still in the container {team}, not in {out}')
    return code


def end_run(args, name: str, out: Path, created: bool, proxy_printed: bool, leaves, *, stop: bool, why=None) -> bool:
    """The ending of a run: stop the team's container when the run was interrupted (`stop`), which ends the
    team's run and has its result exported; take the output; remove the containers and the network. Whether
    the team's output is in `out`.

    Nothing is removed that holds the only copy of a team's work. The output is the container's /out once
    the container has ended, not before: while the team works, /out is there and empty. So a container that
    has not ended (it could not be stopped, or Docker does not say) is kept with its proxy, and one whose
    output could not be copied is kept; each is named, with what to do."""
    network, proxy, team = name, f'{name}-proxy', f'{name}-team'
    beside = f', after the task\'s services if it has some (`docker ps --all --filter label=com.docker.compose.project={name}`)'
    if stop:
        log(f'interrupted ({why or "Ctrl-C"}): stopping the team, which ends its run and exports what it had '
            f'merged (up to {STOP_SECONDS // 60} minutes)')
        try:
            docker('stop', '-t', str(STOP_SECONDS), team, check=False, capture=True, apart=True,
                   timeout=STOP_SECONDS + 120)
        except subprocess.TimeoutExpired:
            log('Docker did not answer the stop')
    state = container_state(team, apart=True) if created else None
    ended = state is not None and state[0] in ('exited', 'dead')
    # A container that was made and never started holds nothing.
    unused = not created or (state is not None and state[0] == 'created')
    saved = ended and save_output(team, proxy, out, proxy_printed, leaves)
    if args.keep:
        pass
    elif saved or unused:
        remove_run(name)
    elif ended:
        docker('rm', '-f', proxy, check=False, capture=True, apart=True)
        log(f'the output of the team\'s container could not be copied to {out}: the container is kept. '
            f'Take it with `docker cp {team}:/out/. <directory>`, then `docker rm -f {team}` and '
            f'`docker network rm {network}`' + beside)
    else:
        said = ' '.join(map(str, state)) if state else 'nothing'
        log(f'the team\'s container {team} has not ended (Docker says: {said}): it is kept, with the proxy, '
            f'and nothing was taken from it. `docker stop -t {STOP_SECONDS} {team}` '
            f'ends the team\'s run and has its result exported; then take the output with '
            f'`docker cp {team}:/out/. <directory>` and `docker cp {proxy}:{USAGE_DIR}/. <directory>/usage`, and '
            f'remove what is left with `docker rm -f {team} {proxy}` and `docker network rm {network}`' + beside)
    return bool(saved)


def copy_out(source: str, directory: Path) -> str | None:
    """Copy what is in a container's directory, as files of this user's: `docker cp` writes them as the user that runs
    docker, which is another with `sudo docker`. Returns why it failed, else None."""
    with tempfile.TemporaryFile() as said, subprocess.Popen([*DOCKER, 'cp', source, '-'], stdout=subprocess.PIPE, stderr=said,
                                                            process_group=0) as packed:
        unpacked = subprocess.run(['tar', '-x', '--no-same-owner', '-C', str(directory), '-f', '-'], stdin=packed.stdout,
                                  stderr=said, process_group=0)
        packed.stdout.close()
        packed.wait()
        said.seek(0)
        why = said.read().decode('utf-8', 'replace').strip()[-300:]
    return (why or 'docker did not say why') if packed.returncode or unpacked.returncode else None


def run_group(command: list[str], ending: int = signal.SIGINT, **options) -> int:
    """Run a program that starts containers of its own. When the runner is told to end, `ending` is sent to it and to
    all it has started, and its end is waited for: it takes its containers down first. A second Ctrl-C ends it at once."""
    process = subprocess.Popen(command, start_new_session=True, **options)
    try:
        while process.poll() is None:
            STOP.wait(0.5)
            told_to_end()
        return process.returncode
    except BaseException:
        os.killpg(process.pid, ending)
        process.wait()
        raise
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def save_work(team: str, out: Path) -> str | None:
    """Take the team's repositories and the run's records out of a container that ended without leaving a submission (it was
    killed, the host went down, the export failed), into <out>/unexported: they are the only copy of what the team did.
    Returns why that failed, else None."""
    for part in ('gitea/repositories', 'runs'):
        directory = out / 'unexported' / part
        directory.mkdir(parents=True, exist_ok=True)
        failed = copy_out(f'{team}:/opt/agensh/{part}/.', directory)
        # A container that ended while its services were still being started has none.
        if failed and 'Could not find the file' not in failed and 'No such container:path' not in failed:
            return failed
    log(f'the team\'s container ended without a submission: what the team had merged is in '
        f'{out / "unexported/gitea/repositories"}, and the run\'s records are beside it')
    return None


def save_output(team: str, proxy: str, out: Path, proxy_printed: bool, leaves) -> bool:
    """Take what a run left in a team's container that has ended: the team's /out (or its work, when nothing was
    exported there), the proxy's token ledger and what the proxy printed. Whether the team's output is in `out` now
    (the rest is a record beside it). /out is the team's own user's: only what the entry point leaves there (`leaves`)
    is taken, so that nothing of the team's is laid over what this host has in `out`, a service's records or a grade; and
    files and directories alone: a link would be read on this host, where it names something else."""
    with tempfile.TemporaryDirectory(prefix='.output-', dir=out, ignore_cleanup_errors=True) as directory:
        failed, others = copy_out(f'{team}:/out/.', Path(directory)), 0
        for folder, names, _ in os.walk(directory):
            for path in [Path(folder) / name for name in names]:
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | 0o700)     # one without write permission would keep what is in it
        for path in [Path(folder) / name for folder, names, files in os.walk(directory) for name in names + files]:
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                path.unlink()
                others += 1
        if others:
            log(f'{others} link(s) or special file(s) in the /out of {team} were left out')
        left = {path.name: path for path in Path(directory).iterdir()} if failed is None else {}
        for name in leaves:
            if name in left:
                shutil.rmtree(out / name) if (out / name).is_dir() else (out / name).unlink(missing_ok=True)
                left.pop(name).rename(out / name)
        if left:
            log(f'what else was in the /out of {team} was not taken: {", ".join(sorted(left))[:300]}')
    # Without the benchmark's result the team's repositories are the only copy of its work, whatever else was there.
    if failed is None and not any((out / name).is_file() for name in ('submission.json', *(f'{leaf}/submission.tar.gz' for leaf in leaves))):
        failed = save_work(team, out)
    if failed:
        log(f'docker cp of the team\'s output failed: {failed}')
    try:
        (out / 'usage').mkdir(exist_ok=True)
        lost = copy_out(f'{proxy}:{USAGE_DIR}/.', out / 'usage')
        if lost:
            log(f'WARNING: the proxy\'s token ledger could not be copied, so what the run used is not known: {lost}')
        if proxy_printed:
            # Both of what it printed: what it logs, and what it says when it fails.
            printed = subprocess.run([*DOCKER, 'logs', proxy], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     process_group=0)
            (out / 'proxy.log').write_bytes(printed.stdout or b'')
    except OSError as error:
        log(f'the proxy\'s records were not kept: {error}')
    return failed is None


def remove_run(name: str) -> None:
    """Remove a run's containers and its network, by the run's name: the team's, the proxy's, and the task's services."""
    docker('rm', '-f', f'{name}-team', check=False, capture=True, apart=True)
    docker('rm', '-f', f'{name}-proxy', check=False, capture=True, apart=True)
    project = ('--quiet', '--filter', f'label=com.docker.compose.project={name}')
    for found, remove in ((('ps', '--all'), ('rm', '-f', '-v')), (('volume', 'ls'), ('volume', 'rm')), (('network', 'ls'), ('network', 'rm'))):
        beside = docker(*found, *project, check=False, capture=True, apart=True).stdout.split()
        if beside:
            docker(*remove, *beside, check=False, capture=True, apart=True)
    docker('network', 'rm', name, check=False, capture=True, apart=True)


def check_places(args) -> None:
    """Refuse to keep tasks or results in the parts of this tree that every team's image is built with: a team would find the
    hidden tests and the solutions in its container."""
    for option in ('tasks_dir', 'out'):
        given = getattr(args, option, None)
        place = Path(given).expanduser().resolve() if given else ROOT
        if place != ROOT and place.is_relative_to(ROOT) and place.relative_to(ROOT).parts[0] in ('agensh', 'bin', 'core', 'skills', 'tasks'):
            die(f'--{option.replace("_", "-")} {given}: that is in a part of this tree which every team image is built with, so that '
                f'a team would have what is there. Keep it elsewhere ({ROOT / ".deepswe"} and {ROOT / "out"} are not taken)')


def host_memory() -> int:
    """The Docker host's memory in MiB; 0 when Docker does not say."""
    done = docker('info', '--format', '{{.MemTotal}}', check=False, capture=True)
    return int(done.stdout) >> 20 if done.returncode == 0 and done.stdout.strip().isdigit() else 0


def memory_limit(mb: float, at_once: int = 1) -> str:
    """A container's default memory limit: `mb` MiB, and no more than the part of the host's memory that it has
    where `at_once` such containers run side by side. A process that leaks is then ended in its container,
    before the host has no memory left."""
    total = host_memory()
    return f'{int(min(mb, total * HOST_SHARE / at_once) if total else mb)}m'


def limit(given: str | None, own: str) -> str | None:
    """A limit of the team's container: the one given (0 or none: no limit), else its default."""
    value = own if given is None else str(given)
    return None if value.lower() in ('0', 'none') else value


def cpu_limit(cpus: float) -> str:
    """A container's default CPU limit: `cpus`, and no more than the Docker host has, which Docker would refuse."""
    done = docker('info', '--format', '{{.NCPU}}', check=False, capture=True)
    there = int(done.stdout) if done.returncode == 0 and done.stdout.strip().isdigit() else 0
    return str(min(cpus, there) if there else cpus)


def container_limits(memory=None, cpus=None, pids=None) -> list[str]:
    """`docker create` arguments for the limits that are set (no swap beside the memory)."""
    limits = []
    for flag, value in (('--memory', memory), ('--memory-swap', memory), ('--cpus', cpus), ('--pids-limit', pids)):
        if value:
            limits += [flag, str(value)]
    return limits


def served(status) -> bool:
    """Whether a model call with this status was answered by the gateway with a model's answer."""
    return isinstance(status, int) and 200 <= status < 400


def usage_totals(ledger: Path) -> dict:
    """What the proxy's ledger (<out>/usage/usage.jsonl) adds up to: the model calls and their tokens, for the
    run and for each worker. A call's input counts every input token, those read from and written to the
    cache too. With them, the calls the gateway refused in a row at the ledger's end: how many
    (`last_failed`), the status of the last (`last_status`) and for how long they went on
    (`last_failed_seconds`, where the ledger has the calls' times); and for how long in all the gateway served
    nothing before a call that it did serve, refusing what came (`refused_seconds`)."""
    keys = ('input_tokens', 'cached_input_tokens', 'cache_creation_input_tokens', 'output_tokens', 'reasoning_tokens')
    total = dict(calls=0, failed=0, **{key: 0 for key in keys})
    workers: dict[str, dict] = {}
    last_failed, last_status, first_at, last_at = 0, None, None, None
    refused_seconds = 0.0
    if ledger.is_file():
        for line in ledger.read_text(errors='replace').splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if not isinstance(entry, dict):
                continue
            usage = entry.get('usage') if isinstance(entry.get('usage'), dict) else {}
            status, at = entry.get('status'), entry.get('ts')
            at = at if isinstance(at, (int, float)) and not isinstance(at, bool) else None
            if served(status):
                if first_at is not None and at is not None:
                    # (A call is in the ledger when it has ended: one that was being served meanwhile, or that took long
                    # after, is no time in which the gateway served nothing.)
                    seconds = entry.get('seconds')
                    refused_seconds += max(0.0, at - (seconds if isinstance(seconds, (int, float)) else 0) - first_at)
                last_failed, last_status, first_at, last_at = 0, None, None, None
            elif status != 400:
                last_failed, last_status = last_failed + 1, status
                first_at, last_at = (at if first_at is None else first_at), (at if at is not None else last_at)
            for counts in (total, workers.setdefault(str(entry.get('agent')), dict(calls=0, failed=0,
                                                                                    **{key: 0 for key in keys}))):
                counts['calls'] += 1
                counts['failed'] += int(not served(status))
                for key in keys:
                    value = usage.get(key)
                    counts[key] += value if isinstance(value, int) and value > 0 else 0
    refused = dict(last_status=last_status) if last_failed else {}
    if last_failed and first_at is not None and last_at is not None:
        refused['last_failed_seconds'] = round(max(0.0, last_at - first_at), 3)
    return dict(total, workers=workers, last_failed=last_failed, refused_seconds=round(refused_seconds, 3), **refused)


def calls_said(usage: dict) -> str:
    """How many model calls a run made, and how many of them failed."""
    share = f' ({100 * usage["failed"] / usage["calls"]:.1f} %)' if usage['failed'] else ''
    waited = usage.get('refused_seconds') or 0
    return (f'{usage["calls"]} model calls, of which {usage["failed"]} failed{share}'
            + (f'; the gateway served none for {waited / 60:.0f} minutes, which the run lost' if waited >= 60 else ''))


def gateway_lost(usage: dict) -> str | None:
    """Why a run whose ledger adds up to `usage` is no measure of its team: the gateway refused its last calls,
    every one of them, for some minutes at least (one that is away for a moment as a large team's run ends
    refuses each worker a call, and has not left the team). None when it served the team."""
    seconds = usage.get('last_failed_seconds')
    if int(usage.get('last_failed') or 0) < GATEWAY_LOST or (seconds is not None and seconds < GATEWAY_LOST_SECONDS):
        return None
    return (f'the model gateway refused the team\'s last {usage["last_failed"]} calls (status '
            f'{usage.get("last_status")})' + (f', over {seconds / 60:.0f} minutes' if seconds is not None else '')
            + ': the team could not go on')
