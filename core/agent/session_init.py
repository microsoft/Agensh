#!/usr/bin/env python3
"""The first process of a worker's harness session: it runs the harness, and takes the session's orphans.

    session_init.py <harness command...>

A program that a worker leaves running (a server its tests started, a job in the background) outlives the
command that started it: its parent exits, and the kernel hands it to the nearest process above that asked
for orphans, which is this one (PR_SET_CHILD_SUBREAPER). So every process of the session stays below this
one, whatever it does to its environment, its process session or its title, and the worker's bridge finds
it there when it ends the session (processes.py). This process collects what exits, and once the harness
itself has exited it stops what the harness left and exits as the harness did.

The harness has the bridge's pipes as its standard input and output: nothing is read or written here.
"""

import ctypes
import os
import signal
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from processes import below, table  # noqa: E402

PR_SET_CHILD_SUBREAPER = 36
# What the harness left is asked to stop, killed after this long, and given up on after this long.
ASKED_SECONDS = 2.0
KILLED_SECONDS = 5.0


def say(text):
    sys.stderr.write(f'[session-init] {text}\n')
    sys.stderr.flush()


def left():
    """The live processes below this one."""
    processes = table()
    return sorted(below({os.getpid()}, processes) - {os.getpid()})


def collect():
    """Collect every child that has exited; False when no child is left at all."""
    while True:
        try:
            pid, _ = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return False
        if pid == 0:
            return True


def main():
    command = sys.argv[1:]
    if not command:
        sys.stderr.write('usage: session_init.py <harness command...>\n')
        return 2
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    except (OSError, AttributeError) as error:
        # Without it a detached program is found by the worker's tag and its process session alone.
        say(f'this system does not hand orphans to their session ({error})')
    # The bridge signals the whole group: the harness ends on it, and this process only once the harness
    # has, with what it left. A handler, not "ignore": the harness must not inherit it.
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda *_: None)
    try:
        child = subprocess.Popen(command, restore_signals=False)
    except OSError as error:
        say(f'{command[0]} could not be started: {error}')
        return 127
    # The pipes are the harness's alone: the bridge reads their end when the harness has exited.
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    os.close(null)

    status = None
    while status is None:
        try:
            pid, raw = os.wait()
        except ChildProcessError:
            break
        if pid == child.pid:
            status = raw
    asked = time.monotonic()
    while True:
        remaining = left()
        waited = time.monotonic() - asked
        if not remaining or waited > KILLED_SECONDS:
            break
        for pid in remaining:
            try:
                os.kill(pid, signal.SIGTERM if waited < ASKED_SECONDS else signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        collect()
        time.sleep(0.05 if waited >= ASKED_SECONDS else 0.2)
    collect()
    if remaining:
        say(f'processes of the session are still there: {remaining}')
    if status is None:
        return 1
    code = os.waitstatus_to_exitcode(status)
    return code if code >= 0 else 128 - code


if __name__ == '__main__':
    sys.exit(main())
