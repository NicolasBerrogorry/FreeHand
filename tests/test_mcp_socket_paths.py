"""Unix socket path limits apply to encoded bytes, not Unicode characters."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from freehand import mcp

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Unix socket filename byte limits")


def test_unicode_home_uses_the_short_socket_fallback(monkeypatch):
    monkeypatch.setattr(mcp.auth, "home", lambda: Path("/home/" + "用" * 30))
    monkeypatch.setattr(Path, "mkdir", lambda *args, **kwargs: None)
    monkeypatch.setattr(mcp.tempfile, "gettempdir", lambda: "/tmp")
    path = mcp._socket_path("server", {"command": "fake"})
    assert path.parent == Path("/tmp")
    assert len(os.fsencode(path)) <= 96


def test_short_ascii_home_keeps_its_private_socket_directory(monkeypatch):
    monkeypatch.setattr(mcp.auth, "home", lambda: Path("/home/test/.freehand"))
    monkeypatch.setattr(Path, "mkdir", lambda *args, **kwargs: None)
    path = mcp._socket_path("server", {"command": "fake"})
    assert path.parent == Path("/home/test/.freehand/mcp")
