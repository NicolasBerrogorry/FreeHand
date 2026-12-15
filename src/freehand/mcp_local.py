"""One bounded JSON request/reply per private local connection (Unix socket or Windows named pipe)."""
from __future__ import annotations

import contextlib
import os
import socket
import time
from pathlib import Path

MAX_BYTES = 32 * 1024 * 1024


def remaining(deadline: float) -> float:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("local endpoint deadline expired")
    return left


class UnixChannel:
    def __init__(self, sock):
        self.sock = sock

    def send_bytes(self, data, deadline):
        if len(data) + 1 > MAX_BYTES:
            raise ValueError("MCP message too large")
        self.sock.settimeout(remaining(deadline))
        self.sock.sendall(data + b"\n")
        self.sock.shutdown(socket.SHUT_WR)

    def recv_bytes(self, deadline):
        buf = bytearray()
        while not buf.endswith(b"\n"):
            self.sock.settimeout(remaining(deadline))
            chunk = self.sock.recv(min(65536, MAX_BYTES + 1 - len(buf)))
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > MAX_BYTES:
                raise ValueError("MCP message too large")
        return bytes(buf)

    def close(self):
        self.sock.close()


def pipe_address(key: str) -> str:
    import hashlib
    from .mcp_winpipe import identity
    digest = hashlib.sha256("\0".join((*identity(), key)).encode()).hexdigest()
    return r"\\.\pipe\freehand-mcp-" + digest


def connect(address, deadline):
    if os.name == "nt":
        from .mcp_winpipe import Endpoint, identity
        return Endpoint(str(address), identity()).connect(deadline)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(remaining(deadline))
        sock.connect(str(address))
        return UnixChannel(sock)
    except BaseException:
        sock.close()
        raise


@contextlib.contextmanager
def listen(address):
    if os.name == "nt":
        from .mcp_winpipe import Endpoint, identity
        with Endpoint(str(address), identity()).listen() as accept:
            yield accept
        return
    path = Path(address)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as srv:
        mask = os.umask(0o177)
        try:
            srv.bind(str(path))
        finally:
            os.umask(mask)
        path.chmod(0o600)
        srv.listen(16)

        def accept(deadline):
            srv.settimeout(remaining(deadline))
            return UnixChannel(srv.accept()[0])

        yield accept
