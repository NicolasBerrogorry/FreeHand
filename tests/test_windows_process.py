"""Real local Windows processes only; no shell profiles, model calls or credentials."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

if sys.platform != "win32":
    pytest.skip("Windows Job Objects require Windows", allow_module_level=True)

import win32api
import win32con
import win32event
import win32job

from freehand import windows_process as wp

TIMEOUT = 20
IDLE = "import threading; threading.Event().wait(120)"


def python(code, *args):
    return [sys.executable, "-u", "-c", code, *args]


def powershell(executable, code):
    return [executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", code]


def line(process):
    """Bound even readiness reads so a broken launch cannot hang the suite."""
    result = queue.Queue()

    def read():
        try:
            result.put(process.stdout.readline())
        except BaseException as error:
            result.put(error)

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    value = result.get(timeout=TIMEOUT)
    worker.join(TIMEOUT)
    if isinstance(value, BaseException):
        raise value
    assert value, f"process exited before readiness: {process.poll()}"
    return value


def eventually(predicate):
    deadline = time.monotonic() + TIMEOUT
    wake = threading.Event()
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for process readiness"
        wake.wait(0.01)


@pytest.fixture
def pwsh():
    executable = shutil.which("pwsh")
    if executable is None:
        pytest.skip("pwsh is required for PowerShell integration tests")
    return executable


@pytest.fixture
def launch():
    processes = []
    lock = threading.Lock()

    def start(argv, **kwargs):
        process = wp.WindowsProcess(argv, **kwargs)
        with lock:
            processes.append(process)
        return process

    yield start
    for process in reversed(processes):
        process.close()


@pytest.mark.parametrize("exit_code", [0, 7, 259])
def test_pwsh_binary_output_and_exit(launch, pwsh, exit_code):
    process = launch(
        powershell(pwsh, f"[Console]::Out.Write('out'); [Console]::Error.Write('err'); exit {exit_code}"),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert process.pid > 0
    assert process.communicate(timeout=TIMEOUT) == (b"out", b"err")
    assert process.returncode == exit_code
    assert process.poll() == exit_code
    assert process.wait(timeout=0) == exit_code
    assert process.communicate() == (b"out", b"err")


def test_pwsh_wait_timeout_and_tree_termination(launch, pwsh):
    process = launch(
        powershell(pwsh, "[Console]::Out.WriteLine('ready'); Start-Sleep -Seconds 120"),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert line(process).strip() == b"ready"
    assert process.poll() is None
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        process.wait(timeout=0)
    assert caught.value.cmd == process.args
    assert caught.value.timeout == 0
    process.kill_tree()
    assert process.wait(timeout=TIMEOUT) == 1
    assert process.communicate(timeout=TIMEOUT) == (b"", b"")


def test_pwsh_stderr_to_stdout(launch, pwsh):
    process = launch(
        powershell(pwsh, "[Console]::Out.Write('one'); [Console]::Error.Write('two')"),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    assert process.stderr is None
    assert process.communicate(timeout=TIMEOUT) == (b"onetwo", None)


@pytest.mark.parametrize("name", ["stdout", "stderr"])
def test_readable_pipes_offer_read1_without_waiting_for_eof(launch, name):
    code = (
        "import sys; "
        "sys.stdout.buffer.write(b'out'); sys.stdout.buffer.flush(); "
        "sys.stderr.buffer.write(b'err'); sys.stderr.buffer.flush(); "
        "sys.stdin.buffer.read(); "
        "sys.stdout.buffer.write(b'end-out'); sys.stderr.buffer.write(b'end-err')"
    )
    process = launch(python(code), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    result = queue.Queue()

    def read():
        try:
            result.put(getattr(process, name).read1(65536))
        except BaseException as error:
            result.put(error)

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    value = result.get(timeout=TIMEOUT)
    worker.join(TIMEOUT)
    if isinstance(value, BaseException):
        raise value
    assert value == (b"out" if name == "stdout" else b"err")
    assert process.poll() is None
    # communicate closes stdin to release the child, then drains buffered and
    # subsequent bytes without replaying what read1 already consumed.
    expected = (b"end-out", b"errend-err") if name == "stdout" else (b"outend-out", b"end-err")
    assert process.communicate(timeout=TIMEOUT) == expected


def test_cwd_environment_and_argument_quoting(launch, tmp_path):
    arguments = ["", "with spaces", 'a"b', "trailing slash\\", "雪", "& not a shell"]
    environment = dict(os.environ, FREEHAND_PROCESS_TEST="café 雪")
    code = (
        "import json, os, sys; "
        "print(json.dumps([os.getcwd(), os.environ['FREEHAND_PROCESS_TEST'], sys.argv[1:]]))"
    )
    process = launch(
        python(code, *arguments), cwd=tmp_path, env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    output, errors = process.communicate(timeout=TIMEOUT)
    directory, value, received = json.loads(output)
    assert Path(directory) == tmp_path
    assert value == environment["FREEHAND_PROCESS_TEST"]
    assert received == arguments
    assert errors == b""


def test_raw_cmd_command_preserves_quoted_executable_and_script(launch, tmp_path):
    executable = shutil.which("cmd.exe")
    assert executable is not None, "Windows must provide cmd.exe"
    script = tmp_path / "script with spaces.py"
    script.write_text("import sys; sys.stdout.buffer.write(sys.argv[1].encode('utf-8'))", encoding="utf-8")
    text = subprocess.list2cmdline([sys.executable, str(script), "argument with spaces"])
    # /s /c consumes its own outer quote pair. This formatting belongs to the
    # caller's shell adapter, not to the generic WindowsProcess implementation.
    command = subprocess.list2cmdline([executable, "/d", "/s", "/c"]) + ' "' + text + '"'
    process = launch(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert process.args == command
    output, errors = process.communicate(timeout=TIMEOUT)
    assert (process.returncode, output, errors) == (0, b"argument with spaces", b"")


@pytest.mark.parametrize("as_fds", [False, True])
@pytest.mark.parametrize("merge", [False, True])
def test_open_files_are_borrowed_and_not_made_inheritable(launch, tmp_path, as_fds, merge):
    with (
        (tmp_path / "in").open("w+b") as incoming,
        (tmp_path / "out").open("w+b") as outgoing,
        (tmp_path / "err").open("w+b") as errors,
    ):
        incoming.write(b"from file")
        incoming.flush()
        incoming.seek(0)
        original_flags = [os.get_inheritable(file.fileno()) for file in (incoming, outgoing, errors)]
        streams = [file.fileno() if as_fds else file for file in (incoming, outgoing, errors)]
        code = (
            "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.buffer.flush(); "
            "sys.stderr.buffer.write(b'error')"
        )
        process = launch(
            python(code), stdin=streams[0], stdout=streams[1],
            stderr=subprocess.STDOUT if merge else streams[2],
        )
        assert process.stdin is process.stdout is process.stderr is None
        assert process.communicate(timeout=TIMEOUT) == (None, None)
        assert [os.get_inheritable(file.fileno()) for file in (incoming, outgoing, errors)] == original_flags
        process.close()
        assert not any(file.closed for file in (incoming, outgoing, errors))
        outgoing.seek(0)
        errors.seek(0)
        assert outgoing.read() == b"from file" + (b"error" if merge else b"")
        assert errors.read() == (b"" if merge else b"error")


def root_with_descendant():
    # The descendant holds the inherited output pipe open after the root exits.
    descendant = "import os; print(os.getpid(), flush=True); " + IDLE
    return python(f"import subprocess, sys; subprocess.Popen([sys.executable, '-u', '-c', {descendant!r}])")


@pytest.mark.parametrize("cleanup", ["kill_tree", "close"])
def test_descendant_is_cancelled_even_after_root_exits(launch, cleanup):
    process = launch(root_with_descendant(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    descendant_pid = int(line(process))
    descendant = win32api.OpenProcess(
        win32con.SYNCHRONIZE | win32con.PROCESS_QUERY_INFORMATION, False, descendant_pid
    )
    try:
        assert process.wait(TIMEOUT) == 0
        assert process.poll() == 0
        assert win32event.WaitForSingleObject(descendant, 0) == win32event.WAIT_TIMEOUT
        getattr(process, cleanup)()
        assert win32event.WaitForSingleObject(descendant, TIMEOUT * 1000) == win32event.WAIT_OBJECT_0
        if cleanup == "kill_tree":
            assert process.communicate(timeout=TIMEOUT) == (b"", b"")
        assert process.returncode == 0
    finally:
        descendant.Close()


def test_concurrent_jobs_do_not_share_jobs_or_inherit_each_others_pipes(launch):
    def start(_):
        process = launch(
            python("print('ready', flush=True); " + IDLE),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        assert line(process).strip() == b"ready"
        return process

    with ThreadPoolExecutor(max_workers=4) as pool:
        processes = list(pool.map(start, range(4)))
    assert len({int(process._job._handle) for process in processes}) == len(processes)
    for index, process in enumerate(processes):
        process.kill_tree()
        # If any other job inherited this writer, this would time out.
        assert process.communicate(timeout=TIMEOUT) == (b"", b"")
        assert all(other.poll() is None for other in processes[index + 1:])


def test_job_has_kill_on_close_without_breakaway():
    job = wp.WindowsJob()
    try:
        limits = win32job.QueryInformationJobObject(job._handle, win32job.JobObjectExtendedLimitInformation)
        flags = limits["BasicLimitInformation"]["LimitFlags"]
        assert flags & win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        assert not flags & (win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK | win32job.JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK)
    finally:
        job.close()
    job.terminate()
    job.close()
    with pytest.raises(ValueError, match="closed"):
        job.assign(os.getpid())


def test_private_job_does_not_kill_unassigned_process(launch):
    with subprocess.Popen(
        python("print('ready', flush=True); " + IDLE),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as unassigned:
        try:
            assert line(unassigned).strip() == b"ready"
            process = launch(python(IDLE))
            process.close()
            assert unassigned.poll() is None
        finally:
            unassigned.kill()
            unassigned.wait(TIMEOUT)


@pytest.mark.parametrize("stage", ["assign", "resume"])
def test_failed_launch_cannot_run_user_code(tmp_path, monkeypatch, stage):
    marker = tmp_path / "must-not-run"
    native = []
    assign = wp.WindowsJob._assign_handle

    def observe(self, handle):
        native.append(win32api.DuplicateHandle(win32api.GetCurrentProcess(), handle, win32api.GetCurrentProcess(),
                                              0, False, win32con.DUPLICATE_SAME_ACCESS))
        if stage == "assign":
            raise OSError("assignment failed")
        assign(self, handle)

    def fail(_):
        raise OSError("resume failed")

    monkeypatch.setattr(wp.WindowsJob, "_assign_handle", observe)
    monkeypatch.setattr(wp, "ResumeThread", fail)
    try:
        with pytest.raises(OSError, match="failed"):
            wp.WindowsProcess(python(f"from pathlib import Path; Path({str(marker)!r}).touch()"),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert len(native) == 1 and win32event.WaitForSingleObject(native[0], 0) == win32event.WAIT_OBJECT_0
        assert not marker.exists()
    finally:
        for handle in native:
            handle.Close()
