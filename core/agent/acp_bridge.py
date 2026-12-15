#!/usr/bin/env python3
"""Supervise native ACP sessions, preserving trajectories before worker refresh."""
import os, sys, socket, subprocess, threading, signal, time, json, uuid
from pathlib import Path
import urllib.request
from archive import begin, ignored, save, update_manifest
from acp_events import EventTap, read_interrupt, read_worker_file
from acp_watchdog import CopilotFailureWatch

def usage():
    sys.stderr.write("usage: acp_bridge.py <sock-path> <uid> <gid> -- <child-cmd...>\n")
    sys.exit(2)

if "--" not in sys.argv:
    usage()
sep = sys.argv.index("--")
if sep != 4:
    usage()
sock_path = sys.argv[1]
sock_uid = int(sys.argv[2])
sock_gid = int(sys.argv[3])
child_cmd = sys.argv[sep+1:]
if not child_cmd:
    usage()

# Cleanup stale socket
try: os.unlink(sock_path)
except FileNotFoundError: pass

server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sock_path)
os.chmod(sock_path, 0o660)
try:
    os.chown(sock_path, sock_uid, sock_gid)
except PermissionError:
    pass
server.listen(8)
sys.stderr.write(f"[acp-bridge] listening at {sock_path} (mode 0660 {sock_uid}:{sock_gid})\n")
sys.stderr.flush()

# --- Child privilege drop (pbench bin anti-reverse) ----------------------------
# ProgramBench requires the agent to be able to *run* the reference binary
# but not *read* its bytes. That is enforced by mounting the bin root:root
# mode 0111 and running the agent (the spawned ACP child) as a non-root
# user, which the kernel then denies read access to.
#
# ACP_CHILD_UID must identify an unprivileged worker; ACP_CHILD_GID defaults
# to the same value. The Compose fleet supplies these credentials.
#
# Implementation note: Popen(user=, group=) does NOT clear the root
# supplementary group (child ends up groups=<gid>,0). That is harmless for the 0111 read-protection (mode 0111
# has no read bit for owner/group/other), so we do not need extra_groups=[].
# We keep the current uid's groups to avoid surprising the agent's normal
# tooling.
_child_uid_env = os.environ.get("ACP_CHILD_UID", "").strip()
_child_gid_env = os.environ.get("ACP_CHILD_GID", "").strip()
_child_popen_kwargs = {}
if _child_uid_env:
    _drop_uid = int(_child_uid_env)
    # Default the gid to the uid when only ACP_CHILD_UID is given.
    _drop_gid = int(_child_gid_env) if _child_gid_env else _drop_uid
    _child_popen_kwargs["user"] = _drop_uid
    _child_popen_kwargs["group"] = _drop_gid
    sys.stderr.write(
        f"[acp-bridge] child privilege drop ENABLED: spawning children as "
        f"uid={_drop_uid} gid={_drop_gid}\n"
    )
    sys.stderr.flush()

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
if not _child_uid_env or int(_child_uid_env) == 0:
    raise RuntimeError('worker sessions require an unprivileged ACP_CHILD_UID')
from worker_session import TurnState, own_directory
from run_control import admitted
from harness_config import install_instructions
# A standalone worker, such as a harness skill's agent, keeps its native conversation on
# reconnect. Only team agents have a provisioned identity and participate in session refresh.
turn_state = None
state_root = Path(os.environ.get('AGENT_HOME', '/opt/data')).absolute()
# The task's workspace: ProgramBench workers use /work; AGENT_WORKSPACE can override it.
workspace = os.environ.get('AGENT_WORKSPACE', '/work')
# The entrypoint writes the role prompt and MCP config here, outside a task repository.
CONFIG_ROOT = '/work'
# Sessions start in the workspace; native harnesses require their process to start there too.
if os.environ.get('AGENT_WORKSPACE'):
    _child_popen_kwargs['cwd'] = workspace
# Harnesses other than Copilot keep native config, including MCP credentials,
# in HOME. Session refresh clears HOME, so rebuild it from each identity's MCP config.
harness_setup = json.loads(os.environ.get('ACP_HARNESS_SETUP') or '[]')
# A worker generation ends only by retiring or at shutdown. A connection failure, a
# harness failure or a bridge restart keeps it, and the reconnecting router reloads
# its native session.
GENERATION_ENDS = ('retire', 'shutdown')
active_turn = None
# The open generation has begun but is not ready for a prompt: its setup failed part-way, and the
# next connection repeats it.
setup_pending = False
# A bridge that starts inside an open generation finds the files the entrypoint wrote again for
# the slot's first account; the generation's own account is installed before it is served.
identity_stale = False
# How the open generation ended, when ending it failed; shutdown ends it for the same reason.
unfinished_end = None
# A generation an earlier bridge neither ended nor left in a state to continue.
orphaned_generation = None


def unended_generation():
    """The id of the generation current-turn.json names, unless its end is on record."""
    try:
        current = json.loads(read_worker_file(Path(sock_path).parent / 'current-turn.json') or b'null')
    except ValueError:
        return None
    if not isinstance(current, dict):
        return None
    turn_id = str(current.get('turn_id') or '')
    if '/' in turn_id or turn_id in ('', '.', '..') or (Path(sock_path).parent / (turn_id + '.end.json')).exists():
        return None
    return turn_id


def turn_record():
    """What current-turn.json says ({} when it says nothing a bridge wrote): the file is in the worker's
    directory, so it is read without following a link or waiting."""
    try:
        record = json.loads(read_worker_file(Path(sock_path).parent / 'current-turn.json') or b'{}')
    except ValueError:
        return {}
    return record if isinstance(record, dict) else {}


def open_generation():
    """The generation a stopped bridge left running, if it has not ended."""
    turn_id = unended_generation()
    if turn_id is None:
        return None
    try:
        return turn_state.adopt(turn_state.archive / turn_id)
    except (OSError, ValueError):
        return None


if os.environ.get('ACP_IDENTITY_FILE'):
    turn_state = TurnState(os.environ['HOME'], workspace,
        os.environ.get('ACP_TRAJECTORY_DIR', '/opt/trajectories'),
        _drop_uid, _drop_gid, os.environ.get('COPILOT_HOME'),
        state_root=state_root, scratch_dirs=('/tmp', '/var/tmp', '/dev/shm'), config_root=CONFIG_ROOT,
        keep_ignored=os.environ.get('AGENT_WORKSPACE_KEEP_IGNORED') == 'true')
    active_turn = open_generation()
    # A first boot has nothing to recover: the state is what the image and the entrypoint made.
    earlier = unended_generation() is not None or any(turn_state.archive.glob('*/manifest.json'))
    if active_turn is None and earlier:
        # A generation without an end on record that cannot be continued either: the bridge was
        # stopped while ending it. Its end is published below, once the state it left is archived.
        orphaned_generation = unended_generation()
        recovery = turn_state.begin()
        turn_state.supersede(recovery)
        try:
            turn_state.finish(recovery, 'startup_recovery')
        except Exception as error:
            # The slot stays blocked (its state could not be archived and cleared), and the container is
            # not restarted again and again for it: the manifest and this line say why.
            sys.stderr.write(f'[acp-bridge] startup recovery failed: {type(error).__name__}: {error}\n')
    elif active_turn is not None:
        identity_stale = True
        sys.stderr.write(f'[acp-bridge] continuing open generation {active_turn.name}\n')
archive = begin(state_root, archive_root=turn_state.archive / 'shutdown' if turn_state else None)
# Team workers report their sessions, turns and tool calls for harness skills (acp_events.py), and a
# skill may ask to end a running turn; a turn that does not end within this time has its connection reset.
tap = (EventTap(Path(sock_path).parent, os.environ['AGENT_NAME'],
                int(os.environ.get('ACP_EVENT_INPUT_CHARS', '2000')))
       if turn_state else None)
INTERRUPT_GRACE = float(os.environ.get('ACP_INTERRUPT_GRACE_SECONDS', '60'))
# How long a cancellation waits for the harness to take its input before it is stopped (or reset) instead.
INPUT_WAIT = 10


def worker_processes():
    """The worker's live processes in this agent container; one that has exited but is not yet
    reaped is not among them."""
    result = []
    for path in Path('/proc').iterdir():
        if not path.name.isdigit():
            continue
        try:
            status = dict(line.split(':', 1) for line in (path / 'status').read_text().splitlines() if ':' in line)
            if int(status['Uid'].split()[0]) == _drop_uid and not status.get('State', '').strip().startswith('Z'):
                result.append(int(path.name))
        except (OSError, KeyError, IndexError, ValueError):
            pass
    return result


def stop_turn_processes(proc):
    """Stop both the harness group and detached tools in this agent container."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if proc is not None:
            try: os.killpg(proc.pid, sig)
            except ProcessLookupError: pass
        for pid in worker_processes():
            try: os.kill(pid, sig)
            except ProcessLookupError: pass
        if sig == signal.SIGTERM and proc is not None:
            try: proc.wait(timeout=2)
            except subprocess.TimeoutExpired: pass
        elif sig == signal.SIGTERM:
            time.sleep(0.25)
    if proc is not None:
        proc.wait(timeout=5)
    # A process can start while the passes run (a forking tool): what is left is killed until none is.
    for _ in range(20):
        left = worker_processes()
        if not left:
            break
        for pid in left:
            try: os.kill(pid, signal.SIGKILL)
            except ProcessLookupError: pass
        time.sleep(0.1)
    else:
        sys.stderr.write(f'[acp-bridge] worker processes still running after the stop: {worker_processes()}\n')

def publish_onboard(turn, identity):
    """System lifecycle events use the same admission, WAL and rendering as notes."""
    board_ids = os.environ['BOARD_IDS'].split(',')
    if len(board_ids) != 1:
        raise ValueError('worker sessions require one context board')
    request = urllib.request.Request(os.environ['BOARD_SERVICE_URL'].rstrip('/') +
        '/board/' + board_ids[0].strip() + '/note', json.dumps(dict(
            thread_id=identity['worker'], turn_id=turn.name, type='ONBOARD',
            content=f'Account @{identity["username"]} is ready.', delegation_id=turn.name)).encode(),
        {'Content-Type': 'application/json'}, method='POST')
    with urllib.request.urlopen(request, timeout=5) as response:
        if json.load(response)['status'] != 'admitted':
            raise RuntimeError('context board rejected the worker lifecycle event')


def publish_record(name, value):
    """Publish a small JSON record beside the socket. That directory is the worker's, so the
    record is created under an unused name and renamed into place: a link the worker left at
    either name is replaced, never followed."""
    directory = os.open(Path(sock_path).parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        temporary = f'.{name}.{uuid.uuid4().hex[:8]}.tmp'
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644,
                             dir_fd=directory)
        try:
            with os.fdopen(descriptor, 'w') as output:
                json.dump(value, output)
                output.flush()
                os.fchmod(output.fileno(), 0o644)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            try: os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError: pass
            raise
    finally:
        os.close(directory)


def record_session_end(turn, reason):
    publish_record(turn.name + '.end.json', {'turn_id': turn.name, 'reason': reason})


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
    if turn_state.active is not None:
        turn_state.finish(turn, reason)
    record_session_end(turn, reason)
    # A generation whose setup never finished announced no session.
    if tap and not setup_pending:
        tap.end_session(reason)
    active_turn = None
    setup_pending = False
    unfinished_end = None


def describe(error):
    """An error for the log, without the arguments of a command that failed."""
    if isinstance(error, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        command = error.cmd if isinstance(error.cmd, str) else error.cmd[0]
        outcome = (f'exited {error.returncode}' if isinstance(error, subprocess.CalledProcessError)
                   else 'timed out')
        return f'{type(error).__name__}: {Path(str(command)).name} {outcome}'
    return f'{type(error).__name__}: {error}'

def start_failure_watch(client_sock, peer_id, harness_failure):
    """Copilot logs some terminal ACP failures long before it fails the prompt; reset the connection at once."""
    if os.environ.get('AGENT_HARNESS') != 'copilot':
        return None
    logs = (turn_state.native if turn_state else
            Path(os.environ.get('COPILOT_HOME') or Path(os.environ['HOME']) / '.copilot')) / 'logs'
    try:
        for path in (logs.parent, logs):
            own_directory(path, _drop_uid, _drop_gid)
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

    watch = CopilotFailureWatch(logs, on_failure)
    try:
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
    """Admit a team worker's connection and make its account's state ready for a harness: the
    identity, the generation, whether the connection resumes it, and its open traces; or None
    when the connection is refused. Each step can be repeated, so a failure leaves the generation
    waiting for the next connection instead of in a state no session may use."""
    global active_turn, setup_pending, identity_stale
    current = Path(sock_path).parent / 'current-turn.json'
    identity = json.loads(Path(os.environ['ACP_IDENTITY_FILE']).read_text())
    if identity['worker'] != os.environ['AGENT_NAME']:
        raise RuntimeError('session account belongs to another worker')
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
    turn = active_turn
    if not resumed or identity_stale:
        control_path = Path(os.environ.get('AGENSH_RUN_CONTROL_FILE', '/run/agensh/control/run.json'))
        control = json.loads(control_path.read_text()) if control_path.is_file() else {}
        turn_state.configure_identity(identity, os.environ['GITEA_HOST'], control.get('mattermost'))
        if not resumed and current.exists():
            turn_state.refresh_repository(os.environ['GITEA_HOST'], os.environ['GITEA_ORG'],
                                          (os.environ.get('REPOS') or 'main').split(',')[0].strip() or 'main')
            # A checkout rooted at /work may itself track AGENTS.md or MCP
            # config. Keep the system role and ready credentials authoritative.
            turn_state.configure_identity(identity, os.environ['GITEA_HOST'], control.get('mattermost'))
        if harness_setup:
            subprocess.run(harness_setup, check=True, timeout=120)
        if Path(workspace) != Path(CONFIG_ROOT):
            install_instructions(os.environ['AGENT_HARNESS'], Path(CONFIG_ROOT) / 'AGENTS.md')
        if not resumed:
            update_manifest(turn, identity={key: identity[key] for key in
                ('worker', 'username', 'gitea_id', 'mattermost_id')})
        identity_stale = False
    own_directory(turn_state.home / '.turn-tmp', _drop_uid, _drop_gid)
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
        if tap:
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
        if tap:
            tap.begin_session(turn.name, identity['username'])
    return identity, turn, resumed, traces


def serve_connection(client_sock, peer_id):
    global unfinished_end
    if blocked or bridge_stopping.is_set():
        client_sock.close()
        return
    turn = None
    traces = {}
    # The harness inherits this environment: the entrypoint points HOME at the worker's own state.
    child_env = os.environ.copy()
    # The bridge runs root's commands from the system's directories; the harness has the image's PATH.
    child_path = child_env.pop('ACP_CHILD_PATH', None)
    if child_path:
        child_env['PATH'] = child_path
    if turn_state:
        try:
            session = open_session(peer_id)
        except Exception as error:
            # No harness has run for this connection, so nothing here needs cleaning up: the
            # router's next connection tries again.
            sys.stderr.write(f'[acp-bridge] conn {peer_id} session setup failed ({describe(error)}); '
                             'closing so the client reconnects\n')
            sys.stderr.flush()
            client_sock.close()
            return
        if session is None:
            client_sock.close()
            return
        identity, turn, resumed, traces = session
        child_env.update(GITEA_TOKEN=identity['gitea_token'], MATTERMOST_TOKEN=identity['mattermost_token'],
                         WORKER_ACCOUNT=identity['username'], ACP_TURN_ID=turn.name)
        retire_marker = Path(sock_path).parent / (turn.name + '.retire.json')
        child_env['TMPDIR'] = str(Path(os.environ['HOME']) / '.turn-tmp')
    sys.stderr.write(f"[acp-bridge] conn {peer_id} accepted, spawning {child_cmd}\n")
    sys.stderr.flush()
    # The spawn CAN fail, and an unhandled failure loses the whole agent silently.
    #
    # When pbench.slice reaches its TasksMax, Popen raises BlockingIOError
    # [Errno 11], and an uncaught exception kills this thread -- leaving
    # client_sock ACCEPTED with no child behind it. The router has already
    # logged "socket established" and sent initialize; it waits on that dead
    # socket for the rest of the run, and the agent never recovers, because a
    # per-connection bridge never notices, PID 1 stays alive, and docker's
    # restart policy never fires.
    #
    # Closing the socket is what makes it self-healing: the router's reconnect
    # loop already retries, it just needs the chance. Retry briefly first --
    # EAGAIN under a task ceiling is usually transient once a peer exits.
    harness_failure = threading.Event()
    failure_watch = start_failure_watch(client_sock, peer_id, harness_failure)
    proc = None
    for attempt in range(1, 4):
        try:
            proc = subprocess.Popen(
                child_cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if turn else sys.stderr,
                bufsize=0,
                close_fds=True,
                env=child_env,
                start_new_session=True,
                **_child_popen_kwargs,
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
        # Give the client a closed socket rather than a silent black hole.
        sys.stderr.write(
            f"[acp-bridge] conn {peer_id} ABANDONED after 3 spawn failures; "
            f"closing socket so the client reconnects\n")
        sys.stderr.flush()
        try: client_sock.shutdown(socket.SHUT_RDWR)
        except Exception: pass
        try: client_sock.close()
        except Exception: pass
        if turn:
            # A failed spawn is not a lifecycle end: the reconnect tries again.
            for trace in traces.values(): trace.close()
        return

    end_reason = 'disconnect'
    watcher_stop = threading.Event()
    input_lock = threading.Lock()
    stop_lock = threading.Lock()
    stopping = threading.Event()
    prompt_condition = threading.Condition()
    pending_prompts = {}

    def observe_requests(data):
        if tap and turn:
            tap.to_harness(data)
        for line in data:
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(message, dict):
                continue
            if message.get('method') == 'session/prompt' and message.get('id') is not None:
                session_id = message.get('params', {}).get('sessionId')
                if session_id:
                    with prompt_condition:
                        pending_prompts[message['id']] = session_id

    def observe_responses(data):
        if tap and turn:
            tap.from_harness(data)
        for line in data:
            try:
                message = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(message, dict):
                continue
            if 'method' not in message and message.get('id') is not None:
                with prompt_condition:
                    pending_prompts.pop(message['id'], None)
                    prompt_condition.notify_all()

    def end_child():
        """Cancel live ACP work before any EOF or process-tree teardown."""
        nonlocal end_reason
        with stop_lock:
            if stopping.is_set():
                return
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
                        if turn:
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

        def reset_if_unsettled():
            with prompt_condition:
                settled = prompt_condition.wait_for(lambda: not (set(waiting) & set(pending_prompts)),
                                                    timeout=INTERRUPT_GRACE)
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

    def watch_session():
        nonlocal end_reason
        while not watcher_stop.wait(0.1):
            # What the worker leaves in its directory must not end this watch: retirement depends on it.
            try:
                if tap and read_interrupt(Path(sock_path).parent, turn.name):
                    interrupt_turn()
            except Exception as error:
                sys.stderr.write(f'[acp-bridge] interrupt check failed: {type(error).__name__}: {error}\n')
            try:
                reason = 'retire' if retire_marker.exists() else None
            except OSError:
                reason = None
            if reason:
                end_reason = reason
                record_session_end(turn, reason)
                sys.stderr.write(f'[acp-bridge] ending turn {turn.name}: {reason}\n')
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
                    observe_requests(lines)
                    if turn: traces['acp-in.jsonl'].write(b)
                    proc.stdin.write(b)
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
                if turn: traces['acp-out.jsonl'].write(b)
                buffered += b
                lines = buffered.split(b'\n')
                buffered = lines.pop()
                observe_responses(lines)
                if connected:
                    try: client_sock.sendall(b)
                    except (BrokenPipeError, OSError):
                        if not turn: raise
                        connected = False  # Drain final ACP bytes into the archive.
        except (BrokenPipeError, OSError):
            pass
        finally:
            try: client_sock.shutdown(socket.SHUT_WR)
            except Exception: pass

    t1 = threading.Thread(target=sock_to_child, daemon=True)
    t2 = threading.Thread(target=child_to_sock, daemon=True)
    def stderr_to_log():
        while True:
            b = proc.stderr.read(65536)
            if not b: break
            traces['stderr.log'].write(b)
            sys.stderr.buffer.write(b)
            sys.stderr.buffer.flush()
    t3 = threading.Thread(target=stderr_to_log, daemon=True) if turn else None
    watcher = threading.Thread(target=watch_session, daemon=True) if turn else None
    pump_threads = [thread for thread in (t1, t2, t3, watcher) if thread is not None]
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
    if watcher and watcher.ident is not None:
        watcher.join(timeout=10)
    if turn:
        if end_reason in GENERATION_ENDS:
            # The generation is over from here on, whether or not ending it succeeds.
            unfinished_end = end_reason
        stop_turn_processes(proc)
        try: client_sock.shutdown(socket.SHUT_RDWR)
        except OSError: pass
    for thread in (t1, t2, t3):
        if thread is not None and thread.ident is not None:
            # Longer than the wait for a cancellation to settle (end_child), which may run in t1.
            thread.join(timeout=5)
    try: client_sock.close()
    except Exception: pass
    if turn:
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
            if tap:
                tap.close_connection()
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
        blocked = describe(error)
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
        # The archive is sealed only over state that nothing is still writing. When that cannot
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
            update_manifest(archive, status='failed', error=unsafe)
            raise RuntimeError(unsafe + '; preserve state')
        unfinished = None
        if active_turn is not None:
            # A generation still open at shutdown, such as one whose router is gone, ends with the
            # run. One whose end failed earlier is ended again here, for the reason it ended.
            try:
                end_generation(active_turn, unfinished_end or 'shutdown')
            except Exception as error:
                # Its own manifest records the failure. The boot's state is sealed all the same.
                unfinished = f'generation {active_turn.name} could not be ended ({describe(error)})'
                sys.stderr.write(f'[acp-bridge] {unfinished}\n')
        # A task whose ignored files are image-reproducible dependencies/build output
        # leaves them out: gigabytes the image can rebuild.
        leave_out = (ignored(Path(workspace), **_child_popen_kwargs)
                     if os.environ.get('AGENT_SHUTDOWN_ARCHIVE_IGNORED') == 'false' else ())
        save(archive, Path(os.environ['HOME']).absolute(), Path(workspace), leave_out)
        print('[acp-bridge] shutdown archive complete', file=sys.stderr, flush=True)
        if unfinished:
            raise RuntimeError(unfinished + '; preserve state')
    finally:
        try: os.unlink(sock_path)
        except FileNotFoundError: pass
