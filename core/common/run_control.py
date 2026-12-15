"""A run's clock (control/run.json): the runner writes it; the identity service and the ACP bridge read it.
It decides until when worker sessions may be refreshed."""
import json
import os
from pathlib import Path
import time


# Worker sessions are not refreshed in the last 15 minutes of a run.
REFRESH_CUTOFF_SECONDS = 900


def refresh_allowed(path=None, now_ms=None):
    path = Path(path or os.environ.get('AGENSH_RUN_CONTROL_FILE', '/run/agensh/control/run.json'))
    if not path.exists():
        return True  # No task has been started yet.
    control = json.loads(path.read_text())
    return (time.time() * 1000 if now_ms is None else now_ms) < control['refresh_until_ms']


def admitted(identity, path=None):
    """Whether a worker session may start for this account: before the cutoff, and after it for a
    replacement the identity service admitted before it. A worker that retires after the cutoff is not
    replaced, so no account is admitted after it."""
    return refresh_allowed(path, identity.get('admitted_at_ms'))


def write_control(path, start_ms, seconds, mattermost=None):
    """Record a run's clock, and the team and channel IDs the bridge gives each worker.

    Without new IDs, the ones already recorded are kept."""
    path = Path(path)
    control = dict(start_ms=start_ms, end_ms=start_ms + seconds * 1000,
                   refresh_until_ms=start_ms + max(0, seconds - REFRESH_CUTOFF_SECONDS) * 1000)
    if mattermost:
        control['mattermost'] = mattermost
    elif path.is_file():
        recorded = json.loads(path.read_text()).get('mattermost')
        if recorded:
            control['mattermost'] = recorded
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w') as output:
        json.dump(control, output, indent=2)
        output.write('\n')
        output.flush()
        os.fsync(output.fileno())
    temporary.replace(path)
    return control
