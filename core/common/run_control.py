"""A run's clock (control/run.json): the launcher writes it; the identity service and the ACP bridges read it.
It decides until when worker sessions may be refreshed. A run without a time limit has no end: its workers'
sessions are refreshed for as long as it lasts."""
import json
import os
from pathlib import Path
import time


# Worker sessions are not refreshed in the last 15 minutes of a run with a time limit.
REFRESH_CUTOFF_SECONDS = 900


def control_file(path=None):
    path = path or os.environ.get('AGENSH_RUN_CONTROL_FILE')
    if not path:
        raise RuntimeError('AGENSH_RUN_CONTROL_FILE is not set: the run has no clock to read')
    return Path(path)


def refresh_allowed(path=None, now_ms=None):
    path = control_file(path)
    if not path.exists():
        return True  # No task has been started yet.
    until = json.loads(path.read_text()).get('refresh_until_ms')
    return until is None or (time.time() * 1000 if now_ms is None else now_ms) < until


def admitted(identity, path=None):
    """Whether a worker session may start for this account: before the cutoff, and after it for a
    replacement the identity service admitted before it. A worker that retires after the cutoff is not
    replaced, so no account is admitted after it."""
    return refresh_allowed(path, identity.get('admitted_at_ms'))


def write_control(path, start_ms, seconds=None, mattermost=None):
    """Record a run's clock, and the team and channel IDs the bridge gives each worker. `seconds` is the
    run's time limit; without one the run has no end.

    Without new IDs, the ones already recorded are kept."""
    path = Path(path)
    control = dict(start_ms=start_ms, end_ms=None, refresh_until_ms=None)
    if seconds is not None:
        control.update(end_ms=int(start_ms + seconds * 1000),
                       refresh_until_ms=int(start_ms + max(0, seconds - REFRESH_CUTOFF_SECONDS) * 1000))
    if mattermost:
        control['mattermost'] = mattermost
    elif path.is_file():
        recorded = json.loads(path.read_text()).get('mattermost')
        if recorded:
            control['mattermost'] = recorded
    path.parent.mkdir(parents=True, exist_ok=True)
    # A name of this writer's own: two writers at once each put a whole file in place.
    temporary = path.with_name(f'.{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp')
    try:
        with temporary.open('w') as output:
            json.dump(control, output, indent=2)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return control
