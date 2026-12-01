"""Public-only forward proxy for the opt-in challenge browser.

Chromium is launched with this proxy, so it never resolves or connects to a
host itself: every request, including each HTTP redirect hop, WebSocket and
subframe, arrives here as ``CONNECT host:port`` or as an absolute-URI request.
The proxy resolves the host with the same policy as AniBridge's HTTP transport
(``provider_policy._resolve_public_addresses``), refuses non-public answers,
and connects to that validated address. That also closes DNS rebinding,
because Chromium never sees a second, unchecked resolution.

HTTPS traffic stays end-to-end encrypted: the proxy only tunnels the bytes of
Chromium's own TLS session, so sites see the browser's normal fingerprint.
Playwright routes loopback addresses through a configured proxy as well, so
``localhost`` cannot bypass it.
"""

from __future__ import annotations

import select
import socket
import socketserver
import threading
from typing import Optional
from urllib.parse import urlsplit

from loguru import logger

# Same resolver and public-address policy as the verified HTTP transport.
from app.core.downloader.provider_policy import _resolve_public_addresses

__all__ = ["proxy_server_url"]

_MAX_HEADER_BYTES = 64 * 1024
_CONNECT_TIMEOUT_SECONDS = 15
_IDLE_TIMEOUT_SECONDS = 120
_HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "proxy-authorization", "proxy-connection"}
)

_server_lock = threading.Lock()
_server: Optional["_ProxyServer"] = None


class _Refused(Exception):
    """The requested destination is not allowed or not reachable."""


def _split_host_port(authority: str, default_port: int) -> tuple[str, int]:
    """Split ``host[:port]`` (with optional IPv6 brackets) into its parts."""
    parsed = urlsplit(f"//{authority}")
    if not parsed.hostname:
        raise _Refused("missing host")
    try:
        port = parsed.port or default_port
    except ValueError as exc:
        raise _Refused("invalid port") from exc
    return parsed.hostname, port


def _connect_public(host: str, port: int) -> socket.socket:
    """Connect to ``host`` only if every resolved address is public."""
    try:
        addresses = _resolve_public_addresses(host, port)
    except (OSError, ValueError) as exc:
        raise _Refused(f"non-public or unresolvable host ({exc})") from exc
    last_error: Optional[OSError] = None
    for address in addresses:
        try:
            return socket.create_connection(
                (address, port), timeout=_CONNECT_TIMEOUT_SECONDS
            )
        except OSError as exc:
            last_error = exc
    raise _Refused(f"connection failed ({last_error})")


def _pipe(client: socket.socket, upstream: socket.socket) -> None:
    """Relay bytes both ways until either side closes or goes idle."""
    sockets = [client, upstream]
    for sock in sockets:
        sock.settimeout(None)
    while True:
        readable, _, failed = select.select(sockets, [], sockets, _IDLE_TIMEOUT_SECONDS)
        if failed or not readable:
            return
        for source in readable:
            try:
                data = source.recv(65536)
            except OSError:
                return
            if not data:
                return
            target = upstream if source is client else client
            try:
                target.sendall(data)
            except OSError:
                return


class _ProxyHandler(socketserver.StreamRequestHandler):
    """Handle one proxied connection: CONNECT tunnel or plain HTTP request."""

    # Unbuffered: nothing the client sends after the head may be held back
    # in a Python buffer, because the relay reads the socket directly.
    rbufsize = 0

    def handle(self) -> None:
        try:
            head = self._read_head()
        except _Refused, OSError:
            return
        request_line, *header_lines = head.split("\r\n")
        try:
            method, target, version = request_line.split(" ", 2)
        except ValueError:
            self._reply(400, "Bad Request")
            return

        host = "?"
        try:
            if method.upper() == "CONNECT":
                host, port = _split_host_port(target, 443)
                upstream = _connect_public(host, port)
                self.connection.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            else:
                parsed = urlsplit(target)
                if parsed.scheme not in ("http", "ws") or not parsed.netloc:
                    raise _Refused("only absolute http URLs are proxied")
                host, port = _split_host_port(parsed.netloc, 80)
                upstream = _connect_public(host, port)
                path = parsed.path or "/"
                if parsed.query:
                    path += f"?{parsed.query}"
                kept = [
                    line
                    for line in header_lines
                    if line and line.split(":", 1)[0].strip().lower() not in _HOP_BY_HOP
                ]
                # One request per connection: a later request on the same
                # client connection could name another host.
                upgrade = any(
                    line.lower().startswith("upgrade:") for line in header_lines
                )
                connection = "Upgrade" if upgrade else "close"
                request = "\r\n".join(
                    [f"{method} {path} {version}", *kept, f"Connection: {connection}"]
                )
                upstream.sendall(request.encode("latin-1") + b"\r\n\r\n")
        except _Refused as exc:
            # Host only: full URLs may carry tokens.
            logger.warning("Browser proxy refused {}: {}", host, exc)
            self._reply(403, "Forbidden")
            return

        with upstream:
            _pipe(self.connection, upstream)

    def _read_head(self) -> str:
        """Read the request line and headers, bounded in size."""
        lines: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(_MAX_HEADER_BYTES + 1)
            if not line:
                raise _Refused("connection closed")
            total += len(line)
            if total > _MAX_HEADER_BYTES:
                raise _Refused("headers too large")
            if line in (b"\r\n", b"\n"):
                break
            lines.append(line.rstrip(b"\r\n"))
        return "\r\n".join(part.decode("latin-1") for part in lines)

    def _reply(self, status: int, reason: str) -> None:
        try:
            self.connection.sendall(
                f"HTTP/1.1 {status} {reason}\r\nContent-Length: 0\r\n"
                "Connection: close\r\n\r\n".encode("ascii")
            )
        except OSError:
            pass


class _ProxyServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


def proxy_server_url() -> str:
    """Start the proxy once (loopback only) and return its URL."""
    global _server
    with _server_lock:
        if _server is None:
            server = _ProxyServer(("127.0.0.1", 0), _ProxyHandler)
            threading.Thread(
                target=server.serve_forever,
                name="anibridge-browser-proxy",
                daemon=True,
            ).start()
            _server = server
            logger.debug(
                "Browser proxy listening on 127.0.0.1:{}", server.server_address[1]
            )
        return f"http://127.0.0.1:{_server.server_address[1]}"
