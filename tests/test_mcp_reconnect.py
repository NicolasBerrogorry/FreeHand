"""One backend session survives two independently cleaned-up CLI processes."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
import subprocess
import sys
import time

import pytest

from freehand import mcp, processes, session


COUNTER = '''\
import json, os, sys
from pathlib import Path
count = 0
for line in sys.stdin:
    msg = json.loads(line)
    if msg['method'] == 'initialize':
        with Path(sys.argv[1]).open('a') as log:
            log.write(str(os.getpid()) + '\\n')
        result = {'protocolVersion': msg['params']['protocolVersion'], 'capabilities': {}}
    elif msg['method'] == 'tools/call':
        count += 1
        value = msg['params']['arguments'].get('echo', f'{os.getpid()}:{count}')
        result = {'content': [{'type': 'text', 'text': value}]}
    else:
        continue
    print(json.dumps({'id': msg['id'], 'jsonrpc': '2.0', 'result': result}), flush=True)
'''


def test_two_cli_processes_reconnect_to_one_prestarted_backend(tmp_path):
    script, inits = tmp_path / 'counter.py', tmp_path / 'inits'
    script.write_text(COUNTER)
    spec = {'command': sys.executable, 'args': [str(script), str(inits)], 'persistent': True}
    session.save_setting('mcp_servers', {'counter': spec})
    prefix = [sys.executable, '-m', 'freehand', 'mcp']
    with processes.spawn([*prefix, 'serve', 'counter'], stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE) as daemon:
        try:
            until = time.monotonic() + 10
            while not inits.exists():
                assert daemon.poll() is None, daemon.communicate(timeout=1)[1]
                assert time.monotonic() < until, 'backend did not initialize'
                time.sleep(.02)
            outputs, callers = [], []
            for _ in range(2):
                with processes.spawn([*prefix, 'call', 'counter', 'inc'], stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE) as caller:
                    out, err = caller.communicate(timeout=10)
                    assert caller.returncode == 0, err
                    outputs.append(out.decode().strip())
                    callers.append(caller.pid)
            pid, = inits.read_text().splitlines()
            assert callers[0] != callers[1]
            assert outputs == [f'{pid}:1', f'{pid}:2']
            proxy = mcp.PersistentClient('counter', spec, timeout=5)
            with ThreadPoolExecutor(4) as pool:
                large = '\u00e9' * 90000
                results = list(pool.map(lambda _: proxy.call('inc', {'echo': large}), range(4)))
                assert all(r['content'][0]['text'] == large for r in results)
            assert mcp._sock_call(proxy.sock, {'op': 'stop'}, 5) == {'ok': True}
            assert daemon.wait(timeout=5) == 0
        finally:
            daemon.kill_tree()


def test_private_endpoint_depends_on_home_name_and_effective_command(tmp_path, monkeypatch):
    monkeypatch.setenv('VALUE', 'first')
    spec = {'command': 'example', 'env': {'KEY': '${VALUE}'}}
    base = mcp._socket_path('sample', spec)
    assert base == mcp._socket_path('sample', dict(spec))
    assert base != mcp._socket_path('different', spec)
    monkeypatch.setenv('VALUE', 'second')
    assert base != mcp._socket_path('sample', spec)
    monkeypatch.setenv('VALUE', 'first')
    monkeypatch.setenv('FREEHAND_HOME', str(tmp_path / 'other'))
    assert base != mcp._socket_path('sample', spec)


@pytest.mark.skipif(os.name != 'nt', reason='Windows pipe ACLs')
def test_windows_checks_pipe_owner_and_has_only_the_logon_allow_ace(monkeypatch):
    import win32security as sec
    import win32api
    import win32file
    import pywintypes
    import winerror
    from freehand.mcp_winpipe import Endpoint, identity
    ep = Endpoint(str(mcp._socket_path('acl', {'command': 'unused'})), identity())
    with ep.listen():
        with closing(ep.connect(time.monotonic() + 3)) as ch:
            sd = sec.GetSecurityInfo(ch.handle, sec.SE_KERNEL_OBJECT,
                                     sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
            acl = sd.GetSecurityDescriptorDacl()
            assert acl.GetAceCount() == 1
            (kind, _), _, sid = acl.GetAce(0)
            assert kind == sec.ACCESS_ALLOWED_ACE_TYPE
            assert sec.ConvertSidToStringSid(sid) == ep.principal[1]
        sec.ImpersonateAnonymousToken(win32api.GetCurrentThread())
        try:
            with pytest.raises(pywintypes.error) as denied:
                win32file.CreateFile(ep.address, win32file.GENERIC_READ, 0, None, win32file.OPEN_EXISTING, 0, None)
            assert denied.value.winerror == winerror.ERROR_ACCESS_DENIED
        finally:
            sec.RevertToSelf()
    with ep.listen():
        monkeypatch.setattr(ep, 'principal', ('wrong expected owner', ep.principal[1]))
        with pytest.raises(PermissionError, match='unexpected owner'):
            ep.connect(time.monotonic() + 2)


@pytest.mark.skipif(os.name != 'nt', reason='Windows startup is explicitly outside reconnect')
def test_missing_windows_daemon_does_not_spawn_or_silently_use_fresh_client(monkeypatch):
    from unittest.mock import Mock
    spawn = Mock(side_effect=AssertionError('unexpected process launch'))
    monkeypatch.setattr(subprocess, 'Popen', spawn)
    spec = {'command': 'unused', 'persistent': True}
    with pytest.raises(mcp.McpError, match='mcp serve absent'):
        with mcp.open_client('absent', spec, timeout=.2) as client:
            client.tools()
    spawn.assert_not_called()


def test_idle_expiry_and_clean_restart(tmp_path):
    script = tmp_path / 'count.py'
    script.write_text(COUNTER)
    inits = tmp_path / 'inits'
    spec = {'command': sys.executable, 'args': [str(script), str(inits)], 'persistent': True}
    for _ in range(2):
        assert mcp.serve_daemon('idle', spec, idle_s=.1) == 0
    assert len(inits.read_text().splitlines()) == 2


@pytest.mark.skipif(os.name != 'nt', reason='message-mode pipe behavior')
def test_busy_pipe_and_cancelled_io_are_bounded():
    from freehand.mcp_winpipe import Endpoint, identity
    ep = Endpoint(str(mcp._socket_path('busy', {'command': 'unused'})), identity())
    with ep.listen() as accept, closing(ep.connect(time.monotonic() + 2)) as ch:
        with pytest.raises(TimeoutError):
            ep.connect(time.monotonic() + .1)
        with closing(accept(time.monotonic() + 2)) as peer:
            with pytest.raises(TimeoutError):
                peer.recv_bytes(time.monotonic() + .1)
            with pytest.raises(TimeoutError):
                ch.send_bytes(b'x' * (2 * 1024 * 1024), time.monotonic() + .1)


@pytest.mark.skipif(os.name != 'nt', reason='message-mode pipe framing')
def test_pipe_rejects_large_input_before_json_decode(monkeypatch):
    from freehand import mcp_winpipe
    monkeypatch.setattr(mcp_winpipe, 'MAX_BYTES', 65536)
    from freehand.mcp_winpipe import Endpoint, identity
    ep = Endpoint(str(mcp._socket_path('size', {'command': 'unused'})), identity())
    with ep.listen() as accept, closing(ep.connect(time.monotonic() + 2)) as ch:
        with closing(accept(time.monotonic() + 2)) as peer:
            # Feed the pipe directly to exercise a peer which did not use Freehand's writer.
            import _winapi
            ov, _ = _winapi.WriteFile(int(ch.handle), b'x' * 65537, overlapped=True)
            with pytest.raises(ValueError, match='too large'):
                peer.recv_bytes(time.monotonic() + 2)
            ov.GetOverlappedResult(True)
            with pytest.raises(ValueError, match='too large'):
                ch.send_bytes(b'x' * 65537, time.monotonic() + 2)


def test_a_missing_backend_reply_does_not_hold_the_next_connection(tmp_path):
    import threading
    script = tmp_path / 'slow.py'
    script.write_text(COUNTER.replace("        count += 1", "        if msg['params']['name'] == 'silent': continue\n"
                                     "        count += 1"))
    inits = tmp_path / 'inits'
    spec = {'command': sys.executable, 'args': [str(script), str(inits)], 'persistent': True}
    worker = threading.Thread(target=mcp.serve_daemon, args=('slow', spec, 8), daemon=True)
    worker.start()
    proxy = mcp.PersistentClient('slow', spec, timeout=1)
    try:
        until = time.monotonic() + 6
        while not inits.exists():
            assert time.monotonic() < until
            time.sleep(.02)
        with pytest.raises(mcp.McpError, match='no answer'):
            proxy.call('silent', {})
        assert proxy.call('inc', {})['content'][0]['text'].endswith(':1')
    finally:
        mcp._sock_call(proxy.sock, {'op': 'stop'}, 2)
        worker.join(timeout=3)
    assert not worker.is_alive()
