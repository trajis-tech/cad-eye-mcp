"""Locks the operating system holds for a process and lets go when it ends, also when it ends
without finishing: on the first byte of an open file (msvcrt on Windows, flock elsewhere)."""

from __future__ import annotations

import os
import sys
import threading
import time

# Testing whether a lock is held takes it for a moment, so a test running at the same time can
# take a free lock for a held one: tests in one process take turns, and a lock is held only when
# it stays taken over a few tries (a server holds its lock as long as it runs, a test for
# microseconds).
_testing = threading.Lock()
RETRY_S = (0.002, 0.01)


def try_lock(fd: int) -> bool:
    """Take the lock of an open file without waiting; False when another process holds it."""
    try:
        if sys.platform == "win32":
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


def held(path: os.PathLike | str) -> bool:
    """Whether a running process holds the lock of the file at path (False when it is free, or
    when there is no such file)."""
    with _testing:
        for wait in (0.0, *RETRY_S):
            if wait:
                time.sleep(wait)
            try:
                fd = os.open(path, os.O_RDWR)
            except OSError:
                return False
            try:
                if try_lock(fd):
                    unlock(fd)
                    return False
            finally:
                os.close(fd)
        return True
