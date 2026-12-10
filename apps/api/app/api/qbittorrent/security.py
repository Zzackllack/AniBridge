"""Optional qBittorrent credentials and signed, expiring sessions."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict, deque
from urllib.parse import urlsplit

from fastapi import FastAPI
from starlette._utils import get_route_path
from starlette.datastructures import MutableHeaders
from starlette.middleware.sessions import SessionMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .login_body import bounded_receive

# Keep the released single-client budget. The additional global ceiling bounds
# distributed guessing without allowing one peer address to exhaust every
# other peer's admission. Both windows slide over one minute. This is per
# connection peer, not per X-Forwarded-For identity: behind a reverse proxy
# every client shares the proxy's budget unless the ASGI server itself rewrites
# scope["client"] from a trusted proxy list.
LOGIN_WINDOW_S = 60
LOGIN_PER_CLIENT = 60
LOGIN_GLOBAL = 600
LOGIN_CLIENTS = 1024


class QbitAuth:
    def __init__(
        self,
        username: str = "",
        password: str = "",
        secret: str = "",
        secure: bool = True,
    ) -> None:
        configured = bool(username or password or secret)
        if configured and not (
            1 <= len(username.encode()) <= 256
            and 16 <= len(password.encode()) <= 1024
            and 32 <= len(secret.encode()) <= 512
        ):
            raise ValueError(
                "Set QBIT_USERNAME, QBIT_PASSWORD (16+ bytes) and "
                "QBIT_SESSION_SECRET (32+ random bytes) together"
            )
        self.enabled, self.username, self.password, self.secure = (
            configured,
            username,
            password,
            secure,
        )
        # Derive once at startup, never per unauthenticated request. The random
        # secret salts the password; length framing binds the username without
        # ambiguous field boundaries. Rotation invalidates existing sessions.
        user = username.encode()
        salt = b"anibridge/qbit-sid/v1\0" + len(user).to_bytes(4, "big") + user
        self.signing_key = (
            hashlib.pbkdf2_hmac(
                "sha256", password.encode(), salt + secret.encode(), 600_000
            ).hex()
            if configured
            else ""
        )
        # Buckets are keyed by a process-local digest, never by a logged or
        # persistently stored address. LRU eviction bounds memory when clients
        # rotate addresses; the independent global window still caps abuse.
        self._client_salt = secrets.token_bytes(16)
        self.clients: OrderedDict[bytes, deque[float]] = OrderedDict()
        self.global_attempts: deque[float] = deque(maxlen=LOGIN_GLOBAL)

    def _client_key(self, client: str | None) -> bytes:
        return hashlib.blake2s(
            (client or "").encode("utf-8", errors="surrogatepass"),
            key=self._client_salt,
            digest_size=16,
        ).digest()

    @staticmethod
    def _retry_after(attempts: deque[float], now: float) -> int:
        return max(1, int(attempts[0] + LOGIN_WINDOW_S - now) + 1)

    def _bucket(self, key: bytes, now: float) -> deque[float]:
        bucket = self.clients.get(key)
        if bucket is None:
            bucket = deque(maxlen=LOGIN_PER_CLIENT)
            self.clients[key] = bucket
        else:
            self.clients.move_to_end(key)
        while bucket and bucket[0] <= now - LOGIN_WINDOW_S:
            bucket.popleft()
        return bucket

    def admit_login(self, client: str | None = None) -> int:
        now = time.monotonic()
        while self.global_attempts and self.global_attempts[0] <= now - LOGIN_WINDOW_S:
            self.global_attempts.popleft()
        if len(self.global_attempts) >= LOGIN_GLOBAL:
            return self._retry_after(self.global_attempts, now)

        key = self._client_key(client)
        bucket = self._bucket(key, now)
        if len(bucket) >= LOGIN_PER_CLIENT:
            # Per-peer fairness: only this connection address is limited, and
            # it cannot consume the shared ceiling. Forwarded headers are not
            # trusted here, so clients that all arrive through one proxy peer
            # intentionally share that peer's 60/min budget.
            return self._retry_after(bucket, now)

        # Reserve on the event loop, before reading forms or dispatching a sync
        # handler. Concurrent bad logins cannot all pass a post-failure counter.
        bucket.append(now)
        self.global_attempts.append(now)
        while len(self.clients) > LOGIN_CLIENTS:
            self.clients.popitem(last=False)
        return 0

    def credentials_match(self, username: str, password: str) -> bool:
        user_ok = hmac.compare_digest(username.encode(), self.username.encode())
        password_ok = hmac.compare_digest(password.encode(), self.password.encode())
        return user_ok & password_ok


class QbitAuthMiddleware:
    def __init__(self, app: ASGIApp, auth: QbitAuth) -> None:
        self.app, self.auth = app, auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = get_route_path(scope) if scope["type"] == "http" else ""
        if (
            scope["type"] == "http"
            and self.auth.enabled
            and (path == "/api/v2" or path.startswith("/api/v2/"))
        ):
            # Compatibility mode used a root-scoped unsigned SID=anibridge.
            # Browsers can send it beside the newer API-scoped signed cookie;
            # Starlette's cookie parser keeps only one duplicate SID.
            scope = _without_legacy_sid(scope)
            # Mounted apps retain the complete path. Scope cookies per request
            # so concurrent mounts cannot alter a shared middleware's path.
            sessions = SessionMiddleware(
                self.guard,
                self.auth.signing_key,
                session_cookie="SID",
                max_age=3600,
                path=scope.get("root_path", "").rstrip("/") + "/api/v2",
                same_site="strict",
                https_only=self.auth.secure,
            )
            await sessions(scope, receive, send)
        else:
            await self.app(scope, receive, send)

    async def guard(self, scope: Scope, receive: Receive, send: Send) -> None:
        connection = HTTPConnection(scope)
        login = get_route_path(scope) == "/api/v2/auth/login"
        origin = connection.headers.get("origin")
        if (
            scope["method"] not in ("GET", "HEAD")
            and origin is not None
            and not same_origin(connection, origin, self.auth.secure)
        ):
            response = PlainTextResponse(
                "Forbidden", status_code=403, headers={"Cache-Control": "no-store"}
            )
        elif login and (
            delay := self.auth.admit_login(
                connection.client.host if connection.client else None
            )
        ):
            response = PlainTextResponse(
                "Too many login attempts",
                status_code=429,
                headers={"Retry-After": str(delay), "Cache-Control": "no-store"},
            )
        elif not login and connection.session.get("authenticated") is not True:
            response = PlainTextResponse(
                "Forbidden", status_code=403, headers={"Cache-Control": "no-store"}
            )
        else:
            if login:
                bounded = await bounded_receive(scope, receive)
                if isinstance(bounded, Response):
                    await bounded(scope, receive, send)
                    return
                receive = bounded

            async def private_send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    MutableHeaders(scope=message)["Cache-Control"] = "no-store"
                await send(message)

            await self.app(scope, receive, private_send)
            return
        await response(scope, receive, send)


def _without_legacy_sid(scope: Scope) -> Scope:
    headers = []
    for name, value in scope["headers"]:
        if name.lower() != b"cookie":
            headers.append((name, value))
            continue
        cookies = [
            part.strip()
            for part in value.split(b";")
            if part.strip() != b"SID=anibridge"
        ]
        if cookies:
            headers.append((name, b"; ".join(cookies)))
    return {**scope, "headers": headers}


def install(app: FastAPI, auth: QbitAuth) -> None:
    app.state.qbit_auth = auth
    app.add_middleware(QbitAuthMiddleware, auth=auth)


def same_origin(connection: HTTPConnection, origin: str, secure: bool) -> bool:
    """Secure cookies declare HTTPS ingress even with an internal HTTP hop.

    The proxy must preserve Host. Never trust arbitrary forwarded headers here.
    """
    try:
        supplied = urlsplit(origin)
        expected = urlsplit(str(connection.url))
        scheme = "https" if secure else expected.scheme
        return (
            supplied.scheme == scheme
            and supplied.hostname == expected.hostname
            and (
                supplied.port
                if supplied.port is not None
                else (443 if supplied.scheme == "https" else 80)
            )
            == (
                expected.port
                if expected.port is not None
                else (443 if scheme == "https" else 80)
            )
            and not any(
                (
                    supplied.path,
                    supplied.query,
                    supplied.fragment,
                    supplied.username,
                    supplied.password,
                )
            )
        )
    except ValueError:
        return False
