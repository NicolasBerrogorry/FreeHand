"""Cross-process lock behavior shared by the runtime and web workbench."""
from __future__ import annotations

import multiprocessing

import pytest

from freehand import workbench
from freehand.runtime import locks
from freehand.runtime.agent import Agent, SessionBusy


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
