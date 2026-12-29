"""Find a worker's processes, whatever they did to hide.

A worker's harness and everything it starts carry the worker's tag in their environment (AGENSH_WORKER_TAG),
and each harness session runs in a process session of its own, below a first process that takes the session's
orphans (session_init.py). A program that a tool left running may have left the process session (a command
that Claude Code runs is in one of its own), may have been started with another environment, or may have
written its title over the memory /proc shows as its environment (Redis and nginx do). It is still below a
process of the worker's: so a worker's processes are the ones in a harness's process session, the ones that
carry the tag, and whatever any of them started.
"""

import os
from pathlib import Path

INIT_NAME = 'session_init.py'


def table():
    """Every live process this user can see: pid -> (parent, process session). One that has exited and is
    not yet collected is not among them. Empty where there is no /proc."""
    found = {}
    try:
        entries = list(Path('/proc').iterdir())
    except OSError:
        return found
    for path in entries:
        if not path.name.isdigit():
            continue
        try:
            # After the command's name, which may hold blanks and brackets: state, parent, group, session.
            # (Bytes: the kernel cuts a name after 15 of them, wherever that is.)
            fields = (path / 'stat').read_bytes().rsplit(b')', 1)[1].split()
            if fields[0] != b'Z':
                found[int(path.name)] = (int(fields[1]), int(fields[3]))
        except (OSError, IndexError, ValueError):
            pass
    return found


def tagged(entry, pids):
    """Those of `pids` that carry `entry` (NAME=value, as bytes) in their environment."""
    found = set()
    for pid in pids:
        try:
            if entry in Path(f'/proc/{pid}/environ').read_bytes().split(b'\0'):
                found.add(pid)
        except OSError:
            pass
    return found


def below(roots, processes):
    """`roots` and every process of `processes` that one of them started, directly or not."""
    found = set(roots)
    for pid in processes:
        chain, ancestor = [], pid
        while ancestor in processes and ancestor not in found and ancestor not in chain:
            chain.append(ancestor)
            ancestor = processes[ancestor][0]
        if ancestor in found:
            found.update(chain)
    return found


def worker_processes(entry, session=None, own=()):
    """The live processes of the worker whose tag is `entry`: those in the process session `session` (a
    harness's), those that carry the tag, and what any of them started. `own` (the caller, its parent) are
    never among them, nor is anything found through them."""
    processes = {pid: value for pid, value in table().items() if pid not in own}
    roots = tagged(entry, processes)
    if session is not None:
        roots |= {pid for pid, (_, of) in processes.items() if of == session}
    return sorted(below(roots, processes))


def session_firsts(pids):
    """Those of `pids` that are the first process of a harness session (session_init.py): while one lives,
    the orphans of its session stay below it, so it is stopped after them."""
    found = set()
    for pid in pids:
        try:
            command = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        except OSError:
            continue
        if any(os.path.basename(part) == INIT_NAME.encode() for part in command[:5]):        # (after harness_config.OWN_PYTHON)
            found.add(pid)
    return found
