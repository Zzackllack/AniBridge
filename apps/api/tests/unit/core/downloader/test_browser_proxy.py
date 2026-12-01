"""Public-only forward proxy used by the challenge browser (real sockets)."""

from __future__ import annotations

import http.server
import socket
import threading

import pytest

from app.core.downloader import browser_proxy


@pytest.fixture
def proxy_port():
    """Run a private proxy instance on an ephemeral loopback port."""
    server = browser_proxy._ProxyServer(("127.0.0.1", 0), browser_proxy._ProxyHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture
def local_site():
    """A plain HTTP server standing in for a 'public' destination."""
    hits: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            body = b"public-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], hits
    server.shutdown()
    server.server_close()


def _send(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(data)
        chunks = []
        while True:
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                break
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)


@pytest.mark.parametrize(
    "request_head",
    [
        b"CONNECT 127.0.0.1:{port} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"CONNECT localhost:{port} HTTP/1.1\r\nHost: localhost\r\n\r\n",
        b"CONNECT [::1]:{port} HTTP/1.1\r\nHost: [::1]\r\n\r\n",
        b"GET http://127.0.0.1:{port}/x HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"GET http://192.168.1.29/api HTTP/1.1\r\nHost: 192.168.1.29\r\n\r\n",
        b"GET /relative HTTP/1.1\r\nHost: example.com\r\n\r\n",
    ],
)
def test_proxy_refuses_non_public_destinations(proxy_port, local_site, request_head):
    """Loopback, private and non-absolute targets get 403 and are not reached."""
    site_port, hits = local_site
    reply = _send(proxy_port, request_head.replace(b"{port}", str(site_port).encode()))
    assert reply.startswith(b"HTTP/1.1 403")
    assert hits == []


def test_proxy_tunnels_connect_to_validated_public_address(
    monkeypatch, proxy_port, local_site
):
    """CONNECT goes to the address the policy validated, then relays bytes."""
    site_port, hits = local_site
    resolved: list[str] = []

    def _resolve(host, port):
        resolved.append(host)
        return ("127.0.0.1",)  # stands in for a public address

    monkeypatch.setattr(browser_proxy, "_resolve_public_addresses", _resolve)
    reply = _send(
        proxy_port,
        f"CONNECT public.example:{site_port} HTTP/1.1\r\n\r\n".encode()
        + b"GET /tunnel HTTP/1.1\r\nHost: public.example\r\nConnection: close\r\n\r\n",
    )
    assert reply.startswith(b"HTTP/1.1 200 Connection Established")
    assert b"public-ok" in reply
    assert resolved == ["public.example"] and hits == ["/tunnel"]


def test_proxy_forwards_plain_http_with_origin_form(
    monkeypatch, proxy_port, local_site
):
    """Absolute-URI requests are sent upstream in origin form, one per conn."""
    site_port, hits = local_site
    monkeypatch.setattr(
        browser_proxy, "_resolve_public_addresses", lambda h, p: ("127.0.0.1",)
    )
    reply = _send(
        proxy_port,
        f"GET http://public.example:{site_port}/page?a=1 HTTP/1.1\r\n"
        "Host: public.example\r\nProxy-Connection: keep-alive\r\n\r\n".encode(),
    )
    assert b"public-ok" in reply
    assert hits == ["/page?a=1"]


def test_proxy_url_is_a_single_loopback_listener():
    """One process-wide proxy, bound to loopback only."""
    first = browser_proxy.proxy_server_url()
    assert first.startswith("http://127.0.0.1:")
    assert browser_proxy.proxy_server_url() == first
