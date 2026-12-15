"""Shell selection, runtime integration and terminal transports on the actual host."""
from __future__ import annotations

import io
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest
from rich.console import Console

from fakes import FakeResponses, call, make_session, say
from freehand import cli, hooks, inputs, processes, session, workbench
from freehand.runtime import locks, shellenv
from freehand.runtime.agent import Agent, Cancelled, SessionBusy, tool_specs
from freehand.runtime.processes import shell
from freehand.terminals import Terminal

HOST_SHELL = "pwsh" if os.name == "nt" else "bash"


def command(powershell: str, posix: str) -> str:
    return powershell if os.name == "nt" else posix


def wait_for(predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for the subprocess")


def test_missing_or_invalid_explicit_shell_is_not_replaced():
    with pytest.raises(FileNotFoundError, match="Shell not found"):
        shell("freehand-shell-that-does-not-exist")
    with pytest.raises(ValueError, match="non-empty"):
        shell("")


@pytest.mark.skipif(os.name == "nt", reason="POSIX login shell compatibility")
def test_existing_custom_interactive_shell_keeps_its_original_launch_contract(monkeypatch):
    monkeypatch.setenv("SHELL", "/custom/user-shell")
    monkeypatch.setattr(shutil, "which", lambda value: value)
    assert shell(interactive=True).interactive() == ["/custom/user-shell", "-i"]


@pytest.mark.parametrize("name", ["pwsh", "powershell", "cmd"] if os.name == "nt" else ["bash", "sh"])
def test_shell_executes_with_cwd_environment_and_exit_code(tmp_path, name):
    if not shutil.which(name):
        pytest.skip(f"{name} is not installed")
    chosen = shell(name)
    if chosen.kind == "powershell":
        text = "Write-Output $env:FREEHAND_PROBE; (Get-Location).Path; exit 7"
    elif chosen.kind == "cmd":
        text = "echo %FREEHAND_PROBE% & cd & exit /b 7"
    else:
        text = 'printf "%s\\n" "$FREEHAND_PROBE"; pwd; exit 7'
    proc = processes.spawn(chosen.command(text), cwd=tmp_path, env={**os.environ, "FREEHAND_PROBE": "test-value"},
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    try:
        stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 7, stderr
        assert "test-value" in stdout.decode()
        assert str(tmp_path).lower() in stdout.decode().lower()
    finally:
        proc.kill_tree()
        proc.close()


def test_headless_host_runs_native_shell_against_fake_provider(tmp_path):
    text = command("Write-Output ([char]0xE9); Set-Content result.txt done",
                   "printf '\\303\\251\\n'; printf done > result.txt")
    srv = FakeResponses([[call("bash", 1, command=text, description="Create the result")], [say("Finished")]])
    try:
        root = make_session(tmp_path, srv.url, shell=HOST_SHELL)
        from freehand.ui import run_headless
        rc, _ = run_headless(root, console=Console(file=io.StringIO()))
        assert rc == 0
        assert (tmp_path / "work" / "result.txt").read_text().strip() == "done"
        request = srv.requests[0]
        assert HOST_SHELL in request["tools"][0]["description"]
        assert any("\u00e9" in item.get("output", "") for item in srv.requests[1]["input"])
    finally:
        srv.close()


def test_command_timeout_and_cancel_stop_the_process_tree(tmp_path):
    agent = Agent(tmp_path / "session")
    agent.cfg.update(workdir=str(tmp_path), shell=HOST_SHELL)
    slow = command("Start-Sleep -Seconds 30", "sleep 30")
    result = agent.tool_bash({"command": slow, "timeout_s": 1}, 0)
    assert "[killed after 1s timeout]" in result
    assert agent._proc is None

    errors = []

    def run():
        try:
            agent.tool_bash({"command": slow}, 1)
        except Cancelled:
            errors.append("cancelled")

    thread = threading.Thread(target=run)
    thread.start()
    try:
        wait_for(lambda: agent._proc is not None)
        agent.cancel()
        thread.join(timeout=10)
        assert not thread.is_alive() and errors == ["cancelled"]
    finally:
        agent.cancel()
        thread.join(timeout=10)


def test_bang_command_uses_the_configured_shell(tmp_path):
    session.save_setting("shell", HOST_SHELL)
    rc, output = inputs.run_shell(command("Write-Output 'bang-output'; exit 3", "printf bang-output; exit 3"),
                                  tmp_path)
    assert rc == 3 and "bang-output" in output


def test_hooks_use_native_shell_and_preserve_json_input(tmp_path):
    session.save_setting("shell", HOST_SHELL)
    text = command(
        "$body = [Console]::In.ReadToEnd() | ConvertFrom-Json; [Console]::Error.Write($body.event); exit 4",
        "read body; printf '%s' \"$body\" >&2; exit 4",
    )
    session.save_setting("hooks", {"pre_bash": text})
    result = hooks.run_event("pre_bash", {"command": "not executed"}, cwd=tmp_path, blocking=True)
    assert "pre_bash" in result


def _try_lock(path, connection):
    with open(path, "a+") as stream:
        try:
            locks.acquire(stream, blocking=False)
        except BlockingIOError:
            connection.send(False)
        else:
            locks.release(stream)
            connection.send(True)
    connection.close()


def test_file_lock_excludes_other_processes_and_releases(tmp_path):
    path = tmp_path / "session.lock"
    context = multiprocessing.get_context("spawn")
    with path.open("a+") as stream:
        for held in (True, False):
            if held:
                locks.acquire(stream)
            reader, writer = context.Pipe(duplex=False)
            child = context.Process(target=_try_lock, args=(str(path), writer))
            child.start()
            writer.close()
            try:
                assert reader.poll(15)
                assert reader.recv() is not held
            finally:
                reader.close()
                child.join(15)
                if child.is_alive():
                    child.kill()
                    child.join()
                if held:
                    locks.release(stream)
            assert child.exitcode == 0


def test_session_and_workbench_share_the_same_lock(tmp_path):
    first, second = Agent(tmp_path), Agent(tmp_path)
    with first._session_lock():
        assert workbench.locked(tmp_path)
        with pytest.raises(SessionBusy):
            with second._session_lock():
                pytest.fail("A competing session acquired the same lock")
    assert not workbench.locked(tmp_path)
    with second._session_lock():
        pass


def test_core_environment_preserves_windows_runtime_variables_without_secrets():
    env = {"Path": "tools", "SystemRoot": "windows", "TEMP": "tmp", "OPENAI_API_KEY": "not-a-real-key"}
    assert shellenv.filter_env(env, {"inherit": "core"}) == {
        "Path": "tools", "SystemRoot": "windows", "TEMP": "tmp"}


def test_posix_tool_description_stays_unchanged_unless_shell_is_selected(tmp_path):
    agent = Agent(tmp_path)
    if os.name != "nt":
        assert agent.tools == tool_specs(agent.user)
    agent.cfg["shell"] = HOST_SHELL
    assert HOST_SHELL in agent.tools[0]["description"]
    assert agent.tools[0]["name"] == "bash"


def test_native_cli_is_not_blocked_by_platform(capsys):
    assert cli.main(["sessions"]) == 0
    assert "does not run natively" not in capsys.readouterr().err


@pytest.mark.parametrize("name", ["pwsh", "powershell", "cmd"] if os.name == "nt" else ["bash", "sh"])
def test_source_checkout_command_reaches_this_interpreter_without_a_path_entry(tmp_path, monkeypatch, name):
    session.save_setting("shell", name)
    original = shutil.which
    monkeypatch.setattr(shutil, "which", lambda value: None if value == "freehand" else original(value))
    chosen = shell(name)
    proc = processes.spawn(chosen.command(session.own_command() + " --version"), cwd=tmp_path,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    try:
        stdout, stderr = proc.communicate(timeout=15)
        assert proc.returncode == 0, stderr
        assert cli.__version__.encode() in stdout
    finally:
        proc.kill_tree()
        proc.close()


@pytest.mark.parametrize("name", ["powershell", "cmd"] if os.name == "nt" else ["bash"])
def test_connectivity_check_requests_and_executes_the_selected_shell_syntax(name):
    session.save_setting("shell", name)
    session.save_setting("auth", "none")
    text = ("Write-Output freehand-check; Get-Content check_token.txt" if name == "powershell"
            else "echo freehand-check && type check_token.txt" if name == "cmd"
            else "echo freehand-check && cat check_token.txt")
    srv = FakeResponses([[call("bash", 1, command=text)], [say("Finished")]])
    try:
        assert cli.main(["--provider", "openai-responses", "--api-base", srv.url, "check"]) == 0
        assert text in str(srv.requests[0]["input"])
    finally:
        srv.close()


def test_terminal_round_trip_resize_and_shutdown(tmp_path):
    session.save_setting("shell", HOST_SHELL)
    terminal = Terminal(tmp_path, "test")
    try:
        terminal.resize(40, 110)
        terminal.write(command("Write-Output ('terminal-' + 'ready')\r", "printf 'terminal-%s\\n' ready\n"))

        def received():
            text = terminal.read()["output"]
            if "\x1b[6n" in text:
                terminal.write("\x1b[1;1R")
            return "terminal-ready" in text

        wait_for(received)
        assert terminal.read()["exit"] is None
    finally:
        terminal.close()
    assert terminal.read()["exit"] is not None
    assert not terminal.reader.is_alive()


@pytest.mark.skipif(os.name != "nt", reason="Windows ConPTY ownership")
def test_terminal_creation_failure_releases_its_job(tmp_path, monkeypatch):
    import winpty
    from freehand import windows_process
    from freehand.terminals import WindowsPty
    closed = []
    monkeypatch.setattr(windows_process, "WindowsJob", lambda: SimpleNamespace(close=lambda: closed.append(True)))

    def unavailable(*args, **kwargs):
        raise OSError("ConPTY unavailable")

    monkeypatch.setattr(winpty, "PTY", unavailable)
    with pytest.raises(OSError, match="ConPTY unavailable"):
        WindowsPty(tmp_path, shell(HOST_SHELL), dict(os.environ))
    assert closed == [True]


@pytest.mark.skipif(os.name == "nt", reason="POSIX hangup handling")
def test_terminal_closes_its_reader_when_a_child_ignores_hangup(tmp_path):
    session.save_setting("shell", "bash")
    terminal = Terminal(tmp_path, "test")
    child = []
    try:
        terminal.write("sh -c 'trap \"\" HUP; printf \"surviving-%s:%s\\n\" child \"$$\"; exec sleep 30' &\n")

        def ready():
            match = re.search(r"surviving-child:(\d+)", terminal.read()["output"])
            if match:
                child.append(int(match[1]))
            return bool(match)

        wait_for(ready)
        terminal.close()
        assert not terminal.reader.is_alive()
    finally:
        if child:
            try:
                os.kill(child[0], signal.SIGKILL)
            except ProcessLookupError:
                pass
        terminal.close()


def test_web_terminal_uses_the_same_native_backend(tmp_path):
    from test_server import Client
    session.save_setting("shell", HOST_SHELL)
    client = Client(tmp_path / "project")
    try:
        session.set_trust(client.hub.cwd, True)
        status, created = client.request("/api/sessions", {})
        assert status == 200, created
        sid = created["id"]
        status, opened = client.request("/api/workbench/terminal", {"session": sid, "action": "start"})
        assert status == 200, opened
        terminal = client.hub.workbench.terminals[opened["id"]]
        terminal.write(command("Write-Output ('web-' + 'ready')\r", "printf 'web-%s\\n' ready\n"))

        def received():
            text = terminal.read()["output"]
            if "\x1b[6n" in text:
                terminal.write("\x1b[1;1R")
            return "web-ready" in text

        wait_for(received)
        status, closed = client.request("/api/workbench/terminal", {
            "session": sid, "action": "close", "id": opened["id"]})
        assert status == 200, closed
        assert not terminal.reader.is_alive()
    finally:
        client.close()
