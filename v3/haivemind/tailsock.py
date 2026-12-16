"""Tailscale Serve over a unix socket, the one place a Tailscale login header can be believed.

Serve reaches us from loopback and adds Tailscale-User-Login, but any local program can send that header to a
loopback port too. A unix socket can tell them apart: the kernel reports the uid of whoever connected (SO_PEERCRED),
and tailscaled runs as root while a local agent does not. Connections from uid 0 are marked as coming from Serve
(SERVE_PEER); any other connection to the socket gets the marker "unix-other" and is never trusted.
The socket serves the console only, on the same event loop as the main listener: the store has one sqlite
connection and no locks, so nothing may reach it from a second thread.
Point Serve at it with: tailscale serve --bg unix:/path/to/tailscale.sock
"""
import asyncio, contextlib, os, socket, stat, struct

import uvicorn
from uvicorn.protocols.http.h11_impl import H11Protocol

from .server import SERVE_PEER

TRUSTED_UID = 0  # tailscaled


def peer_uid(sock):
    try:
        return struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[1]
    except (OSError, AttributeError):
        return None


class ServeProtocol(H11Protocol):
    """scope["client"] becomes (SERVE_PEER, 0) for root, ("unix-other", 0) for anyone else; fails closed when unknown."""
    def connection_made(self, transport):
        super().connection_made(transport)
        uid = peer_uid(transport.get_extra_info("socket"))
        self.client = (SERVE_PEER if uid == TRUSTED_UID else "unix-other", 0)


class _Second(uvicorn.Server):
    def capture_signals(self):  # the main server owns SIGINT and SIGTERM
        return contextlib.nullcontext()


def console_only(asgi):
    async def only(scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http" and (path == "/console" or path.startswith("/console/")):
            return await asgi(scope, receive, send)
        await send({"type": "http.response.start", "status": 404, "headers": [(b"content-type", b"text/plain")]})
        await send({"type": "http.response.body", "body": b"not found"})
    return only


async def both(main, asgi, path):
    """Run the main uvicorn server and the 0600 console socket on one event loop until the main one exits."""
    path = os.path.expanduser(path)
    if os.path.lexists(path):
        if not stat.S_ISSOCK(os.lstat(path).st_mode):
            raise RuntimeError(f"{path} exists and is not a socket")
        os.unlink(path)
    sock = _Second(uvicorn.Config(console_only(asgi), uds=path, http=ServeProtocol, log_level="warning", lifespan="off", proxy_headers=False))
    old = os.umask(0o177)
    try:
        task = asyncio.create_task(sock.serve())
        while not sock.started:  # wait for bind, under the same umask
            if task.done():
                task.result()
                raise RuntimeError(f"unix socket {path} did not start")
            await asyncio.sleep(0.01)
    finally:
        os.umask(old)
    os.chmod(path, 0o600)
    try:
        await main.serve()
    finally:
        sock.should_exit = True
        await task
