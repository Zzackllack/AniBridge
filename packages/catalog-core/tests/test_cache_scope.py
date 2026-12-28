"""Private cache migrations and revision floors stay crash- and churn-safe."""

import asyncio
import sqlite3

import httpx
import pytest

from catalog_core import query_client
from catalog_core.identity import title_id
from catalog_core.protocol import Request, Response, Title, request_digest
from catalog_core.query_client import Cache


def legacy_scoped_cache(path):
    """A cache file from before per-provider scope existed."""
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE entry(key TEXT PRIMARY KEY,body BLOB NOT NULL,fetched REAL NOT NULL,used REAL NOT NULL)"
    )
    db.execute("INSERT INTO entry VALUES('old',?,0,0)", (b"{}",))
    db.commit()
    db.close()


def test_pre_scope_upgrade_serializes_with_another_process(tmp_path, monkeypatch):
    path = tmp_path / "cache.sqlite"
    legacy_scoped_cache(path)
    other = sqlite3.connect(path, timeout=0.05)
    attempts = []
    real_connect = sqlite3.connect

    class Cursor:
        """Trigger the other process once the stale schema read is complete."""

        def __init__(self, cursor):
            self.cursor = cursor

        def fetchall(self):
            rows = self.cursor.fetchall()
            try:
                other.execute(
                    "ALTER TABLE entry ADD COLUMN scope TEXT NOT NULL DEFAULT ''"
                )
                other.execute("DELETE FROM entry")
                other.commit()
            except sqlite3.OperationalError as exc:
                attempts.append(str(exc))
            else:
                attempts.append("migrated")
            return rows

        def __getattr__(self, name):
            return getattr(self.cursor, name)

    def racing_connection():
        class Racing(sqlite3.Connection):
            def execute(self, sql, *args):
                cursor = super().execute(sql, *args)
                if sql.startswith("PRAGMA table_info(entry)") and not attempts:
                    return Cursor(cursor)
                return cursor

        return Racing

    def connect(*args, **kwargs):
        kwargs["factory"] = racing_connection()
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(query_client.sqlite3, "connect", connect)
    try:
        cache = Cache(path)
    finally:
        other.close()
    # The migration held the write lock while it decided, so the other process
    # could not add the column behind its back. Without that lock the loser
    # observes a pre-scope snapshot and dies on "duplicate column name".
    assert attempts and "locked" in attempts[0]
    assert cache.get("old", 1) is None


def test_active_revision_floor_survives_scope_churn(tmp_path):
    cache = Cache(tmp_path / "cache.sqlite")
    for index in range(128):
        cache.accept(f"scope-{index}", 1)
    assert cache.floor("scope-0") == 1  # Actively read again.
    cache.accept("scope-new", 1)
    assert cache.floor("scope-0") == 1
    assert cache.floor("scope-1") == 0
    assert cache.floor("scope-new") == 1


def test_existing_revision_floors_survive_the_used_column_migration(tmp_path):
    path = tmp_path / "cache.sqlite"
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE revision_floor(scope TEXT PRIMARY KEY,revision INTEGER NOT NULL)"
    )
    db.execute("INSERT INTO revision_floor VALUES('scope',42)")
    db.commit()
    db.close()
    cache = Cache(path)
    assert cache.floor("scope") == 42
    cache.accept("scope", 43)
    assert cache.floor("scope") == 43
    with pytest.raises(ValueError, match="regressed"):
        cache.accept("scope", 42)


def test_revision_floor_sqlite_failure_becomes_unavailable(tmp_path, monkeypatch):
    cache = Cache(tmp_path / "cache.sqlite")
    request = Request(operation="titles", params={"t": "search", "q": "Example"})
    response = Response(
        query_digest=request_digest(request),
        source_id="source",
        provider=request.provider,
        revision=1,
        snapshot_digest="0" * 64,
        listing_checked_at=1,
        total=0,
        offset=0,
        mapping="unresolved",
        rows=[],
    )
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, json=response.model_dump())
    )

    def fail(_scope, _legacy_scope=None):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(cache, "floor", fail)

    async def fetch():
        client = query_client.Client(
            "https://catalog.example", "source", "token", cache, transport=transport
        )
        try:
            with pytest.raises(
                query_client.Unavailable, match="revision_state_unavailable"
            ):
                await client.fetch(request)
        finally:
            await client.close()

    asyncio.run(fetch())


def test_concurrent_accept_cannot_pass_a_newer_floor(tmp_path, monkeypatch):
    path = tmp_path / "cache.sqlite"
    cache = Cache(path)
    cache.accept("scope", 1)

    class Racing(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO revision_floor"):
                with sqlite3.connect(path) as newer:
                    newer.execute(
                        "UPDATE revision_floor SET revision=3 WHERE scope='scope'"
                    )
            return super().execute(sql, *args)

    monkeypatch.setattr(cache, "connect", lambda: sqlite3.connect(path, factory=Racing))
    with pytest.raises(ValueError, match="response revision regressed"):
        cache.accept("scope", 2)
    assert cache.floor("scope") == 3


def test_floor_read_includes_a_concurrent_advance_before_recency_update(
    tmp_path, monkeypatch
):
    path = tmp_path / "cache.sqlite"
    cache = Cache(path)
    cache.accept("scope", 1)
    cache.accept("legacy", 2)

    class Racing(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith("UPDATE revision_floor SET used="):
                with sqlite3.connect(path) as newer:
                    newer.execute(
                        "UPDATE revision_floor SET revision=3 WHERE scope='scope'"
                    )
            return super().execute(sql, *args)

    monkeypatch.setattr(cache, "connect", lambda: sqlite3.connect(path, factory=Racing))
    assert cache.floor("scope") == 3
    cache.accept("legacy", 4)
    assert cache.floor("scope", "legacy") == 4


def test_cached_hit_cannot_regress_while_waiter_resumes(tmp_path, monkeypatch):
    cache = Cache(tmp_path / "cache.sqlite")
    request = Request(operation="titles", params={"t": "search", "q": "Example"})
    other = Request(operation="titles", params={"t": "search", "q": "Other"})

    async def handler(http_request):
        second = b"Other" in http_request.content
        current = other if second else request
        return httpx.Response(
            200,
            json=Response(
                query_digest=request_digest(current),
                source_id="source",
                provider=current.provider,
                revision=2 if second else 1,
                snapshot_digest="0" * 64,
                listing_checked_at=1,
                total=0,
                offset=0,
                mapping="unresolved",
                rows=[],
            ).model_dump(),
        )

    async def exercise():
        client = query_client.Client(
            "https://catalog.example",
            "source",
            "token",
            cache,
            transport=httpx.MockTransport(handler),
        )
        try:
            assert (await client.fetch(request, now=1)).state == "miss"
            original_fetch = client._fetch

            async def fetch_with_advance(current, *, now):
                result = await original_fetch(current, now=now)
                if current == request:
                    assert result.state == "hit"
                    assert (await client.fetch(other, now=now)).response.revision == 2
                return result

            monkeypatch.setattr(client, "_fetch", fetch_with_advance)
            with pytest.raises(
                query_client.Unavailable, match="cached_revision_regressed"
            ):
                await client.fetch(request, now=2)
            assert client.hits == 0
        finally:
            await client.close()

    asyncio.run(exercise())


def test_stale_page_cannot_fall_behind_another_inflight_query(tmp_path):
    cache = Cache(tmp_path / "cache.sqlite")
    first = Request(operation="titles", params={"t": "search", "q": "Example"})
    second = Request(operation="titles", params={"t": "search", "q": "Other"})
    anchor = "/anime/stream/example"
    title = Title(
        title_id=title_id(first.provider, anchor),
        identity_anchor=anchor,
        slug="example",
        display_title="Example",
        search_key="example",
        media_type="series",
        year=None,
        path=anchor,
        observed_at=1,
        detail_status="complete",
    )

    def response(request, revision, titles):
        return httpx.Response(
            200,
            json=Response(
                query_digest=request_digest(request),
                source_id="source",
                provider=request.provider,
                revision=revision,
                snapshot_digest=str(revision) * 64,
                listing_checked_at=1,
                total=len(titles),
                offset=0,
                mapping="resolved",
                rows=[],
                titles=titles,
            ).model_dump(),
        )

    async def exercise():
        outage_started = asyncio.Event()
        newer_accepted = asyncio.Event()
        attempts = 0

        async def handler(http_request):
            nonlocal attempts
            if b"Other" in http_request.content:
                return response(second, 2, [])
            attempts += 1
            if attempts == 1:
                return response(first, 1, [title])
            if attempts == 2:
                outage_started.set()
                await newer_accepted.wait()
            return httpx.Response(503)

        client = query_client.Client(
            "https://catalog.example",
            "source",
            "token",
            cache,
            transport=httpx.MockTransport(handler),
        )
        try:
            assert (await client.fetch(first, now=1)).state == "miss"

            async def fail():
                with pytest.raises(query_client.Unavailable, match="http_503"):
                    await client.fetch(first, now=100)

            async with asyncio.TaskGroup() as pending:
                pending.create_task(fail())
                await asyncio.wait_for(outage_started.wait(), timeout=3)
                assert (await client.fetch(second, now=100)).response.revision == 2
                newer_accepted.set()
            assert client.stale_hits == 0
        finally:
            await client.close()

    asyncio.run(exercise())


def test_compressed_bad_request_is_not_read(tmp_path):
    class Unreadable(httpx.AsyncByteStream):
        async def __aiter__(self):
            pytest.fail("compressed error body was read")
            yield b""

    async def handler(_):
        return httpx.Response(
            400, headers={"content-encoding": "gzip"}, stream=Unreadable()
        )

    async def exercise():
        client = query_client.Client(
            "https://catalog.example",
            "source",
            "token",
            Cache(tmp_path / "cache.sqlite"),
            transport=httpx.MockTransport(handler),
        )
        try:
            request = Request(
                operation="titles", params={"t": "search", "q": "Example"}
            )
            with pytest.raises(query_client.Unavailable, match="http_400"):
                await client.fetch(request)
        finally:
            await client.close()

    asyncio.run(exercise())


def test_late_publication_refreshes_negatives_without_trusting_the_queue(tmp_path):
    from catalog_core.demand_channel import announce

    request = Request(operation="titles", params={"t": "tvsearch", "q": "Example"})
    revision = 1

    def serve(_):
        response = Response(
            query_digest=request_digest(request),
            source_id="source",
            provider=request.provider,
            revision=revision,
            snapshot_digest="0" * 64,
            listing_checked_at=1,
            total=0,
            offset=0,
            mapping="unresolved",
            rows=[],
        )
        return httpx.Response(200, json=response.model_dump())

    async def scenario():
        nonlocal revision
        client = query_client.Client(
            "https://catalog.example",
            "source",
            "token",
            Cache(tmp_path / "cache.sqlite"),
            demand_dir=tmp_path,
            transport=httpx.MockTransport(serve),
        )
        try:
            assert (await client.fetch(request)).response.revision == 1
            assert (await client.fetch(request)).state == "hit"
            revision = 2
            announce(tmp_path, "s.to", 99)
            assert (await client.fetch(request)).state == "hit"
            announce(tmp_path, request.provider, 2)
            assert (await client.fetch(request)).response.revision == 2
            assert (await client.fetch(request)).state == "hit"
            announce(tmp_path, request.provider, 999)
            assert (await client.fetch(request)).response.revision == 2
            assert client.revision_floor(request.provider) == 2
            assert client.requests == 3
        finally:
            await client.close()

    asyncio.run(scenario())
