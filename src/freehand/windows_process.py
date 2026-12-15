"""Windows containment for commands and ConPTY. subprocess.Popen owns pipes and child lifetime;
only its Windows launch step changes, so a child is in its job before it can create descendants.
"""
from __future__ import annotations

import _winapi
import os
import subprocess
import sys
import threading
from contextlib import suppress
from typing import Any

import win32con
import win32job
from win32api import OpenProcess
from win32process import CREATE_SUSPENDED, ResumeThread


class WindowsJob:
    """Own a non-inheritable kill-on-close job.

    assign(pid) adopts an explicitly known, existing process. Unlike
    WindowsProcess's suspended launch, adoption cannot prevent earlier child
    creation. Do not assign arbitrary discovered PIDs: the caller owns this
    process and must keep it alive until adoption (PID reuse is otherwise possible).
    If adoption fails, the caller remains responsible for terminating its process.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # pywin32 312 rejects None for the name; an empty name is an unnamed job.
        self._handle = win32job.CreateJobObject(None, "")
        try:
            limits = win32job.QueryInformationJobObject(
                self._handle, win32job.JobObjectExtendedLimitInformation
            )
            limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            win32job.SetInformationJobObject(self._handle, win32job.JobObjectExtendedLimitInformation, limits)
        except BaseException:
            with suppress(Exception):
                self.close()
            raise

    def _assign_handle(self, process_handle: Any) -> None:
        with self._lock:
            if self._handle is None:
                raise ValueError("Job is closed")
            win32job.AssignProcessToJobObject(self._handle, process_handle)

    def assign(self, pid: int) -> None:
        """Adopt a caller-owned process, opening only the rights required by Windows."""
        with self._lock:
            if self._handle is None:
                raise ValueError("Job is closed")
            process = OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
            try:
                self._assign_handle(process)
            finally:
                process.Close()

    def terminate(self, exit_code: int = 1) -> None:
        with self._lock:
            if self._handle is not None:
                win32job.TerminateJobObject(self._handle, exit_code)

    def close(self) -> None:
        """Close the job, letting Windows choose killed members' native exit status."""
        with self._lock:
            if self._handle is not None:
                self._handle.Close()
                self._handle = None

    def __del__(self) -> None:
        with suppress(Exception):
            self.close()


class WindowsProcess(subprocess.Popen):
    def __init__(self, argv, *, cwd=None, env=None, stdin=None, stdout=None, stderr=None):
        self._job = WindowsJob()
        try:
            super().__init__(argv, cwd=cwd, env=env, stdin=stdin, stdout=stdout, stderr=stderr)
        except BaseException:
            self._job.close()
            raise

    def _execute_child(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env,
                       startupinfo, creationflags, shell, p2cread, p2cwrite, c2pread, c2pwrite,
                       errread, errwrite, *posix_only):
        # Popen normally closes the primary thread handle immediately. Retain it until job assignment
        # succeeds. Keep Popen's stdio plumbing, whitelisted handle inheritance, wait and communicate.
        info = subprocess.STARTUPINFO()
        inherit = []
        if -1 not in (p2cread, c2pwrite, errwrite):
            info.dwFlags = subprocess.STARTF_USESTDHANDLES
            info.hStdInput, info.hStdOutput, info.hStdError = p2cread, c2pwrite, errwrite
            inherit = self._filter_handle_list([int(h) for h in (p2cread, c2pwrite, errwrite)])
            info.lpAttributeList = {"handle_list": inherit}
        command = args if isinstance(args, str) else subprocess.list2cmdline(args)
        cwd = None if cwd is None else os.fsdecode(cwd)
        sys.audit("subprocess.Popen", executable, command, cwd, env)
        try:
            hp, ht, pid, _ = _winapi.CreateProcess(executable, command, None, None, bool(inherit),
                                                   creationflags | CREATE_SUSPENDED, env, cwd, info)
        finally:
            self._close_pipe_fds(p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite)
        try:
            self._job._assign_handle(hp)
            ResumeThread(ht)
        except BaseException:
            try:
                _winapi.TerminateProcess(hp, 1)  # assignment may have failed; the root is still suspended
                _winapi.WaitForSingleObject(hp, _winapi.INFINITE)
            finally:
                _winapi.CloseHandle(hp)
            raise
        finally:
            _winapi.CloseHandle(ht)
        self._handle = subprocess.Handle(hp)
        self.pid = pid
        self._child_created = True

    def kill_tree(self, *, force=True):
        # A job can still have live descendants after the root's wait() returned.
        self._job.terminate()

    def close(self):
        self._job.close()
        if self._child_created:
            self.wait()
        for stream in (self.stdin, self.stdout, self.stderr):
            if stream is not None:
                stream.close()

    def __exit__(self, *exc):
        self.close()
