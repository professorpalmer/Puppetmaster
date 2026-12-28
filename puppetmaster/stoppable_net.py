"""HTTP connections that a Stop ends, also while the server says nothing.

A worker inside a ``cancellation_scope`` that waits for a model reads from a
socket, and no code of the worker runs until the server answers. Each socket
that opens here inside such a scope is on a list. One thread of the process
looks once a second, with one read of the store for each job, and shuts the
sockets of the stopped tasks. The blocked read then ends at once.

Outside a scope these classes do what ``http.client`` does. The lookup of a
host name is a call of the system, and nothing can cut it.
"""
from __future__ import annotations

import _socket
import contextlib
import errno
import http.client
import os
import selectors
import socket
import sys
import threading
import time
import urllib.request
from typing import Any, Optional

from puppetmaster import cancellation

WATCH_SECONDS = 1.0
# How long a wait for a TCP connection goes on after a Stop was seen.
_LOOK = 0.05
_CONNECTING = {
    getattr(errno, name) for name in ("EINPROGRESS", "EWOULDBLOCK", "EAGAIN", "EALREADY", "WSAEWOULDBLOCK")
    if hasattr(errno, name)
}

_lock = threading.Lock()
# (job ref, task binding) -> (store, open sockets)
_open: "dict[tuple, tuple[Any, list]]" = {}
_watcher: Optional[threading.Thread] = None


def shut(sock: Any) -> None:
    """End a blocked read of another thread. ``close`` alone does not wake it.

    ``SSLSocket.shutdown`` also drops the TLS object that the reader uses, so
    the plain socket call is the one to make.
    """
    # On Windows, select() does not report a shut-down socket, so a read that
    # waits with a timeout goes on. The close of the raw handle ends it. The
    # socket object then has no handle, so the reader cannot use a new one.
    # The normal close would wait for the open reply, so call the one below it.
    with contextlib.suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)
    if sys.platform == "win32":
        with contextlib.suppress(OSError):
            _socket.socket.close(sock)


def watch(sock: Any) -> None:
    """A Stop of the task that runs here ends the reads of ``sock``."""
    global _watcher
    scope = cancellation.current_scope()
    if scope is None:
        return
    store, ref, binding = scope
    with _lock:
        _open.setdefault((ref, binding), (store, []))[1].append(sock)
        if _watcher is None:
            _watcher = threading.Thread(target=_watch, name="puppetmaster-stop-watch", daemon=True)
            _watcher.start()


def release(sock: Any) -> None:
    """The socket goes to another owner: a Stop of this task must not end it."""
    with _lock:
        for key, (_store, sockets) in list(_open.items()):
            sockets[:] = [other for other in sockets if other is not sock]
            if not sockets:
                del _open[key]


def _watch() -> None:
    global _watcher
    while True:
        time.sleep(WATCH_SECONDS)
        with _lock:
            for key, (_store, sockets) in list(_open.items()):
                sockets[:] = [sock for sock in sockets if sock.fileno() >= 0]
                if not sockets:
                    del _open[key]
            if not _open:
                _watcher = None
                return
            waiting = [(store, *key) for key, (store, _sockets) in _open.items()]
        stopped = cancellation.note_stops(waiting)
        with _lock:
            # Under the lock, so that a socket that left the list is not shut.
            for key in stopped:
                for sock in _open.pop(key, (None, ()))[1]:
                    shut(sock)


def _connect(sock: socket.socket, target: Any, timeout: Optional[float]) -> None:
    sock.setblocking(False)
    code = sock.connect_ex(target)
    if code in _CONNECTING:
        deadline = None if timeout is None else time.monotonic() + timeout
        with selectors.DefaultSelector() as selector:
            selector.register(sock, selectors.EVENT_WRITE)
            while not selector.select(_LOOK):
                cancellation.check_seen()
                if deadline is not None and time.monotonic() >= deadline:
                    raise socket.timeout("timed out")
        code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    if code:
        raise OSError(code, os.strerror(code))
    sock.settimeout(timeout)


def open_connection(address: Any, timeout: Any = None, source_address: Any = None) -> socket.socket:
    """``socket.create_connection`` that a Stop ends."""
    if cancellation.current_scope() is None:
        return socket.create_connection(address, timeout, source_address)
    if not isinstance(timeout, (int, float, type(None))):  # http.client's "no value" object
        timeout = socket.getdefaulttimeout()
    error: Optional[OSError] = None
    for family, kind, proto, _name, target in socket.getaddrinfo(address[0], address[1], 0, socket.SOCK_STREAM):
        sock = None
        try:
            sock = socket.socket(family, kind, proto)
            if source_address:
                sock.bind(source_address)
            watch(sock)
            _connect(sock, target, timeout)
            return sock
        except BaseException as exc:
            if sock is not None:
                sock.close()
            if not isinstance(exc, OSError):
                raise
            cancellation.check_seen()
            error = exc
    raise error or OSError("getaddrinfo returns an empty list")


class _Stoppable:
    """Mixin for the two connection classes of ``http.client``."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._create_connection = open_connection

    # An error below names the Stop, not the closed connection.

    def send(self, data: Any) -> None:
        try:
            super().send(data)
        except (OSError, http.client.HTTPException):
            cancellation.check_seen()
            raise

    def getresponse(self) -> Any:
        try:
            response = super().getresponse()
        except (OSError, http.client.HTTPException):
            cancellation.check_seen()
            raise
        try:
            cancellation.check_seen()  # A header that the Stop cut reads as a complete one.
        except cancellation.JobCancelled:
            response.close()
            raise
        return response


class StoppableHTTPConnection(_Stoppable, http.client.HTTPConnection):
    pass


class StoppableHTTPSConnection(_Stoppable, http.client.HTTPSConnection):
    def connect(self) -> None:
        if cancellation.current_scope() is None:
            super().connect()
            return
        http.client.HTTPConnection.connect(self)
        # The TLS object takes the handle of the plain socket, so it goes on
        # the list before the handshake waits for the server.
        self.sock = self._context.wrap_socket(
            self.sock, server_hostname=self._tunnel_host or self.host, do_handshake_on_connect=False)
        watch(self.sock)
        try:
            self.sock.do_handshake()
        except (OSError, ValueError):
            cancellation.check_seen()
            raise


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: Any) -> Any:
        return self.do_open(StoppableHTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: Any) -> Any:
        return self.do_open(StoppableHTTPSConnection, req, context=self._context)


def open_url(req: urllib.request.Request, timeout: Optional[float], context: Any) -> Any:
    """``urllib.request.urlopen`` (proxies, redirects) with connections that a Stop ends."""
    return urllib.request.build_opener(_HTTPHandler(), _HTTPSHandler(context=context)).open(req, timeout=timeout)
