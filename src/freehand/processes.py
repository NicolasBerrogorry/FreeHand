"""Host process adapters, kept outside the stdlib-only benchmark runtime."""
from __future__ import annotations

import os
import subprocess
from typing import Any

from freehand.runtime.processes import Process, shell

__all__ = ["Process", "spawn", "shell", "background_options"]


def background_options() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def spawn(argv: list[str] | str, **kwargs: Any) -> Process:
    if os.name == "nt":
        from freehand.windows_process import WindowsProcess
        return WindowsProcess(argv, **kwargs)
    from freehand.runtime.processes import spawn as posix_spawn
    return posix_spawn(argv, **kwargs)
