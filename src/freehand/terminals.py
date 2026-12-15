"""User-operated terminals. Shell selection and terminal transport are independent."""
from __future__ import annotations

import codecs
import errno
import os
import select
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Protocol

from freehand.runtime.processes import Shell, shell


class Pty(Protocol):
    def read(self) -> str: ...
    def write(self, text: str) -> None: ...
    def resize(self, rows: int, cols: int) -> None: ...
    def poll(self) -> int | None: ...
    def close(self) -> None: ...


class PosixPty:
    def __init__(self, cwd: Path, chosen: Shell, env: dict[str, str]) -> None:
        import fcntl
        import termios
        self.fd, slave = os.openpty()
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.stopping = threading.Event()
        try:
            os.set_blocking(self.fd, False)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            command = ([sys.executable, "__terminal__", *chosen.interactive()] if getattr(sys, "frozen", False)
                       else [sys.executable, "-m", "freehand.terminal_child", *chosen.interactive()])
            self.process = subprocess.Popen(command, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                            start_new_session=True, env=env)
        except BaseException:
            os.close(self.fd)
            raise
        finally:
            os.close(slave)

    def read(self) -> str:
        try:
            while not self.stopping.is_set():
                if not select.select([self.fd], [], [], 0.1)[0]:
                    continue
                try:
                    data = os.read(self.fd, 16384)
                except BlockingIOError:
                    continue
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    data = b""
                if not data:
                    self.process.wait()
                    raise EOFError
                text = self.decoder.decode(data)
                if text:
                    return text
            raise EOFError
        except BaseException:
            os.close(self.fd)
            raise

    def write(self, text: str) -> None:
        data = text.encode("utf-8")
        deadline = time.monotonic() + 2
        while data:
            if time.monotonic() >= deadline:
                raise ValueError("Terminal input is blocked; only part of the paste may have been accepted.")
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                select.select([], [self.fd], [], 0.1)

    def resize(self, rows: int, cols: int) -> None:
        import fcntl
        import termios
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        os.killpg(self.process.pid, signal.SIGWINCH)

    def poll(self) -> int | None:
        return self.process.poll()

    def close(self) -> None:
        self.stopping.set()
        try:
            os.killpg(self.process.pid, signal.SIGHUP)
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=2)
        except ProcessLookupError:
            pass


class WindowsPty:
    def __init__(self, cwd: Path, chosen: Shell, env: dict[str, str]) -> None:
        from winpty import PTY, Backend
        from freehand.windows_process import WindowsJob
        self.job = WindowsJob()
        pty = None
        try:
            self.pty = pty = PTY(100, 30, backend=Backend.ConPTY)
            args = chosen.interactive()
            environment = "\0".join(f"{key}={value}" for key, value in sorted(env.items())) + "\0"
            if not self.pty.spawn(args[0], cmdline=" " + subprocess.list2cmdline(args[1:]),
                                  cwd=str(cwd), env=environment):
                raise OSError("ConPTY could not start the selected shell")
            # pywinpty owns CreateProcess; adoption happens before any user input is accepted.
            pid = self.pty.pid
            if pid is None:
                raise OSError("ConPTY did not provide the shell's process ID")
            self.job.assign(pid)
        except BaseException:
            try:
                if pty is not None and pty.pid is not None and pty.isalive():
                    import win32api
                    import win32con
                    handle = win32api.OpenProcess(win32con.PROCESS_TERMINATE, False, pty.pid)
                    try:
                        win32api.TerminateProcess(handle, 1)
                    finally:
                        handle.Close()
            finally:
                self.job.close()
            raise

    def read(self) -> str:
        while True:
            text = self.pty.read()
            if text:
                return text
            if not self.pty.isalive():
                raise EOFError

    def write(self, text: str) -> None:
        self.pty.write(text)

    def resize(self, rows: int, cols: int) -> None:
        self.pty.set_size(cols, rows)

    def poll(self) -> int | None:
        return None if self.pty.isalive() else self.pty.get_exitstatus()

    def close(self) -> None:
        try:
            self.job.terminate()
        finally:
            self.job.close()
            self.pty.cancel_io()


class Terminal:
    def __init__(self, cwd: Path, owner: str) -> None:
        from freehand.session import load_settings
        chosen = shell(load_settings().get("shell"), interactive=True)
        self.id, self.owner, self.cwd, self.name = uuid.uuid4().hex, owner, str(cwd), ""
        self.lock = threading.Lock()
        self.output, self.offset = "", 0
        self.started = time.time()
        self.closing = False
        env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        self.process: Pty = (WindowsPty(cwd, chosen, env) if os.name == "nt" else PosixPty(cwd, chosen, env))
        self.reader = threading.Thread(target=self._read, daemon=True, name="freehand-terminal")
        self.reader.start()

    def _read(self) -> None:
        try:
            while True:
                text = self.process.read()
                with self.lock:
                    self.output += text
                    cut = max(0, len(self.output) - 1_000_000)
                    self.output = self.output[cut:]
                    self.offset += cut
        except EOFError:
            pass
        except OSError as exc:
            if not self.closing:
                with self.lock:
                    self.output += f"\r\n[Terminal error: {exc}]\r\n"

    def read(self, after: int = 0) -> dict:
        with self.lock:
            return {"id": self.id, "cwd": self.cwd, "owner": self.owner, "started": self.started, "name": self.name,
                    "output": self.output[max(0, after - self.offset):], "reset": after < self.offset,
                    "cursor": self.offset + len(self.output), "exit": self.process.poll()}

    def write(self, text: str) -> None:
        if self.process.poll() is not None:
            raise ValueError("This terminal has exited. Start a new terminal.")
        if len(text.encode("utf-8")) > 65536:
            raise ValueError("Terminal input is limited to 64 KB.")
        try:
            self.process.write(text)
        except (OSError, EOFError):
            raise ValueError("This terminal has closed.") from None

    def resize(self, rows: int, cols: int) -> None:
        if self.process.poll() is None:
            self.process.resize(max(2, min(rows, 200)), max(10, min(cols, 500)))

    def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        self.process.close()
        self.reader.join(timeout=3)
        if self.reader.is_alive():
            raise OSError("Terminal reader did not stop after the terminal closed")
