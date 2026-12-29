"""Run a command whose file watches cannot fail.

    python nowatch.py -- <command...>

Mattermost watches its template directory with inotify and does not start when it cannot ("cannot initialize
server templates: no space left on device"). A user's inotify watches are a quota of the whole system, and
an editor's file watcher often holds all of it. The team's chat never needs the watch (its templates do not
change), so when no watch is to be had the launcher starts Mattermost through this: a seccomp filter makes
`inotify_add_watch` answer as if it had been added, and nothing else is changed. The filter is installed in
this process and kept by the command it becomes. It is of no use when the user's inotify instances are used
up as well (fs.inotify.max_user_instances), which the launcher says (mattermost.py).
"""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import sys

# (the audit architecture, the number of inotify_add_watch) for the machines the skill is installed on.
MACHINES = {'x86_64': (0xC000003E, 254), 'aarch64': (0xC00000B7, 27)}
PR_SET_NO_NEW_PRIVS, PR_SET_SECCOMP, SECCOMP_MODE_FILTER = 38, 22, 2
SECCOMP_RET_ALLOW, SECCOMP_RET_ERRNO = 0x7FFF0000, 0x00050000
LOAD, JUMP_EQUAL, RETURN = 0x20, 0x15, 0x06  # BPF_LD|BPF_W|BPF_ABS, BPF_JMP|BPF_JEQ|BPF_K, BPF_RET|BPF_K
IN_MODIFY = 0x2


class Instruction(ctypes.Structure):
    _fields_ = [('code', ctypes.c_ushort), ('jt', ctypes.c_ubyte), ('jf', ctypes.c_ubyte), ('k', ctypes.c_uint)]


class Program(ctypes.Structure):
    _fields_ = [('len', ctypes.c_ushort), ('filter', ctypes.POINTER(Instruction))]


def watch_state(path: str) -> str:
    """Whether this user can still watch a file: `ok`; `no_watches` when the quota of watches is used up,
    which the filter below stands in for; `no_watchers` when not even a watcher is to be had (the quota of
    inotify instances, or of open files), which it cannot stand in for: it can make a call answer with a
    number, not with a watcher."""
    libc = ctypes.CDLL(None, use_errno=True)
    descriptor = libc.inotify_init1(0)
    if descriptor < 0:
        return 'no_watchers' if ctypes.get_errno() in (errno.EMFILE, errno.ENFILE) else 'ok'
    try:
        if libc.inotify_add_watch(descriptor, os.fsencode(path), IN_MODIFY) < 0:
            return 'no_watches' if ctypes.get_errno() == errno.ENOSPC else 'ok'
        return 'ok'
    finally:
        os.close(descriptor)


def install_filter() -> None:
    """From here on, in this process and what it becomes, inotify_add_watch returns 0 without watching."""
    machine = {'amd64': 'x86_64', 'arm64': 'aarch64'}.get(platform.machine().lower(), platform.machine().lower())
    if machine not in MACHINES:
        raise OSError(f'no inotify filter for {machine}')
    architecture, number = MACHINES[machine]
    instructions = (Instruction * 6)(
        Instruction(LOAD, 0, 0, 4),                       # the call's architecture
        Instruction(JUMP_EQUAL, 0, 3, architecture),      # another one: allowed as it is
        Instruction(LOAD, 0, 0, 0),                       # the call's number
        Instruction(JUMP_EQUAL, 0, 1, number),            # not inotify_add_watch: allowed
        Instruction(RETURN, 0, 0, SECCOMP_RET_ERRNO | 0),  # inotify_add_watch: returns 0, adds nothing
        Instruction(RETURN, 0, 0, SECCOMP_RET_ALLOW),
    )
    program = Program(len(instructions), instructions)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'prctl(PR_SET_NO_NEW_PRIVS) failed')
    if libc.prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, ctypes.byref(program), 0, 0) != 0:
        raise OSError(ctypes.get_errno(), 'prctl(PR_SET_SECCOMP) failed')


def main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] != '--':
        sys.stderr.write('usage: nowatch.py -- <command...>\n')
        return 2
    try:
        install_filter()
    except OSError as error:
        # The command then fails as it would have without this, and says why itself.
        sys.stderr.write(f'[agensh] the inotify filter was not installed ({error}); running without it\n')
    os.execvp(argv[1], argv[1:])
    return 127


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
