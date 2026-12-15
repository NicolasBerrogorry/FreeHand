"""Local-only named pipes implementing the multiprocessing byte-message contract on Windows."""
from __future__ import annotations

import _winapi
import ctypes
import math
from contextlib import contextmanager, suppress

import pywintypes
import win32api
import win32con
import win32file
import win32pipe
import win32security as security
import winerror

from .mcp_local import MAX_BYTES, remaining


@contextmanager
def _native_errors():
    try:
        yield
    except pywintypes.error as exc:
        raise ctypes.WinError(exc.winerror) from exc


@_native_errors()
def identity():
    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user, _ = security.GetTokenInformation(token, security.TokenUser)
        for sid, attrs in security.GetTokenInformation(token, security.TokenGroups):
            if attrs & 0xc0000000 == 0xc0000000:  # SE_GROUP_LOGON_ID
                return security.ConvertSidToStringSid(user), security.ConvertSidToStringSid(sid)
    finally:
        token.Close()
    raise PermissionError('no Windows logon SID available for a private MCP endpoint')


def _ms(deadline):
    return min(0xfffffffe, math.ceil(remaining(deadline) * 1000))


def _finish(ov, deadline):
    try:
        if _winapi.WaitForSingleObject(ov.event, _ms(deadline)) == _winapi.WAIT_TIMEOUT:
            raise TimeoutError('named pipe deadline expired')
        return ov.GetOverlappedResult(True)
    except BaseException:
        # Keep the OVERLAPPED and buffer alive until cancellation completes.
        ov.cancel()
        with suppress(OSError):
            ov.GetOverlappedResult(True)
        raise


class Channel:
    def __init__(self, handle):
        self.handle = handle

    def close(self):
        self.handle.Close()

    def send_bytes(self, data, deadline):
        if len(data) > MAX_BYTES:
            raise ValueError("MCP message too large")
        ov, _ = _winapi.WriteFile(int(self.handle), data, overlapped=True)
        written, err = _finish(ov, deadline)
        if err or written != len(data):
            raise OSError('incomplete named pipe write')

    def recv_bytes(self, deadline):
        data = bytearray()
        while True:
            ov, _ = _winapi.ReadFile(int(self.handle), 65536, overlapped=True)
            size, err = _finish(ov, deadline)
            if len(data) + size > MAX_BYTES or (len(data) + size == MAX_BYTES and err == winerror.ERROR_MORE_DATA):
                raise ValueError('MCP message too large')
            data.extend(ov.getbuffer())
            if err == 0:
                return bytes(data)
            if err != winerror.ERROR_MORE_DATA:
                raise OSError(f'named pipe read failed ({err})')


class Endpoint:
    def __init__(self, address, principal):
        self.address = address
        self.principal = principal

    @_native_errors()
    def connect(self, deadline):
        flags = win32file.FILE_FLAG_OVERLAPPED | win32con.SECURITY_SQOS_PRESENT | win32file.SECURITY_IDENTIFICATION
        while True:
            remaining(deadline)
            try:
                h = win32file.CreateFile(self.address, win32con.GENERIC_READ | win32con.GENERIC_WRITE, 0, None,
                                         win32con.OPEN_EXISTING, flags, None)
                break
            except pywintypes.error as exc:
                if exc.winerror == winerror.ERROR_FILE_NOT_FOUND:
                    raise FileNotFoundError('no persistent MCP daemon listening') from exc
                if exc.winerror == winerror.ERROR_ACCESS_DENIED:
                    raise PermissionError('access to persistent MCP pipe denied') from exc
                if exc.winerror != winerror.ERROR_PIPE_BUSY:
                    raise
                try:
                    win32pipe.WaitNamedPipe(self.address, _ms(deadline))
                except pywintypes.error as wait_error:
                    if wait_error.winerror == winerror.ERROR_SEM_TIMEOUT:
                        raise TimeoutError('persistent MCP pipe is busy') from wait_error
                    raise
        try:
            sd = security.GetSecurityInfo(h, security.SE_KERNEL_OBJECT, security.OWNER_SECURITY_INFORMATION)
            if security.ConvertSidToStringSid(sd.GetSecurityDescriptorOwner()) != self.principal[0]:
                raise PermissionError('unexpected owner of persistent MCP pipe')
            win32pipe.SetNamedPipeHandleState(h, win32pipe.PIPE_READMODE_MESSAGE, None, None)
            return Channel(h)
        except BaseException:
            h.Close()
            raise

    @contextmanager
    def listen(self):
        user, logon = self.principal
        sa = pywintypes.SECURITY_ATTRIBUTES()
        sa.bInheritHandle = False
        sa.SECURITY_DESCRIPTOR = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
            f'O:{user}D:P(A;;GA;;;{logon})', security.SDDL_REVISION_1)

        @_native_errors()
        def instance(first=False):
            flags = win32pipe.PIPE_ACCESS_DUPLEX | win32file.FILE_FLAG_OVERLAPPED
            if first:
                flags |= win32pipe.FILE_FLAG_FIRST_PIPE_INSTANCE
            mode = win32pipe.PIPE_TYPE_MESSAGE | win32pipe.PIPE_READMODE_MESSAGE | win32pipe.PIPE_REJECT_REMOTE_CLIENTS
            return win32pipe.CreateNamedPipe(self.address, flags, mode, win32pipe.PIPE_UNLIMITED_INSTANCES,
                                             65536, 65536, 0, sa)

        pending = instance(first=True)
        try:
            def accept(deadline):
                nonlocal pending
                while True:
                    remaining(deadline)
                    try:
                        ov = _winapi.ConnectNamedPipe(int(pending), overlapped=True)
                        _, err = _finish(ov, deadline)
                    except OSError as exc:
                        if getattr(exc, 'winerror', None) not in (winerror.ERROR_NO_DATA, winerror.ERROR_BROKEN_PIPE):
                            raise
                        err = exc.winerror
                    if err in (0, winerror.ERROR_PIPE_CONNECTED):
                        break
                    if err not in (winerror.ERROR_NO_DATA, winerror.ERROR_BROKEN_PIPE):
                        raise OSError(f'named pipe accept failed ({err})')
                    # A queued client left before accept. Keep the listener alive for the next one.
                    abandoned, pending = pending, instance()
                    abandoned.Close()
                # Keep the name continuously owned. Close the connected instance after its reply;
                # DisconnectNamedPipe would discard bytes not yet read by the client.
                connected, pending = pending, instance()
                return Channel(connected)
            yield accept
        finally:
            pending.Close()
