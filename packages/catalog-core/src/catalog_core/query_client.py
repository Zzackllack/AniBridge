"""Finite user-local request cache; outage coverage is limited to prior pages."""

import asyncio
import hashlib
import sqlite3
import time
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from catalog_core.json_codec import dumps, loads

from .demand_channel import hint
from .protocol import MAX_RESPONSE, Request, Response


class Unavailable(Exception):
    """An uncached request failed; never translate this to an empty result."""


class QueryTooBroad(ValueError):
    """A validated service limit is a caller error, not an outage."""


@dataclass(frozen=True)
class Result:
    response: Response
    state: str
    age_s: float
    error: str | None = None


class Cache:
    def __init__(
        self, filename: Path, *, entries: int = 128, payload_bytes: int = 2 * 1024**2
    ) -> None:
        if not 1 <= entries <= 128 or not 1 <= payload_bytes <= 2 * 1024**2:
            raise ValueError("cache limits outside pilot bounds")
        self.filename, self.entries, self.payload_bytes = (
            filename,
            entries,
            payload_bytes,
        )
        with closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            # Two processes may start on the same pre-scope cache file. A
            # deferred check-then-ALTER lets both observe the missing column,
            # and the loser then starts with "duplicate column name". Take the
            # write lock before inspecting the schema and migrate inside it.
            db.execute("BEGIN IMMEDIATE")
            try:
                self._migrate(db)
                db.commit()
            except BaseException:
                db.rollback()
                raise
        filename.chmod(0o600)

    @staticmethod
    def _migrate(db: sqlite3.Connection) -> None:
        db.execute(
            "CREATE TABLE IF NOT EXISTS entry(key TEXT PRIMARY KEY,body BLOB NOT NULL,fetched REAL NOT NULL,used REAL NOT NULL,scope TEXT NOT NULL DEFAULT '')"
        )
        columns = {row[1] for row in db.execute("PRAGMA table_info(entry)").fetchall()}
        if "scope" not in columns:
            # Pre-scope caches cannot be invalidated per provider. They are
            # local and disposable, so flush them once while adding the column.
            db.execute("ALTER TABLE entry ADD COLUMN scope TEXT NOT NULL DEFAULT ''")
            db.execute("DELETE FROM entry")
        db.execute("CREATE INDEX IF NOT EXISTS entry_scope ON entry(scope)")
        db.execute(
            "CREATE TABLE IF NOT EXISTS revision_floor(scope TEXT PRIMARY KEY,revision INTEGER NOT NULL,used REAL NOT NULL DEFAULT 0)"
        )
        floor_columns = {
            row[1] for row in db.execute("PRAGMA table_info(revision_floor)").fetchall()
        }
        if "used" not in floor_columns:
            # Existing floors stay authoritative; they only sort as least
            # recently used until their scope accepts another revision.
            db.execute(
                "ALTER TABLE revision_floor ADD COLUMN used REAL NOT NULL DEFAULT 0"
            )

    def connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.filename, timeout=0.2)
        if db.execute("PRAGMA page_size").fetchone()[0] != 4096:
            db.close()
            raise ValueError("cache requires 4-KiB pages")
        db.execute("PRAGMA max_page_count=4096")  # 16 MiB at default 4-KiB pages.
        return db

    def get(self, key: str, now: float) -> tuple[bytes, float] | None:
        db = self.connect()
        try:
            with db:
                row = db.execute(
                    "SELECT body,fetched FROM entry WHERE key=?", (key,)
                ).fetchone()
                if row:
                    db.execute("UPDATE entry SET used=? WHERE key=?", (now, key))
                return row
        finally:
            db.close()

    def put(self, key: str, body: bytes, now: float, scope: str = "") -> None:
        if len(body) > self.payload_bytes:
            return
        if type(scope) is not str or len(scope) > 128:
            raise ValueError("invalid cache scope")
        db = self.connect()
        try:
            with db:
                db.execute("DELETE FROM entry WHERE key=?", (key,))
                while True:
                    count, size = db.execute(
                        "SELECT count(*),coalesce(sum(length(body)),0) FROM entry"
                    ).fetchone()
                    if count < self.entries and size + len(body) <= self.payload_bytes:
                        break
                    db.execute(
                        "DELETE FROM entry WHERE key=(SELECT key FROM entry ORDER BY used,key LIMIT 1)"
                    )
                db.execute(
                    "INSERT INTO entry VALUES(?,?,?,?,?)",
                    (key, body, now, now, scope),
                )
        finally:
            db.close()

    def clear(self) -> None:
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM entry")

    def clear_scope(self, scope: str) -> None:
        """Drop only one provider/context, leaving sibling provider pages cached."""
        if type(scope) is not str or not scope or len(scope) > 128:
            raise ValueError("invalid cache scope")
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM entry WHERE scope=?", (scope,))

    def floor(self, scope: str, legacy_scope: str | None = None) -> int:
        with closing(self.connect()) as db, db:
            # Read both scopes at the same write boundary as the recency
            # refresh, so another process cannot advance between the two.
            rows = db.execute(
                "UPDATE revision_floor SET used=? WHERE scope IN (?,?) RETURNING revision",
                (time.time(), scope, legacy_scope),
            )
            return max((row[0] for row in rows), default=0)

    def accept(self, scope: str, revision: int) -> None:
        with closing(self.connect()) as db, db:
            # Compare at the write boundary so another process cannot advance
            # the floor between a preceding SELECT and this acceptance.
            updated = db.execute(
                "INSERT INTO revision_floor(scope,revision,used) VALUES(?,?,?) "
                "ON CONFLICT(scope) DO UPDATE SET revision=excluded.revision,used=excluded.used "
                "WHERE excluded.revision>=revision_floor.revision",
                (scope, revision, time.time()),
            )
            if not updated.rowcount:
                raise ValueError("response revision regressed")
            # Source/auth switches cannot grow private cache state indefinitely.
            # Keep the most recently accepted scopes: pruning by insertion rowid
            # would evict a long-lived active provider and silently reset its
            # regression floor to zero.
            db.execute(
                "DELETE FROM revision_floor WHERE scope NOT IN "
                "(SELECT scope FROM revision_floor ORDER BY used DESC,rowid DESC LIMIT 128)"
            )


class Client:
    def __init__(
        self,
        origin: str,
        source_id: str,
        token: str,
        cache: Cache,
        *,
        demand_dir: Path | None = None,
        ttl_s: float = 60,
        stale_s: float = 86400,
        deadline_s: float = 3,
        transport: httpx.AsyncBaseTransport | None = None,
        allow_private_http: bool = False,
    ) -> None:
        url = urlsplit(origin)
        if url.scheme != "https" and not (
            url.scheme == "http"
            and (url.hostname in {"127.0.0.1", "localhost"} or allow_private_http)
        ):
            raise ValueError("HTTPS or explicit loopback required")
        if (
            not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or url.path not in ("", "/")
        ):
            raise ValueError("invalid metadata origin")
        self.origin, self.source_id, self.cache = origin.rstrip("/"), source_id, cache
        self.demand_dir = demand_dir
        self.ttl_s, self.stale_s, self.deadline_s = ttl_s, stale_s, deadline_s
        # Partition private cache/revision state by credential, not a password
        # verifier. The credential is sent only in the Authorization header.
        # CodeQL may still flag this: github/codeql#13637; triage that specific
        # alert rather than disabling the password-hashing rule.
        self.auth_context = hashlib.sha256(
            token.encode(), usedforsecurity=False
        ).hexdigest()
        self.revision_scope = hashlib.sha256(
            dumps([1, self.origin, self.source_id, self.auth_context, "aniworld.to"])
        ).hexdigest()
        self.legacy_scope = self.auth_context + self.origin + self.source_id
        self.http = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(deadline_s, connect=min(1, deadline_s)),
            trust_env=False,
            follow_redirects=False,
            headers={"Authorization": "Bearer " + token, "Accept-Encoding": "identity"},
            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8),
        )
        self.pending: dict[str, asyncio.Task[Result]] = {}
        self.waiters = 0
        self.requests = self.response_bytes = self.hits = self.stale_hits = 0

    async def close(self) -> None:
        for task in self.pending.values():
            task.cancel()
        await asyncio.gather(*self.pending.values(), return_exceptions=True)
        await self.http.aclose()

    def key(self, request: Request) -> str:
        return hashlib.sha256(
            dumps(
                [
                    1,
                    self.origin,
                    self.source_id,
                    self.auth_context,
                    request.model_dump(),
                ]
            )
        ).hexdigest()

    def scope(self, provider: str) -> str:
        return hashlib.sha256(
            dumps([1, self.origin, self.source_id, self.auth_context, provider])
        ).hexdigest()

    def invalidate(self, provider: str) -> None:
        """Drop cached pages for one provider after a revision/digest drift."""
        self.cache.clear_scope(self.scope(provider))

    def revision_floor(self, provider: str = "aniworld.to") -> int:
        # Retain the older private-pilot floor conservatively while using an
        # unambiguous context key for new writes/source configurations.
        return self.cache.floor(
            self.scope(provider),
            self.legacy_scope if provider == "aniworld.to" else None,
        )

    async def _fetch(self, request: Request, *, now: float | None = None) -> Result:
        now = time.time() if now is None else now
        key = self.key(request)
        try:
            cached = self.cache.get(key, now)
        except sqlite3.Error, ValueError:
            cached = None
        old = None
        age = 0.0
        if cached:
            try:
                old = Response.model_validate(loads(cached[0], MAX_RESPONSE))
                old.check_request(request, self.source_id)
                if old.revision < self.revision_floor(request.provider):
                    raise ValueError("cached revision regressed")
                age = now - cached[1]
                if 0 <= age < self.ttl_s and old.revision >= hint(
                    self.demand_dir, request.provider
                ):
                    return Result(old, "hit", age)
            except ValueError, TypeError, sqlite3.Error:
                old = None  # Corrupt cache cannot become an outage answer.
        error = "invalid_response"
        try:
            self.requests += 1
            async with asyncio.timeout(self.deadline_s):
                async with self.http.stream(
                    "POST",
                    self.origin + "/catalog/v1/query",
                    json=request.wire(),
                ) as response:
                    if response.status_code != 200:
                        if (
                            response.status_code == 400
                            and response.headers.get("content-encoding", "identity")
                            == "identity"
                        ):
                            error_body = bytearray()
                            async for chunk in response.aiter_bytes(chunk_size=256):
                                error_body.extend(chunk)
                                if len(error_body) > 256:
                                    break
                            too_broad = False
                            with suppress(ValueError):
                                too_broad = loads(bytes(error_body), 256) == {
                                    "error": "query_too_broad"
                                }
                            if too_broad:
                                raise QueryTooBroad("query_too_broad")
                        error = f"http_{response.status_code}"
                        raise Unavailable(error)
                    if (
                        response.headers.get("content-type", "").split(";")[0]
                        != "application/json"
                    ):
                        raise ValueError("response content type")
                    if (
                        response.headers.get("content-encoding", "identity")
                        != "identity"
                    ):
                        raise ValueError("compressed response unsupported")
                    body = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=16384):
                        self.response_bytes += len(chunk)
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE:
                            raise ValueError("response too large")
                result = Response.model_validate(loads(bytes(body), MAX_RESPONSE))
                result.check_request(request, self.source_id)
                scope = self.scope(request.provider)
                try:
                    if result.revision < self.revision_floor(request.provider):
                        raise ValueError("response revision regressed")
                    self.cache.accept(scope, result.revision)
                except sqlite3.Error as exc:
                    raise Unavailable("revision_state_unavailable") from exc
                try:
                    self.cache.put(key, bytes(body), now, scope)
                except sqlite3.Error:
                    return Result(result, "miss", 0, "cache_unavailable")
                return Result(result, "miss", 0)
        except QueryTooBroad:
            raise
        except (
            httpx.HTTPError,
            TimeoutError,
            Unavailable,
            ValueError,
            TypeError,
        ) as exc:
            if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
                error = "timeout"
            elif isinstance(exc, httpx.HTTPError):
                error = "transport"
            elif isinstance(exc, Unavailable):
                error = str(exc)
            # Empty results are useful only on a successful current fetch. Do
            # not mask an outage with a previously cached negative response.
            eligible = error in {"transport", "timeout", "http_503", "http_429"}
            if (
                eligible
                and old is not None
                and old.total > 0
                and 0 <= age <= self.stale_s
            ):
                return Result(old, "stale", age, error)
            raise Unavailable(error) from exc

    async def fetch(self, request: Request, *, now: float | None = None) -> Result:
        """Share one same-key miss; cancellation belongs to each waiter."""
        key = self.key(request)
        # Do not join a still-running request started before a local publication.
        if self.demand_dir is not None:
            key += f":{hint(self.demand_dir, request.provider)}"
        if self.waiters >= 64:
            raise Unavailable("client_busy")
        task = self.pending.get(key)
        if task is None:
            if len(self.pending) >= 8:
                raise Unavailable("client_busy")
            task = asyncio.create_task(self._fetch(request, now=now))
            self.pending[key] = task

            def settled(done: asyncio.Task[Result]) -> None:
                self.pending.pop(key, None)
                if not done.cancelled():
                    done.exception()  # A cancelled sole waiter must not leak an error log.

            task.add_done_callback(settled)
        self.waiters += 1
        try:
            result = await asyncio.shield(task)
            if result.state in {"hit", "stale"}:
                # Another key can advance the floor during a network outage
                # or while this waiter is suspended on its shared task.
                try:
                    floor = self.revision_floor(request.provider)
                except (sqlite3.Error, ValueError) as exc:
                    raise Unavailable("revision_state_unavailable") from exc
                if result.response.revision < floor:
                    raise Unavailable(result.error or "cached_revision_regressed")
                if result.state == "hit":
                    self.hits += 1
                else:
                    self.stale_hits += 1
            return result
        finally:
            self.waiters -= 1
