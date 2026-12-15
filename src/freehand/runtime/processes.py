"""Shell command lines and POSIX process lifetime. The copied runtime needs only the standard library."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Protocol


class Process(Protocol):
    pid: int
    returncode: int | None
    stdin: BinaryIO | None
    stdout: BinaryIO | None
    stderr: BinaryIO | None

    def poll(self) -> int | None: ...
    def wait(self, timeout: float | None = None) -> int: ...
    def communicate(self, input: bytes | None = None,
                    timeout: float | None = None) -> tuple[bytes | None, bytes | None]: ...
    def kill_tree(self, *, force: bool = True) -> None: ...
    def close(self) -> None: ...


@dataclass(frozen=True)
class Shell:
    executable: str
    kind: str

    @property
    def name(self) -> str:
        return Path(self.executable).stem

    @property
    def flags(self) -> str:
        return "/d /s /c" if self.kind == "cmd" else " ".join(self.command("COMMAND")[1:-1])

    def command(self, text: str) -> list[str] | str:
        if self.kind == "powershell":
            if os.name == "nt":
                # A non-console parent can leave even pwsh writing the OEM code page into our UTF-8 logs.
                text = "[Console]::OutputEncoding = $OutputEncoding = [Text.UTF8Encoding]::new($false); " + text
            return [self.executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", text]
        if self.kind == "cmd":
            # CMD parses /c itself rather than decoding C-runtime-escaped arguments.
            return subprocess.list2cmdline([self.executable, "/d", "/s", "/c"]) + ' "' + text + '"'
        return [self.executable, "-lc", text]

    def interactive(self) -> list[str]:
        if self.kind == "powershell":
            return [self.executable, "-NoLogo", "-NoProfile"]
        if self.kind == "cmd":
            return [self.executable, "/d"]
        return [self.executable, "-i"]


def shell(value: str | None = None, *, interactive: bool = False) -> Shell:
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise ValueError("shell must be a non-empty executable name or path")
    preferred = value or (os.environ.get("SHELL") if interactive and os.name != "nt" else None)
    candidates = [preferred] if preferred else (["pwsh", "powershell"] if os.name == "nt" else ["bash", "sh"])
    for candidate in candidates:
        executable = shutil.which(candidate)
        if executable:
            name = Path(executable).stem.lower()
            if name in ("pwsh", "powershell"):
                kind = "powershell"
            elif name == "cmd":
                kind = "cmd"
            elif name in ("bash", "sh", "zsh", "dash", "ksh", "fish") or (
                    interactive and value is None and os.name != "nt"):
                kind = "posix"
            else:
                raise ValueError(f"Unsupported shell {candidate!r}; use bash, sh, zsh, dash, ksh, fish, pwsh or cmd.")
            return Shell(executable, kind)
    raise FileNotFoundError(f"Shell not found: {', '.join(candidates)}. Install it or set shell in config.json.")


class PosixProcess(subprocess.Popen):
    def __init__(self, argv: list[str] | str, **kwargs: Any) -> None:
        super().__init__(argv, start_new_session=True, **kwargs)

    def kill_tree(self, *, force: bool = True) -> None:
        try:
            os.killpg(self.pid, signal.SIGKILL if force else signal.SIGTERM)
        except ProcessLookupError:
            pass

    def close(self) -> None:
        pass


def spawn(argv: list[str] | str, **kwargs: Any) -> Process:
    if os.name == "nt":
        raise RuntimeError("Windows process execution requires Freehand's host process adapter.")
    return PosixProcess(argv, **kwargs)
