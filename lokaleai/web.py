"""What the web server accepts: the size and the pace of a request, and the names it answers to."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import platform
from collections.abc import Callable
from urllib.parse import urlparse

from uvicorn.protocols.http.h11_impl import H11Protocol

KB, MB = 1024, 1024 * 1024
HEAD_S = 30  # a request line with its headers
CHUNK_S = 30  # the next part of a body
BODY_S = 15 * 60  # a whole body (a plugin over a slow line)
STOP_S = 10  # how long a restart waits for answers that are still on their way
# Largest body per path (the first match counts). The exact limits of the uploads are in their own routes.
UPLOADS = (("/api/appearance/", 5 * MB), ("/api/plugins/install", 26 * MB))
LIMITS = (*UPLOADS, ("/api/auth/", 64 * KB), ("/", 1 * MB))


class Protocol(H11Protocol):
    """HTTP/1.1 that hangs up when a request does not arrive within HEAD_S."""

    _late: asyncio.TimerHandle | None = None

    def _waiting(self) -> bool:
        return self.cycle is None or self.cycle.response_complete

    def _watch(self) -> None:
        if not self._waiting():
            self._unwatch()
        elif self._late is None:
            self._late = self.loop.call_later(HEAD_S, self._hang_up)

    def _unwatch(self) -> None:
        if self._late is not None:
            self._late.cancel()
            self._late = None

    def _hang_up(self) -> None:
        self._late = None
        if self._waiting() and not self.transport.is_closing():
            self.transport.close()

    def connection_made(self, transport) -> None:
        super().connection_made(transport)
        self._watch()

    def data_received(self, data: bytes) -> None:
        super().data_received(data)
        self._watch()

    def connection_lost(self, exc: Exception | None) -> None:
        self._unwatch()
        super().connection_lost(exc)


SERVER = {"http": Protocol, "server_header": False, "timeout_graceful_shutdown": STOP_S}  # for uvicorn.run


class RequestLimits:
    """Refuses a body that is too large (413) or stops arriving (408). `headers` adds the usual response headers."""

    def __init__(self, app, headers: Callable[[str], dict[str, str]]):
        self.app, self.headers = app, headers

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        limit = next((size for prefix, size in LIMITS if path.startswith(prefix)), MB)
        length = next((v for k, v in scope["headers"] if k == b"content-length"), b"0")
        if length.isdigit() and int(length) > limit:
            await self._refuse(send, path, 413, "request_too_large")
            return
        loop = asyncio.get_running_loop()
        end = loop.time() + BODY_S
        got, complete, refused, started = 0, False, None, False

        async def limited_receive():
            nonlocal got, complete, refused
            if refused:
                return {"type": "http.disconnect"}
            if complete:  # only waits for the client to leave: that may take as long as the answer does
                return await receive()
            try:
                message = await asyncio.wait_for(receive(), max(min(CHUNK_S, end - loop.time()), 0.01))
            except TimeoutError:
                refused = (408, "request_timeout")
                return {"type": "http.disconnect"}
            if message["type"] == "http.request":
                got += len(message.get("body", b""))
                complete = not message.get("more_body", False)
                if got > limit:
                    refused = (413, "request_too_large")
                    return {"type": "http.disconnect"}
            return message

        async def limited_send(message) -> None:
            nonlocal started
            if refused and not started:
                return  # the answer to half a request; ours follows below
            started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, limited_send)
        except Exception:
            if not refused:
                raise
        if refused and not started:
            await self._refuse(send, path, *refused)

    async def _refuse(self, send, path: str, status: int, code: str) -> None:
        body = json.dumps({"detail": code}).encode()
        headers = self.headers(path) | {
            "Content-Type": "application/json",
            "Content-Length": str(len(body)),
            "Connection": "close",  # the rest of the body is not read
        }
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        await send({"type": "http.response.start", "status": status, "headers": raw})
        await send({"type": "http.response.body", "body": body})


def is_local_name(host: str, extra: str = "") -> bool:
    """Whether a Host header names this machine or its own network: an address, a name without dots, or a local one."""
    name = (urlparse(f"//{host}").hostname or "").rstrip(".") if host else ""
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    known = {platform.node().lower(), (urlparse(extra).hostname or "").lower()} - {""}
    return "." not in name or name in known or name.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))


class LocalNames:
    """For a listener that is only meant for this machine: other host names are refused, as Ollama itself does."""

    def __init__(self, app, public_url: str = ""):
        self.app, self.public_url = app, public_url

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            host = next((v.decode("latin-1") for k, v in scope["headers"] if k == b"host"), "")
            try:
                known = is_local_name(host, self.public_url)
            except ValueError:
                known = False
            if not known:
                body = b'{"error": "refused by HomeNeuron metering proxy: unknown host name (set LAI_PROXY_KEY to allow it)"}'
                head = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
                await send({"type": "http.response.start", "status": 403, "headers": head})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
