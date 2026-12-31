#!/usr/bin/env python3
"""Supervise one worker's native ACP sessions, preserving trajectories before worker refresh.

    acp_bridge.py <socket-path> -- <harness-command...>

The bridge listens on the worker's Unix socket (its router connects to it), starts the harness for each
connection as this user in the worker's workspace, records what passes between the two, and ends the worker's
generation when it retires or the bridge is stopped: the generation's state is archived, its workspace reset
to the team's main, and its end published for the router. Its settings come from the environment
(worker_setup.py sets them).

Beside its socket the bridge keeps its records for the router, the board, the skills and the launcher:
current-turn.json (the open generation), <generation>.end.json (its end), events.jsonl, messages.jsonl,
notices.jsonl and activity (acp_events.py), and blocked.json when the slot can serve no further session (the launcher closes it)."""
import os, sys, socket, subprocess, threading, signal, time, json, uuid
from pathlib import Path
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'common'))
from archive import begin, finish_boot, update_manifest
from acp_adapter import INTERRUPT_GRACE, cancelled, prompt_follows
from acp_events import AGENTS_METHOD, UPDATE_BYTES, EventTap, decoded, read_interrupt, read_worker_file
from acp_watchdog import CopilotFailureWatch
from worker_session import TurnState, Unreachable
from run_control import admitted
from harness_config import OWN_PYTHON, install_instructions
from processes import session_firsts, worker_processes as find_worker_processes
from usage_record import FILE as USAGE_FILE, SessionLog, UsageRecord, acp_usage

def usage():
    sys.stderr.write("usage: acp_bridge.py <sock-path> -- <child-cmd...>\n")
    sys.exit(2)

if "--" not in sys.argv:
    usage()
sep = sys.argv.index("--")
if sep != 2:
    usage()
sock_path = sys.argv[1]
child_cmd = sys.argv[sep+1:]
if not child_cmd:
    usage()
record_dir = Path(sock_path).parent

# Cleanup stale socket
try: os.unlink(sock_path)
except FileNotFoundError: pass

server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sock_path)
os.chmod(sock_path, 0o600)
server.listen(8)
sys.stderr.write(f"[acp-bridge] listening at {sock_path}\n")
sys.stderr.flush()

AGENT_NAME = os.environ['AGENT_NAME']
HARNESS = os.environ['AGENT_HARNESS']
# OpenCode reports usage per prompt. Copilot reports running totals and logs individual calls.
# The other harnesses' adapters record their own usage (usage_record.py).
USAGE_OVER_ACP = HARNESS in ('copilot', 'opencode')
USAGE_LOG_SECONDS = 2.0
slot_dir = Path(os.environ['AGENT_SLOT_DIR']).resolve()
workspace = Path(os.environ['AGENT_WORKSPACE']).resolve()
# The role prompt and MCP config stay outside the repository, so a repository's own AGENTS.md is never rewritten.
CONFIG_ROOT = slot_dir / 'config'
# Every process of this worker carries the tag in its environment: the harness, its tools and whatever they
# leave running. A generation ends with none of them alive.
WORKER_TAG = os.environ.get('ACP_WORKER_TAG') or f'{AGENT_NAME}:{os.getpid()}'
TAG_ENTRY = ('AGENSH_WORKER_TAG=' + WORKER_TAG).encode()

# One process and one state owner at a time. A reconnect
# waits for the previous process tree to stop and its archive to commit.
turn_lock = threading.Lock()
active_clients = set()
active_threads = set()
active_lock = threading.Lock()
# Why this slot serves no further session: a session ended, or failed part-way, in a way that left
# processes or state the next one must not meet. Shutdown tries once more to end it cleanly.
blocked = None
bridge_stopping = threading.Event()
# The harness keeps its native configuration per account: after each identity is installed the bridge reruns the
# selected harness's setup (worker_setup.py names it).
harness_setup = json.loads(os.environ.get('ACP_HARNESS_SETUP') or '[]')
# A worker generation ends only by retiring or at shutdown. A connection failure, a
# harness failure or a bridge restart keeps it, and the reconnecting router reloads
# its native session.
GENERATION_ENDS = ('retire', 'shutdown')
active_turn = None
# The open generation has begun but is not ready for a prompt: its setup failed part-way, and the
# next connection repeats it.
setup_pending = False
# A bridge that starts inside an open generation finds the files the worker's setup wrote again for
# the slot's first account; the generation's own account is installed before it is served.
identity_stale = False
# How the open generation ended, when ending it failed; shutdown ends it for the same reason.
unfinished_end = None
# Whether the retiring worker can name work that no peer has claimed (None: it was not asked, or did not retire).
retire_more_work = None
# A generation an earlier bridge neither ended nor left in a state to continue.
orphaned_generation = None
# Set-ups of a session that failed in a row, for another reason than the team's repository not answering. After
# this many, over this long (a full disk may pass), the slot serves no further session.
setup_failures = dict(since=None, count=0)
SETUP_FAILURE_SECONDS = 600
SETUP_FAILURES = 5
# How often the record of a generation's end is tried, two seconds apart.
END_RECORD_TRIES = 30
# And its archive, five seconds apart, before the slot is given up with what it holds.
ARCHIVE_TRIES = 12


def unended_generation():
    """The id of the generation current-turn.json names, unless its end is on record."""
    try:
        current = json.loads(read_worker_file(record_dir / 'current-turn.json') or b'null')
    except ValueError:
        return None
    if not isinstance(current, dict):
        return None
    turn_id = str(current.get('turn_id') or '')
    if '/' in turn_id or turn_id in ('', '.', '..') or (record_dir / (turn_id + '.end.json')).exists():
        return None
    return turn_id


def turn_record():
    """What current-turn.json says ({} when it says nothing a bridge wrote)."""
    try:
        record = json.loads(read_worker_file(record_dir / 'current-turn.json') or b'{}')
    except ValueError:
        return {}
    return record if isinstance(record, dict) else {}


def describe(error):
    """An error for the log, without the arguments of a command that failed."""
    if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        command = error.cmd if isinstance(error.cmd, str) else error.cmd[0]
        outcome = (f'exited {error.returncode}' if isinstance(error, subprocess.CalledProcessError)
                   else 'timed out')
        return f'{type(error).__name__}: {Path(str(command)).name} {outcome}'
    return f'{type(error).__name__}: {error}'


def publish_record(name, value):
    """Publish a small JSON record beside the socket, whole: created under an unused name and renamed
    into place, so that the router and the board never read half of one."""
    temporary = record_dir / f'.{name}.{uuid.uuid4().hex[:8]}.tmp'
    try:
        with temporary.open('w') as output:
            json.dump(value, output)
            output.flush()
            os.fchmod(output.fileno(), 0o644)
        os.replace(temporary, record_dir / name)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def block(reason):
    """This slot serves no further session, for `reason`. The launcher reads the record and closes the slot:
    nobody would work in it again, and a run must not wait for it."""
    global blocked
    blocked = reason
    try:
        publish_record('blocked.json', {'reason': reason, 'at_ms': int(time.time() * 1000)})
    except OSError as error:
        sys.stderr.write(f'[acp-bridge] the slot\'s blocking was not recorded ({error})\n')


def worker_processes(session=None):
    """The worker's live processes (processes.py), those of the harness's process session `session` among
    them. Without /proc only the harness's process group can be reached (stop_turn_processes signals it)."""
    return find_worker_processes(TAG_ENTRY, session, own=(os.getpid(), os.getppid()))


def signal_processes(pids, sig):
    for pid in pids:
        try: os.kill(pid, sig)
        except (ProcessLookupError, PermissionError): pass


def stop_turn_processes(proc):
    """Stop the harness, its group and session, and whatever tools it left running, detached or not."""
    session = proc.pid if proc is not None else None
    if proc is not None:
        try: os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError): pass
    signal_processes(worker_processes(session), signal.SIGTERM)
    if proc is not None:
        try: proc.wait(timeout=2)
        except subprocess.TimeoutExpired: pass
    else:
        time.sleep(0.25)
    # What is left is killed. The first process of a harness session holds the session's orphans below it
    # (session_init.py), where they are found: it goes last, so that none is handed on to where it is not.
    for _ in range(40):
        left = worker_processes(session)
        firsts = session_firsts(left)
        others = [pid for pid in left if pid not in firsts]
        if not others:
            break
        signal_processes(others, signal.SIGKILL)
        time.sleep(0.05)
    if proc is not None:
        try: os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError): pass
        try: proc.wait(timeout=5)
        except subprocess.TimeoutExpired: pass
    # A process can start while the passes run (a forking tool): what is left is killed until none is.
    for _ in range(20):
        left = worker_processes(session)
        if not left:
            break
        signal_processes(left, signal.SIGKILL)
        time.sleep(0.1)
    else:
        sys.stderr.write(f'[acp-bridge] worker processes still running after the stop: {worker_processes(session)}\n')


def open_generation():
    """The generation a stopped bridge left running, if it has not ended."""
    turn_id = unended_generation()
    if turn_id is None:
        return None
    try:
        return turn_state.adopt(turn_state.archive / turn_id)
    except (OSError, ValueError):
        return None


turn_state = TurnState(slot_dir, workspace, os.environ['ACP_TRAJECTORY_DIR'], HARNESS,
                       keep_ignored=os.environ.get('AGENT_WORKSPACE_KEEP_IGNORED') == 'true',
                       tmp=os.environ.get('AGENT_TMP_DIR') or None)
# What an earlier bridge of this slot said or left: it is this bridge's to say whether the slot is blocked,
# and nothing an earlier one left running (it was killed) may go on beside the session this one serves.
try: (record_dir / 'blocked.json').unlink()
except OSError: pass
stop_turn_processes(None)
active_turn = open_generation()
# A first boot has nothing to recover: the state is what the worker's setup made.
earlier = unended_generation() is not None or any(
    path.parent.name != 'shutdown' for path in turn_state.archive.glob('*/manifest.json'))
if active_turn is None and earlier:
    # A generation without an end on record that cannot be continued either: the bridge was
    # stopped while ending it. Its end is published below, once the state it left is archived.
    orphaned_generation = unended_generation()
    recovery = turn_state.begin()
    turn_state.supersede(recovery)
    try:
        turn_state.finish(recovery, 'startup_recovery')
    except Exception as error:
        # The slot serves no session over state that could not be archived and cleared. The generation's
        # end is not published either: the account that would follow it could not be served. Shutdown
        # tries once more; the next bridge of the slot recovers again, and publishes the end when it has.
        block('startup recovery failed: ' + describe(error))
        orphaned_generation = None
        sys.stderr.write(f'[acp-bridge] {blocked}; this slot serves no session\n')
elif active_turn is not None:
    identity_stale = True
    sys.stderr.write(f'[acp-bridge] continuing open generation {active_turn.name}\n')
boot = begin(turn_state.archive / 'shutdown')
# Whether the workers have all of their harness's own tools, sub-agents among them (the run's pack says it).
OWN_TOOLS = os.environ.get('AGENT_HARNESS_TOOLS') == 'all'
# The bridge reports the worker's sessions, turns and tool calls for harness skills (acp_events.py), and a
# skill may ask to end a running turn; a turn that does not end within this time has its connection reset.
tap = EventTap(record_dir, AGENT_NAME, int(os.environ.get('ACP_EVENT_INPUT_CHARS', '2000')), callers=OWN_TOOLS,
               notices=HARNESS == 'copilot')
# How long a cancellation waits for the harness to take its input before it is stopped (or reset) instead.
INPUT_WAIT = 10
# The team's services are on this host: no proxy of the user's stands between them and the bridge.
local_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def show_again(since):
    """The notices in the tool results since `since` may not have come into the worker's conversation: its harness
    was ended before it kept them. The board shows them again, where a peer's message interrupts."""
    if os.environ.get('DIRECT_MESSAGES') != 'interrupt':
        return
    request = urllib.request.Request(f'{os.environ["BOARD_SERVICE_URL"].rstrip("/")}/unshown/{AGENT_NAME}',
        json.dumps(dict(since_ms=int(since * 1000) - 1000)).encode(),      # the bridge may have heard of it late
        {'Content-Type': 'application/json', 'X-Board-Token': os.environ.get('BOARD_TOKEN', '')}, method='POST')

    def ask():
        try:
            with local_opener.open(request, timeout=30) as response:
                response.read()
        except (OSError, ValueError) as error:
            sys.stderr.write(f'[acp-bridge] what the worker was shown last is not shown again ({describe(error)})\n')
    threading.Thread(target=ask, daemon=True).start()


def publish_onboard(turn, identity):
    """System lifecycle events use the same admission, WAL and rendering as notes."""
    board_ids = os.environ['BOARD_IDS'].split(',')
    if len(board_ids) != 1:
        raise ValueError('worker sessions require one context board')
    request = urllib.request.Request(os.environ['BOARD_SERVICE_URL'].rstrip('/') +
        '/board/' + board_ids[0].strip() + '/note', json.dumps(dict(
            thread_id=identity['worker'], turn_id=turn.name, type='ONBOARD',
            content=f'Account @{identity["username"]} is ready.', delegation_id=turn.name)).encode(),
        {'Content-Type': 'application/json', 'X-Board-Token': os.environ.get('BOARD_TOKEN', '')}, method='POST')
    with local_opener.open(request, timeout=5) as response:
        if json.load(response)['status'] != 'admitted':
            raise RuntimeError('context board rejected the worker lifecycle event')


def record_session_end(turn, reason):
    record = {'turn_id': turn.name, 'reason': reason}
    if reason == 'retire' and retire_more_work is not None:
        # The retiring worker's answer: with nothing left to do, the identity service closes the slot.
        record['more_work'] = retire_more_work
    publish_record(turn.name + '.end.json', record)


if orphaned_generation:
    # The router rotates the slot's account only when it reads a generation's end. Without this
    # record it would wait for ever, and the slot would refuse the account it still holds.
    publish_record(orphaned_generation + '.end.json', {'turn_id': orphaned_generation, 'reason': 'shutdown'})
    sys.stderr.write(f'[acp-bridge] generation {orphaned_generation} had not ended and cannot be continued; '
                     f'its end is recorded\n')


def end_generation(turn, reason):
    """Archive and clear the generation's state, then tell the router it ended. After a failure,
    ending it again goes on with what is left."""
    global active_turn, setup_pending, unfinished_end
    unfinished_end = reason
    for attempt in range(ARCHIVE_TRIES):
        try:
            if turn_state.active is not None:
                turn_state.finish(turn, reason)
            break
        except OSError as error:
            if attempt == ARCHIVE_TRIES - 1:
                raise
            sys.stderr.write(f'[acp-bridge] the state of turn {turn.name} was not archived ({error}); trying again\n')
            sys.stderr.flush()
            time.sleep(5)
    # The end is on record only now, when the harness has stopped and what the generation left is archived
    # and cleared: the router rotates the slot's account on it, the launcher stops a closed slot's bridge on
    # it, and a bridge that is started after this one was killed takes a generation without it for unended.
    for attempt in range(END_RECORD_TRIES):
        try:
            record_session_end(turn, reason)
            break
        except OSError as error:
            # A disk that is full for a moment: tried again, and the slot is not lost for it.
            if attempt == END_RECORD_TRIES - 1:
                raise
            sys.stderr.write(f'[acp-bridge] the end of turn {turn.name} was not recorded ({error}); trying again\n')
            sys.stderr.flush()
            time.sleep(2)
    # A generation whose setup never finished announced no session.
    if not setup_pending:
        tap.end_session(reason, **({'more_work': retire_more_work}
                                   if reason == 'retire' and retire_more_work is not None else {}))
    active_turn = None
    setup_pending = False
    unfinished_end = None


def start_failure_watch(client_sock, peer_id, harness_failure):
    """Copilot logs some terminal ACP failures long before it fails the prompt; reset the connection at once."""
    if HARNESS != 'copilot' or not os.environ.get('COPILOT_LOG_DIR'):
        return None
    # The worker's own log directory (copilot/config.py passes it as --log-dir): the user's other Copilot
    # sessions write theirs elsewhere.
    logs = Path(os.environ['COPILOT_LOG_DIR'])
    try:
        logs.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        sys.stderr.write(f'[acp-bridge] conn {peer_id} native failure monitor skipped ({error})\n')
        sys.stderr.flush()
        return None

    def on_failure(reason):
        harness_failure.set()
        sys.stderr.write(f'[acp-bridge] conn {peer_id} {reason}; resetting connection immediately\n')
        sys.stderr.flush()
        # EOF unblocks the client's pending ACP request, even mid-notification.
        try: client_sock.shutdown(socket.SHUT_RDWR)
        except OSError: pass

    try:
        watch = CopilotFailureWatch(logs, on_failure)
        watch.start()
    except (RuntimeError, OSError) as error:
        sys.stderr.write(f'[acp-bridge] conn {peer_id} native failure monitor skipped ({error})\n')
        sys.stderr.flush()
        return None
    mode = 'inotify' if watch.fd is not None else '50ms polling'
    sys.stderr.write(f'[acp-bridge] conn {peer_id} native failure monitor ready ({mode})\n')
    sys.stderr.flush()
    return watch


def open_session(peer_id):
    """Admit the router's connection and make the worker's account ready for a harness: the
    identity, the generation, whether the connection resumes it, and its open traces; or None
    when the connection is refused. Each step can be repeated, so a failure leaves the generation
    waiting for the next connection instead of in a state no session may use."""
    global active_turn, setup_pending, identity_stale, retire_more_work
    current = record_dir / 'current-turn.json'
    identity = json.loads(Path(os.environ['ACP_IDENTITY_FILE']).read_text())
    if identity['worker'] != AGENT_NAME:
        raise RuntimeError('session account belongs to another worker')
    if identity.get('retired'):
        sys.stderr.write('[acp-bridge] the slot is closed; refusing a session\n')
        return None
    resumed = active_turn is not None and not setup_pending
    if resumed:
        # A reconnect continues the open generation with its own account.
        if turn_record().get('username') != identity['username']:
            sys.stderr.write('[acp-bridge] account changed inside an open generation; refusing\n')
            return None
    else:
        # The identity service decides at rotation whether a slot is refilled: a replacement it
        # admitted before the cutoff starts, and no account is admitted after it.
        if current.exists() and not admitted(identity):
            sys.stderr.write('[acp-bridge] refresh cutoff reached; refusing a new session\n')
            return None
        if turn_record().get('username') == identity['username']:
            # The router must rotate the ended generation's account before
            # a reconnect can start another worker in the same slot.
            return None
        if active_turn is None:
            active_turn = turn_state.begin()
            setup_pending = True
            retire_more_work = None
    turn = active_turn
    if not resumed or identity_stale:
        control_path = Path(os.environ['AGENSH_RUN_CONTROL_FILE'])
        control = json.loads(control_path.read_text()) if control_path.is_file() else {}
        workers = os.environ.get('TEAM_WORKERS')
        turn_state.configure_identity(identity, os.environ['GITEA_HOST'], {
            **(control.get('mattermost') or {}),
            # The launcher records the team's size there once a worker was added or removed.
            **(control.get('team') or dict(workers=workers, last_worker=workers))})
        if not resumed:
            # Every generation starts on the team's current main: a first one's workspace is cloned.
            turn_state.refresh_repository(os.environ['GITEA_HOST'], os.environ['GITEA_ORG'],
                                          (os.environ.get('REPOS') or 'main').split(',')[0].strip() or 'main')
        if harness_setup:
            subprocess.run(harness_setup, check=True, timeout=120)
        install_instructions(HARNESS, CONFIG_ROOT / 'AGENTS.md', CONFIG_ROOT)
        if not resumed:
            update_manifest(turn, identity={key: identity[key] for key in
                ('worker', 'username', 'gitea_id', 'mattermost_id')})
        identity_stale = False
    # A resumed connection appends to its generation's traces.
    traces = {}
    try:
        for name in ('acp-in.jsonl', 'acp-out.jsonl', 'stderr.log'):
            traces[name] = (turn / name).open('ab', buffering=0)
        if not resumed:
            publish_record('current-turn.json', {'turn_id': turn.name, 'started_at_ms': int(time.time() * 1000),
                                                 'username': identity['username']})
            setup_pending = False
    except BaseException:
        for trace in traces.values(): trace.close()
        raise
    if resumed:
        tap.resume_session(turn.name, identity['username'])
        sys.stderr.write(f'[acp-bridge] conn {peer_id} resumes generation {turn.name}\n')
    else:
        # Account rotation/provisioning finished before this identity was
        # installed. Announce the ready handle before admitting its first prompt.
        try:
            publish_onboard(turn, identity)
        except Exception as error:
            # The note tells peers of the new account; the session does not depend on it.
            sys.stderr.write(f'[acp-bridge] conn {peer_id} ONBOARD not published ({describe(error)})\n')
        tap.begin_session(turn.name, identity['username'])
    return identity, turn, resumed, traces


def serve_connection(client_sock, peer_id):
    global unfinished_end, retire_more_work
    if blocked or bridge_stopping.is_set():
        client_sock.close()
        return
    # A connection that waited behind another's ending may be gone by now (its router gave up and connected
    # anew): no generation is begun for it.
    try:
        if client_sock.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) == b'':
            sys.stderr.write(f'[acp-bridge] conn {peer_id} was closed before it was served\n')
            client_sock.close()
            return
    except (BlockingIOError, InterruptedError):
        pass
    except OSError:
        client_sock.close()
        return
    try:
        session = open_session(peer_id)
    except Exception as error:
        # No harness has run for this connection, so nothing here needs cleaning up: the
        # router's next connection tries again.
        sys.stderr.write(f'[acp-bridge] conn {peer_id} session setup failed ({describe(error)}); '
                         'closing so the client reconnects\n')
        sys.stderr.flush()
        # The launcher reads it there: a worker whose sessions cannot be set up gets nothing done.
        tap.session_error('the session could not be set up: ' + describe(error))
        if not isinstance(error, Unreachable):
            now = time.monotonic()
            setup_failures['since'] = setup_failures['since'] or now
            setup_failures['count'] += 1
            if setup_failures['count'] >= SETUP_FAILURES and now - setup_failures['since'] >= SETUP_FAILURE_SECONDS:
                block(f'the set-up of a session has failed {setup_failures["count"]} times in '
                      f'{(now - setup_failures["since"]) / 60:.0f} minutes: ' + describe(error))
                sys.stderr.write(f'[acp-bridge] {blocked}; this slot serves no further session\n')
        client_sock.close()
        return
    setup_failures.update(since=None, count=0)
    if session is None:
        client_sock.close()
        return
    identity, turn, resumed, traces = session
    # The harness runs as this user, with the user's own environment and configuration, and with the
    # worker's account for the team's services.
    child_env = os.environ.copy()
    # GITEA_ACCESS_TOKEN is the name the Gitea MCP server reads: a harness that passes its MCP servers named
    # variables of its own environment (Codex) passes that one.
    child_env.update(GITEA_TOKEN=identity['gitea_token'], GITEA_ACCESS_TOKEN=identity['gitea_token'],
                     MATTERMOST_TOKEN=identity['mattermost_token'],
                     WORKER_ACCOUNT=identity['username'], ACP_TURN_ID=turn.name,
                     TMPDIR=str(turn_state.tmp), AGENSH_WORKER='1', AGENSH_WORKER_TAG=WORKER_TAG,
                     **{key: value for key, value in turn_state.git_environment().items()
                        if key in ('GIT_CONFIG_GLOBAL', 'GIT_TERMINAL_PROMPT')})
    retire_marker = record_dir / (turn.name + '.retire.json')
    sys.stderr.write(f"[acp-bridge] conn {peer_id} accepted, spawning {child_cmd}\n")
    sys.stderr.flush()
    harness_failure = threading.Event()
    failure_watch = start_failure_watch(client_sock, peer_id, harness_failure)
    proc = None
    spawned_at = time.time()
    # At the host's task limit the spawn fails, usually for a moment. The router's connection is taken by then,
    # and it would wait on it for the rest of the run: after three tries it is closed, and the router connects
    # again.
    for attempt in range(1, 4):
        try:
            # Below a first process of its session, which keeps what the harness leaves running where it
            # is found (session_init.py).
            proc = subprocess.Popen(
                [*OWN_PYTHON, str(Path(__file__).resolve().with_name('session_init.py')), *child_cmd],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                close_fds=True,
                env=child_env,
                cwd=str(workspace),
                start_new_session=True,
            )
            break
        except (BlockingIOError, OSError) as e:
            sys.stderr.write(
                f"[acp-bridge] conn {peer_id} SPAWN FAILED (attempt {attempt}/3): "
                f"{e.__class__.__name__}: {e}\n")
            sys.stderr.flush()
            if attempt < 3:
                time.sleep(2 * attempt)
    if proc is None:
        if failure_watch is not None:
            failure_watch.close()
        sys.stderr.write(
            f"[acp-bridge] conn {peer_id} ABANDONED after 3 spawn failures; "
            f"closing socket so the client reconnects\n")
        sys.stderr.flush()
        try: client_sock.shutdown(socket.SHUT_RDWR)
        except Exception: pass
        try: client_sock.close()
        except Exception: pass
        # A failed spawn is not a lifecycle end: the reconnect tries again.
        for trace in traces.values(): trace.close()
        return

    end_reason, stopped_at = 'disconnect', None
    turns_before = tap.turns
    watcher_stop = threading.Event()
    input_lock = threading.Lock()
    stop_lock = threading.Lock()
    stopping = threading.Event()
    prompt_condition = threading.Condition()
    pending_prompts = {}
    answered_here = set()     # prompts whose own answer from the harness is not passed on (supersede)
    superseded = set()        # those of them of which it is not known yet that the harness has turned from them
    given = {}                # the prompts that wait: when each was sent, and its text
    output_lock = threading.Lock()
    hearing = threading.Lock()          # what the harness says is read by one at a time (supersede answers in its place)
    used = UsageRecord(turn / USAGE_FILE, HARNESS, identity['username']) if USAGE_OVER_ACP else None
    used_lock = threading.Lock()
    usage_log = SessionLog(used, spawned_at, agent=tap.agent_works if OWN_TOOLS else None) if HARNESS == 'copilot' else None

    def read_usage():
        # A worker's prompt may last for hours: its calls are counted as the log of the session gets them, and
        # once more when the harness has stopped.
        last = usage_log is None
        while not last:
            last = watcher_stop.wait(USAGE_LOG_SECONDS)
            with used_lock:
                for session_id in list(turn_state.sessions):
                    usage_log.read(session_id)

    def note_sessions(message):
        # The native sessions of this generation, for its archive: named when one is opened, loaded or prompted.
        for holder in (message.get('params'), message.get('result')):
            if isinstance(holder, dict) and isinstance(holder.get('sessionId'), str):
                turn_state.note_session(holder['sessionId'])

    def observe_requests(data):
        tap.to_harness(data)
        for line in data:
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(message, dict):
                continue
            note_sessions(message)
            if message.get('method') == 'session/prompt' and message.get('id') is not None:
                session_id = message.get('params', {}).get('sessionId')
                if session_id:
                    with prompt_condition:
                        pending_prompts[message['id']] = session_id
                        given[message['id']] = time.time(), '\n'.join(
                            str(block.get('text')) for block in message['params'].get('prompt') or [])

    def observe_responses(data):
        with hearing:
            tap.from_harness(data)
        if superseded:
            with prompt_condition:
                superseded.clear()
                prompt_condition.notify_all()
        for line in data:
            # Most lines are message chunks: only a reply names a new session or settles a prompt.
            if UPDATE_BYTES.search(line):
                continue
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(message, dict):
                continue
            if message.get('method') == AGENTS_METHOD:
                for agent in (message.get('params') or {}).get('agents') or []:
                    turn_state.note_session(agent.get('sessionId'))
            if 'method' not in message and message.get('id') is not None:
                note_sessions(message)
                with prompt_condition:
                    prompted = pending_prompts.pop(message['id'], None)
                    given.pop(message['id'], None)
                    prompt_condition.notify_all()
                result = message.get('result')
                if used is not None and prompted and isinstance(result, dict) and result.get('usage'):
                    with used_lock:
                        if HARNESS == 'opencode':
                            used.called(acp_usage(result['usage']), prompted)
                        else:
                            used.advance(acp_usage(result['usage']), prompted)

    def end_child():
        """Cancel live ACP work before any EOF or process-tree teardown."""
        nonlocal end_reason, stopped_at
        with stop_lock:
            if stopping.is_set():
                return
            stopped_at = time.time()
            # A harness that stopped reading its input leaves a write to it blocked under the input lock: then
            # there is no cancelling it, only stopping it.
            locked = input_lock.acquire(timeout=INPUT_WAIT)
            sessions = set()
            try:
                stopping.set()
                if bridge_stopping.is_set() and end_reason == 'disconnect':
                    end_reason = 'shutdown'
                if not locked:
                    sys.stderr.write('[acp-bridge] the harness does not read its input; stopping it uncancelled\n')
                else:
                    with prompt_condition:
                        # A failed native session cannot settle a cancellation; stop it at once.
                        sessions = set() if harness_failure.is_set() else set(pending_prompts.values())
                for session_id in sessions:
                    cancel = (json.dumps(dict(jsonrpc='2.0', method='session/cancel',
                        params=dict(sessionId=session_id))) + '\n').encode()
                    try:
                        traces['acp-in.jsonl'].write(cancel)
                        proc.stdin.write(cancel)
                        proc.stdin.flush()
                    except (BrokenPipeError, OSError):
                        # The harness is gone: nothing will settle a cancellation.
                        sessions = set()
                        break
            finally:
                if locked:
                    input_lock.release()
            if sessions:
                with prompt_condition:
                    settled = prompt_condition.wait_for(lambda: not pending_prompts, timeout=3)
                sys.stderr.write(f'[acp-bridge] ACP cancellation settled={settled}\n')
            # Keep stdin open while stopping. Closing it first triggers native
            # disposal while an active prompt/background callback is still live.
            stop_turn_processes(proc)
            # The harness is stopped: a write that was blocked on it has failed and let the lock go.
            if input_lock.acquire(timeout=INPUT_WAIT):
                try: proc.stdin.close()
                except (BrokenPipeError, OSError): pass
                finally: input_lock.release()

    def interrupt_turn():
        """A harness skill asked to end the running turn. Cancel it natively, as the router would; if the
        harness does not end the turn in time, reset the connection, and the router reloads the session."""
        if not input_lock.acquire(timeout=INPUT_WAIT):
            # The harness does not read its input: the connection is reset, and the router reloads the session.
            sys.stderr.write(f'[acp-bridge] turn {turn.name}: the harness does not read its input; resetting\n')
            try: client_sock.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            end_child()     # the thread that would do it is the one that waits in the write
            return
        try:
            with prompt_condition:
                waiting = dict(pending_prompts)
            if stopping.is_set() or not waiting:
                return
            for session_id in set(waiting.values()):
                cancel = (json.dumps(dict(jsonrpc='2.0', method='session/cancel',
                    params=dict(sessionId=session_id))) + '\n').encode()
                try:
                    traces['acp-in.jsonl'].write(cancel)
                    proc.stdin.write(cancel)
                    proc.stdin.flush()
                except (BrokenPipeError, OSError):
                    return
        finally:
            input_lock.release()
        sys.stderr.write(f'[acp-bridge] turn {turn.name}: running prompt cancelled at a harness skill\'s request\n')
        reset_unless(lambda: not (set(waiting) & set(pending_prompts)))

    def reset_unless(ended):
        def reset_if_unsettled():
            with prompt_condition:
                settled = prompt_condition.wait_for(ended, timeout=INTERRUPT_GRACE)
            if not settled and not stopping.is_set():
                sys.stderr.write(f'[acp-bridge] the cancelled prompt did not end in {INTERRUPT_GRACE:g}s; '
                                 'resetting the connection\n')
                try: client_sock.shutdown(socket.SHUT_RDWR)
                except OSError: pass
        try:
            threading.Thread(target=reset_if_unsettled, daemon=True).start()
        except (RuntimeError, OSError) as error:
            sys.stderr.write(f'[acp-bridge] conn {peer_id} interrupt grace thread failed ({error}); '
                             'resetting the connection immediately\n')
            try: client_sock.shutdown(socket.SHUT_RDWR)
            except OSError: pass

    def supersede(line):
        """Copilot ends its running prompt when it is given the next one, and its sub-agents go on; a cancellation
        ends those too. So one that a prompt follows is not for it: the prompt is answered here, and Copilot's own
        answer to it, which comes when the next one is done, goes no further. One that is ended as it comes is not
        always in the conversation (`kept`)."""
        if HARNESS != 'copilot' or b'session/cancel' not in line:
            return False
        message = next(decoded([line]), {})
        if message.get('method') != 'session/cancel' or not prompt_follows(message.get('params') or {}):
            return False
        with prompt_condition:
            waiting = {prompt: (pending_prompts[prompt], *given[prompt]) for prompt in set(pending_prompts) - answered_here}
            answered_here.update(waiting)
            superseded.update(waiting)
        with used_lock:
            kept = {prompt: usage_log.has(session, text, at) for prompt, (session, at, text) in waiting.items()}
        answers = [json.dumps(dict(jsonrpc='2.0', id=prompt, result=cancelled(kept[prompt]))).encode() for prompt in waiting]
        with hearing:
            tap.from_harness(answers)
        with output_lock:
            client_sock.sendall(b''.join(answer + b'\n' for answer in answers))
        reset_unless(lambda: not (set(waiting) & superseded))
        return True

    def passed_on(line):
        """Whether a line of the harness is for the router: not its answer to a prompt that was answered here."""
        if not answered_here or UPDATE_BYTES.search(line):
            return True
        message = next(decoded([line]), {})
        return 'method' in message or message.get('id') not in answered_here

    def watch_session():
        nonlocal end_reason
        global retire_more_work
        while not watcher_stop.wait(0.1):
            # What the worker leaves in its directory must not end this watch: retirement depends on it.
            try:
                if read_interrupt(record_dir, turn.name):
                    interrupt_turn()
            except Exception as error:
                sys.stderr.write(f'[acp-bridge] interrupt check failed: {type(error).__name__}: {error}\n')
            marker = read_worker_file(retire_marker)
            if marker is not None:
                # The board publishes the marker when it admits the worker's RETIRE, with the worker's answer
                # to whether anything is left to do.
                try:
                    answer = json.loads(marker).get('more_work')
                except (ValueError, AttributeError):
                    answer = None
                retire_more_work = answer if isinstance(answer, bool) else None
                # The generation's end is recorded when it has ended (end_generation): until then the marker
                # stays, and a bridge that takes this one's place finds the retirement in it.
                end_reason = 'retire'
                sys.stderr.write(f'[acp-bridge] ending turn {turn.name}: retire (more work: {retire_more_work})\n')
                try: client_sock.shutdown(socket.SHUT_RDWR)
                except OSError: pass
                end_child()
                return

    def sock_to_child():
        buffered = b''
        try:
            while True:
                b = client_sock.recv(65536)
                if not b: break
                with input_lock:
                    if stopping.is_set():
                        break
                    buffered += b
                    lines = buffered.split(b'\n')
                    buffered = lines.pop()
                    for line in lines:
                        if supersede(line):
                            continue
                        observe_requests([line])
                        traces['acp-in.jsonl'].write(line + b'\n')
                        proc.stdin.write(line + b'\n')
                    proc.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        finally:
            end_child()

    def child_to_sock():
        connected = True
        buffered = b''
        try:
            while True:
                b = proc.stdout.read(65536)
                if not b: break
                traces['acp-out.jsonl'].write(b)
                buffered += b
                lines = buffered.split(b'\n')
                buffered = lines.pop()
                observe_responses(lines)
                if connected:
                    try:
                        with output_lock:
                            client_sock.sendall(b''.join(tap.answer(line) + b'\n' for line in lines if passed_on(line)))
                    except (BrokenPipeError, OSError):
                        connected = False  # Drain final ACP bytes into the archive.
        except (BrokenPipeError, OSError):
            pass
        finally:
            try: client_sock.shutdown(socket.SHUT_WR)
            except Exception: pass

    t1 = threading.Thread(target=sock_to_child, daemon=True)
    t2 = threading.Thread(target=child_to_sock, daemon=True)
    def stderr_to_log():
        # Read to its end, whatever becomes of what is read: a harness whose error output nobody reads
        # blocks on it as soon as the pipe is full, and its turn hangs.
        while True:
            try:
                b = proc.stderr.read(65536)
            except (OSError, ValueError):
                break
            if not b: break
            for write in (traces['stderr.log'].write, sys.stderr.buffer.write):
                try: write(b)
                except (OSError, ValueError): pass
            try: sys.stderr.buffer.flush()
            except (OSError, ValueError): pass
    t3 = threading.Thread(target=stderr_to_log, daemon=True)
    watcher = threading.Thread(target=watch_session, daemon=True)
    usage_reader = threading.Thread(target=read_usage, daemon=True)
    pump_threads = [t1, t2, t3, watcher, usage_reader]
    started_ok = True
    for thread in pump_threads:
        try:
            thread.start()
        except (RuntimeError, OSError) as error:
            started_ok = False
            sys.stderr.write(
                f'[acp-bridge] conn {peer_id} thread start failed ({error}); '
                f'stopping child and closing socket so the client reconnects\n')
            sys.stderr.flush()
            break
    if started_ok:
        proc.wait()
        if not stopping.is_set() and proc.returncode and tap.turns == turns_before:
            # The harness ended by itself before it took a prompt. The router only finds the connection closed
            # and makes the next; the launcher reads it here.
            tap.session_error(f'the harness ended (status {proc.returncode}) before it took a prompt; '
                              f'its last words are in {turn.name}/stderr.log')
    else:
        end_child()
        try: proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            stop_turn_processes(proc)
    if failure_watch is not None:
        failure_watch.close()
    if harness_failure.is_set() and end_reason == 'disconnect':
        end_reason = 'harness_failure'
    watcher_stop.set()
    for thread in (watcher, usage_reader):
        if thread.ident is not None:
            thread.join(timeout=10)
    if end_reason in GENERATION_ENDS:
        # The generation is over from here on, whether or not ending it succeeds.
        unfinished_end = end_reason
    stop_turn_processes(proc)
    try: client_sock.shutdown(socket.SHUT_RDWR)
    except OSError: pass
    for thread in (t1, t2, t3):
        if thread.ident is not None:
            # Longer than the wait for a cancellation to settle (end_child), which may run in t1.
            thread.join(timeout=5)
    try: client_sock.close()
    except Exception: pass
    if bridge_stopping.is_set() and end_reason not in GENERATION_ENDS:
        end_reason = 'shutdown'
    if any(thread.ident is not None and thread.is_alive() for thread in pump_threads):
        raise RuntimeError('turn processes or trajectory writers did not stop')
    for trace in traces.values(): trace.close()
    if end_reason in GENERATION_ENDS:
        end_generation(turn, end_reason)
        try: retire_marker.unlink(missing_ok=True)
        except OSError: pass
    else:
        tap.close_connection()
        # What the harness was given after it last said something, it may not have read or kept.
        show_again(min(tap.heard, stopped_at or tap.heard))
        sys.stderr.write(f'[acp-bridge] conn {peer_id} ended ({end_reason}); '
                         f'generation {turn.name} stays open for the reconnect\n')
    sys.stderr.write(f"[acp-bridge] conn {peer_id} child exited rc={proc.returncode}\n")
    sys.stderr.flush()


def serve(client_sock, peer_id):
    global blocked
    with active_lock:
        active_clients.add(client_sock)
        active_threads.add(threading.current_thread())
    try:
        with turn_lock:
            serve_connection(client_sock, peer_id)
    except Exception as error:
        block(describe(error))
        sys.stderr.write(f'[acp-bridge] conn {peer_id} failed ({blocked}); this slot serves no further session\n')
        sys.stderr.flush()
        client_sock.close()
    finally:
        with active_lock:
            active_clients.discard(client_sock)
            active_threads.discard(threading.current_thread())

def shutdown(*_):
    bridge_stopping.set()
    try: server.close()
    except OSError: pass
    with active_lock:
        clients = list(active_clients)
    for client in clients:
        try: client.shutdown(socket.SHUT_RDWR)
        except OSError: pass

signal.signal(signal.SIGTERM, shutdown)
signal.signal(signal.SIGINT, shutdown)
server.settimeout(0.5)
peer_counter = 0
try:
    while not bridge_stopping.is_set():
        try:
            client, _ = server.accept()
        except socket.timeout:
            continue
        except OSError:
            if bridge_stopping.is_set():
                break
            raise
        peer_counter += 1
        try:
            threading.Thread(target=serve, args=(client, peer_counter), daemon=True).start()
        except (RuntimeError, OSError) as error:
            sys.stderr.write(
                f'[acp-bridge] conn {peer_counter} handler thread start failed ({error}); '
                f'closing socket so the client reconnects\n')
            sys.stderr.flush()
            try: client.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            try: client.close()
            except OSError: pass
finally:
    shutdown()
    deadline = time.monotonic() + 540
    with active_lock:
        threads = list(active_threads)
    for thread in threads:
        if thread.ident is not None:
            thread.join(timeout=max(0, deadline - time.monotonic()))
    try:
        # The generation is ended only over state that nothing is still writing. When that cannot
        # be had, this boot's record says why and the state stays where it is.
        unsafe = None
        if any(thread.is_alive() for thread in threads):
            unsafe = 'a session is still stopping'
        else:
            settled = time.monotonic() + 5
            while True:
                stop_turn_processes(None)
                if not worker_processes():
                    break
                if time.monotonic() >= settled:
                    unsafe = 'worker processes did not stop'
                    break
        if unsafe:
            finish_boot(boot, unsafe)
            raise RuntimeError(unsafe + '; preserve state')
        unfinished = None
        if active_turn is not None:
            # A generation still open at shutdown, such as one whose router is gone, ends with the
            # run. One whose end failed earlier is ended again here, for the reason it ended.
            try:
                end_generation(active_turn, unfinished_end or 'shutdown')
            except Exception as error:
                # Its own manifest records the failure.
                unfinished = f'generation {active_turn.name} could not be ended ({describe(error)})'
                sys.stderr.write(f'[acp-bridge] {unfinished}\n')
        elif turn_state.active is not None:
            # What the recovery at this bridge's start could not archive and clear: tried once more.
            try:
                turn_state.finish(turn_state.active, 'startup_recovery')
            except Exception as error:
                unfinished = f'the state an earlier generation left could not be archived ({describe(error)})'
                sys.stderr.write(f'[acp-bridge] {unfinished}\n')
        finish_boot(boot, unfinished)
        print('[acp-bridge] shutdown complete', file=sys.stderr, flush=True)
        if unfinished:
            raise RuntimeError(unfinished + '; preserve state')
    finally:
        try: os.unlink(sock_path)
        except FileNotFoundError: pass
