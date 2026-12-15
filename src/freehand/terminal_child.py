"""Acquire the PTY in a fresh interpreter, not a preexec_fn inside the threaded web server."""
from __future__ import annotations

import os
import sys


def main() -> None:
    import fcntl
    import termios
    fcntl.ioctl(0, termios.TIOCSCTTY, 0)
    command = sys.argv[2:] if sys.argv[1:2] == ["__terminal__"] else sys.argv[1:]
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
