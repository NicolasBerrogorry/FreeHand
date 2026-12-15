"""Advisory file locks shared by the host and the copied runtime."""
from __future__ import annotations

import errno
import os
import time
from pathlib import Path
from typing import IO


def acquire(stream: IO, *, blocking: bool = True, shared: bool = False) -> None:
    if os.name != "nt":
        import fcntl
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(stream, flags if blocking else flags | fcntl.LOCK_NB)
        return
    import msvcrt
    fd = stream.fileno()
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EDEADLK):
                    raise
                if not blocking:
                    raise BlockingIOError(errno.EAGAIN, "File is locked") from exc
                time.sleep(0.05)
    finally:
        os.lseek(fd, position, os.SEEK_SET)


def release(stream: IO) -> None:
    if os.name != "nt":
        import fcntl
        fcntl.flock(stream, fcntl.LOCK_UN)
        return
    import msvcrt
    fd = stream.fileno()
    position = os.lseek(fd, 0, os.SEEK_CUR)
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.lseek(fd, position, os.SEEK_SET)


def session_file(directory: Path, *, create: bool = False) -> Path:
    # Windows refuses to rename a directory with an open child even with FILE_SHARE_DELETE.
    # Keep its lease in the parent so trash holds that same lease through the atomic move.
    path = (directory.parent / ("." + directory.name + ".lock") if os.name == "nt"
            else directory / ".state" / "session.lock")
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    return path
