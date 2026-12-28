"""Detect terminal Copilot ACP failures as its native log is written."""

import ctypes
import os
import stat
from pathlib import Path
import select
import threading


def failure_reason(line):
    # Releases before 1.0.122 ended the ACP stream when it overflowed. 1.0.122 has no such message: it logs
    # "Session event stream lagged; recovering from the registry snapshot" and recovers by itself.
    if (b'[rust:acp::engine_host]' in line
            and b'ACP event stream lagged and lost ' in line
            and b'ending the stream' in line):
        return 'Copilot ACP event-stream overflow'
    # After a session-lock timeout Copilot drops every later event and fails the
    # prompt minutes afterwards; reloading now recovers the session sooner.
    if (b'lock unavailable' in line
            and (b'[rust:copilot_runtime::session::registry]' in line
                 or b'[rust:events_engine::host_delivery]' in line)):
        return 'Copilot session lock unavailable'
    return None


class CopilotFailureWatch:
    def __init__(self, directory, on_failure):
        self.directory = Path(directory)
        self.on_failure = on_failure
        self.stopped = threading.Event()
        # A resumed child must not react to a previous child's failure log.
        self.positions = {}
        for path in self.directory.glob('*.log'):
            try:
                found = path.stat()
            except OSError:
                continue  # gone since it was listed, or not to be read: no log to go on from
            if stat.S_ISREG(found.st_mode):
                self.positions[path] = (found.st_ino, found.st_size, b'')
        self.fd = None
        self.thread = None

    def start(self):
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            libc.inotify_init1.argtypes = [ctypes.c_int]
            libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
            descriptor = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if descriptor < 0:
                raise OSError(ctypes.get_errno(), 'inotify_init1')
            self.fd = descriptor
            # MODIFY, CLOSE_WRITE, MOVED_TO, CREATE. Watch before spawning Copilot.
            if libc.inotify_add_watch(descriptor, os.fsencode(self.directory), 0x2 | 0x8 | 0x80 | 0x100) < 0:
                raise OSError(ctypes.get_errno(), 'inotify_add_watch')
        except (OSError, AttributeError):
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        try:
            self.thread.start()
        except (RuntimeError, OSError):
            self.thread = None
            if self.fd is not None:
                os.close(self.fd)
                self.fd = None
            raise

    def close(self):
        self.stopped.set()
        if (self.thread is not None
                and self.thread.ident is not None
                and self.thread is not threading.current_thread()):
            self.thread.join(timeout=1)
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def _scan(self):
        for path in self.directory.glob('*.log'):
            try:
                stat = path.stat()
                inode, position, partial = self.positions.get(path, (stat.st_ino, 0, b''))
                if inode != stat.st_ino or stat.st_size < position:
                    position, partial = 0, b''
                if stat.st_size == position:
                    continue
                with path.open('rb') as stream:
                    stream.seek(position)
                    while data := stream.read(65536):
                        position += len(data)
                        lines = (partial + data).split(b'\n')
                        partial = lines.pop()
                        for line in lines:
                            reason = failure_reason(line)
                            if reason:
                                if not self.stopped.is_set():
                                    self.stopped.set()
                                    self.on_failure(reason)
                                return
                self.positions[path] = (stat.st_ino, position, partial)
            except OSError:
                # A rotated/deleted log is harmless: only this early notice of a failure is lost.
                continue

    def _run(self):
        self._scan()
        while not self.stopped.is_set():
            if self.fd is None:
                if self.stopped.wait(0.05):
                    break
            else:
                if not select.select([self.fd], [], [], 0.25)[0]:
                    continue
                try:
                    while os.read(self.fd, 65536):
                        pass
                except BlockingIOError:
                    pass
            self._scan()
