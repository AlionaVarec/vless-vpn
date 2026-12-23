"""One window per user without a name on the session bus, which the snap may not take.

The first launch holds a lock file and listens on a socket next to it. The next ones ask it
to show its window and exit. The kernel drops the lock with the process, so files left after
a crash are harmless. If anything here fails, the window opens anyway.
"""

import fcntl
import os
import socket
import stat
import struct
import time
from collections.abc import Callable
from pathlib import Path

from gi.repository import GLib

WAIT_S = 10.0  # for a window that is still being built; one that stays silent longer is stuck
RETRY_S = 0.05
READ_S = 1.0
MAX_TOKEN = 4096
SHOWN = b"ok\n"


def runtime_dir() -> Path | None:
    """The private directory of the user, or None if it is missing or open to others."""
    path = Path(os.environ.get("XDG_RUNTIME_DIR") or "")
    try:
        st = path.stat()
    except OSError:
        return None
    private = stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid() and not st.st_mode & 0o022
    return path if path.is_absolute() and private else None


class Instance:
    def __init__(self, name: str, wait: float = WAIT_S):
        self.dir = runtime_dir()
        self.name = name
        self.wait = wait
        self.lock_fd: int | None = None
        self.sock: socket.socket | None = None
        self.source = 0

    @property
    def path(self) -> str:
        return str(self.dir / f"{self.name}.sock")

    def claim(self, token: str = "") -> bool:
        """True if this launch has to open the window, False if the open one has been shown."""
        if self.dir is None:
            return True
        end = time.monotonic() + self.wait
        while True:
            try:
                locked = self._lock()
            except OSError:
                return True
            if locked:
                self._listen()
                return True
            # the owner of the lock may be starting (no socket yet) or closing (no answer)
            left = end - time.monotonic()
            if left <= 0:
                return True
            if self._ask(token, left):
                return False
            time.sleep(RETRY_S)

    def _lock(self) -> bool:
        flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
        fd = os.open(self.dir / f"{self.name}.lock", flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError:
            os.close(fd)
            raise
        self.lock_fd = fd
        return True

    def _listen(self) -> None:
        sock = socket.socket(socket.AF_UNIX)
        try:
            Path(self.path).unlink(missing_ok=True)  # left by a killed window: the lock is ours
            sock.bind(self.path)
            os.chmod(self.path, 0o600)
            sock.listen(16)
        except OSError:
            sock.close()
            return
        self.sock = sock

    def _ask(self, token: str, timeout: float) -> bool:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(timeout)
            try:
                s.connect(self.path)
                s.sendall(token.encode(errors="replace").replace(b"\n", b"") + b"\n")
                return s.recv(len(SHOWN)) == SHOWN
            except OSError:
                return False

    def answer(self, show: Callable[[str], None]) -> None:
        """Takes one launch from the socket: show(token), then tell it that it may exit."""
        conn, _addr = self.sock.accept()
        with conn:
            conn.settimeout(READ_S)
            try:
                cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                if struct.unpack("3i", cred)[1] != os.geteuid():
                    return
                with conn.makefile("rb") as f:
                    line = f.readline(MAX_TOKEN)
                if not line.endswith(b"\n"):
                    return
                token = line[:-1].decode()
            except (OSError, ValueError):
                return
            show(token)
            try:
                conn.sendall(SHOWN)
            except OSError:
                pass  # it did not wait for the answer

    def watch(self, show: Callable[[str], None]) -> None:
        """Answers the next launches from the main loop."""
        if self.sock is None:
            return

        def ready(*_a):
            self.answer(show)
            return GLib.SOURCE_CONTINUE

        self.source = GLib.io_add_watch(self.sock.fileno(), GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN, ready)

    def close(self) -> None:
        """The lock goes last: a launch that got no answer takes it and opens a new window."""
        if self.source:
            GLib.source_remove(self.source)
            self.source = 0
        if self.sock:
            self.sock.close()
            self.sock = None
            Path(self.path).unlink(missing_ok=True)
        if self.lock_fd is not None:
            os.close(self.lock_fd)
            self.lock_fd = None
