"""All-provider production discovery, long titles and correction supersets."""

import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from app.catalog.query_providers import ProviderSearch
from catalog_core import fixtures, identity, schema
from catalog_core.compact import Writer
from catalog_core.query_client import Unavailable
from test_query_local import NOW, insert_override, publish_fixture, setup


@pytest.mark.parametrize("schema_version", [1, 2])
def test_long_series_target_and_correction_before_pagination(tmp_path, schema_version):
    client, search, database, root = setup(tmp_path)
    with closing(sqlite3.connect(root / "fixture.sqlite")) as db, db:
        tid = db.execute("SELECT title_id FROM title").fetchone()[0]
        mid = db.execute("SELECT mapping_id FROM canonical_title").fetchone()[0]
        for n in range(1, 601):
            path = f"/anime/stream/example/staffel-2/episode-{n}"
            eid = identity.entity_id("aniworld.to", path)
            db.execute(
                "INSERT INTO entity VALUES(?,?,?,?,?,?,?,?,?)",
                (eid, tid, path, "episode", 2, n, f"Distinct {n}", path, NOW),
            )
            db.execute(
                "INSERT INTO canonical_episode VALUES(?,?,?,?,?,?,?)",
                (
                    mid,
                    eid,
                    (n - 1) // 100 + 1,
                    (n - 1) % 100 + 1,
                    None,
                    "reviewed",
                    NOW,
                ),
            )
            for language in identity.LANGUAGES:
                db.execute(
                    "INSERT INTO release VALUES(?,?,?,?,?)",
                    (
                        identity.release_id("aniworld.to", eid, language),
                        eid,
                        language,
                        NOW,
                        NOW,
                    ),
                )
    metadata = json.loads((root / "current.json").read_text())
    publish_fixture(root, metadata)
    insert_override(database, root, "episode", ("123", 5, 101))
    if schema_version == 2:
        compact = root / "compact.sqlite"
        with (
            closing(schema.connect(root / "fixture.sqlite")) as source,
            closing(schema.create(compact, version=2)) as target,
            target,
        ):
            writer = Writer(target, 2)
            for table in (
                "catalog",
                "title",
                "alias",
                "entity",
                "release",
                "canonical_title",
                "canonical_episode",
                "identity_alias",
            ):
                for row in source.execute(f"SELECT * FROM {table}"):
                    values = list(row)
                    if table == "catalog":
                        values[2] = 2
                    writer.insert(table, tuple(values))
        metadata["catalog_schema_version"] = 2
        publish_fixture(root, metadata, "compact.sqlite")

    async def run():
        rows, total, _ = await search.search(
            {"t": "tvsearch", "tvdbid": "123", "season": "5", "ep": "101"}, now=NOW
        )
        assert total == 4 and len(rows) == 4
        assert client.requests == 3
        assert all((r["native_season"], r["native_episode"]) == (1, 2) for r in rows)
        rows, total, _ = await search.search(
            {"t": "tvsearch", "tvdbid": "123", "season": "5", "offset": "100"},
            now=NOW,
            languages={"aniworld.to": {"de-dub", "en-sub"}},
        )
        assert total == 202 and len(rows) == 100
        _, old_total, _ = await search.search(
            {"t": "tvsearch", "tvdbid": "123", "season": "0"}, now=NOW
        )
        assert old_total == 0
        with pytest.raises(ValueError, match="query_too_broad"):
            await search.search({"t": "search", "q": "Example"}, now=NOW)
        await client.close()

    asyncio.run(run())


def test_provider_discovery_movie_identity_and_independent_outage(tmp_path):
    client, _, database, root = setup(tmp_path)
    for provider, movie in (("s.to", False), ("megakino", True)):
        _, metadata, _, _ = fixtures.build(
            root / provider,
            provider=provider,
            movie=movie,
            now=NOW,
            revision=7 if movie else 2,
        )
        publish_fixture(root / provider, metadata)
    search = ProviderSearch(
        client, database, tmp_path, ("aniworld.to", "s.to", "megakino")
    )

    async def run():
        rows, total, _ = await search.search(
            {"t": "tvsearch", "tvdbid": "123", "season": "0"}, now=NOW
        )
        assert total == 8 and {r["provider"] for r in rows} == {"aniworld.to", "s.to"}
        rows, total, _ = await search.search({"t": "movie", "tmdbid": "123"}, now=NOW)
        assert total == 4 and all(
            r["kind"] == "movie" and r["season"] is None and r["native_episode"] is None
            for r in rows
        )
        assert client.revision_floor("s.to") == 2 and client.revision_floor() == 1
        client.cache.clear()
        (root / "s.to" / "current.json").unlink()
        rows, total, headers = await search.search(
            {"t": "tvsearch", "tvdbid": "123", "season": "0"}, now=NOW
        )
        assert total == 4 and all(r["provider"] == "aniworld.to" for r in rows)
        assert headers["X-AniBridge-Catalog-Unavailable"] == "s.to"
        await client.close()

    asyncio.run(run())


def test_paged_merge_requests_the_full_window_from_every_provider():

    class FakeSearch:
        def __init__(self, provider, rows, total):
            self.provider, self.rows, self.total = provider, rows, total
            self.windows = []

        async def search(self, params, *, _window, **options):
            self.windows.append(_window)
            return list(self.rows), self.total, {}

    def row(provider, release, seen):
        return {
            "provider": provider,
            "release_id": release,
            "first_seen_at": seen,
            "mode": "download",
        }

    first = FakeSearch(
        "aniworld.to",
        [
            row("aniworld.to", "a2", 100),
            row("aniworld.to", "a1", 99),
            row("aniworld.to", "a0", 98),
            row("aniworld.to", "old", 1),
        ],
        10,
    )
    second = FakeSearch(
        "s.to",
        [
            row("s.to", "b2", 100),
            row("s.to", "b1", 99),
            row("s.to", "b0", 98),
            row("s.to", "old", 1),
        ],
        20,
    )
    search = object.__new__(ProviderSearch)
    search.searches = [first, second]
    search.active = 0

    async def run():
        rows, total, headers = await search.search(
            {"t": "search", "q": "Example", "offset": "2", "limit": "2"}, now=NOW
        )
        assert rows == [
            row("aniworld.to", "a1", 99),
            row("s.to", "b1", 99),
        ]
        assert len(rows) == 2
        assert total == 30 and headers == {}
        assert first.windows == second.windows == [4]

    asyncio.run(run())


def test_empty_sibling_does_not_hide_provider_outage(tmp_path):
    client, _, database, root = setup(tmp_path)
    search = ProviderSearch(client, database, tmp_path, ("aniworld.to", "s.to"))

    async def run():
        with pytest.raises(Unavailable, match="catalog_unavailable"):
            await search.search({"t": "tvsearch", "q": "Absent ordinary show"}, now=NOW)
        await client.close()

    asyncio.run(run())


def test_recent_uses_local_categories_with_worker_defaults(tmp_path):
    client, _, database, root = setup(tmp_path)
    movie_root = root / "megakino"
    _, metadata, _, _ = fixtures.build(
        movie_root, provider="megakino", movie=True, now=NOW
    )
    publish_fixture(movie_root, metadata)
    search = ProviderSearch(client, database, tmp_path, ("aniworld.to", "megakino"))

    async def run():
        try:
            rows, total, _ = await search.search(
                {"t": "search", "cat": "5090,2090", "offset": "1", "limit": "6"},
                now=NOW,
                anime_category=5090,
                movie_category=2090,
            )
            assert len(rows) == 6 and total == 8
            assert {row["category"] for row in rows} == {5090, 2090}
        finally:
            await client.close()

    asyncio.run(run())


def test_provider_deadline_preserves_healthy_sibling_but_never_an_empty_page():
    async def run():
        healthy_started = asyncio.Event()

        class SlowSearch:
            provider = "aniworld.to"

            async def search(self, params, **options):
                await asyncio.wait_for(healthy_started.wait(), timeout=0.1)
                raise TimeoutError

        class HealthySearch:
            provider = "s.to"

            async def search(self, params, **options):
                healthy_started.set()
                return (
                    [
                        {
                            "release_id": "healthy",
                            "first_seen_at": 10,
                            "mode": "download",
                        }
                    ],
                    1,
                    {},
                )

        search = object.__new__(ProviderSearch)
        search.searches = [SlowSearch(), HealthySearch()]
        search.active = 0
        rows, total, headers = await search.search({"t": "search"}, now=NOW)
        assert healthy_started.is_set()
        assert rows[0]["release_id"] == "healthy" and total == 1
        assert headers["X-AniBridge-Catalog-Partial"] == "true"
        assert headers["X-AniBridge-Catalog-Unavailable"] == "aniworld.to"
        with pytest.raises(Unavailable, match="catalog_unavailable"):
            await search.search({"t": "search", "offset": "1"}, now=NOW)

    asyncio.run(run())


def test_single_relevant_provider_keeps_the_requested_offset():
    class AnimeSearch:
        provider = "aniworld.to"

        async def search(self, params, *, _window=None, **options):
            assert _window is None and params["offset"] == "10000"
            return [], 0, {}

    class FilmoSearch:
        provider = "filmo.to"

        async def search(self, params, **options):
            pytest.fail("Filmo only serves movies")

    search = object.__new__(ProviderSearch)
    search.searches = [AnimeSearch(), FilmoSearch()]
    search.active = 0

    assert asyncio.run(
        search.search({"t": "tvsearch", "offset": "10000"}, now=NOW)
    ) == ([], 0, {})


def test_assignment_limit_only_withholds_the_affected_provider(tmp_path, monkeypatch):
    from catalog_worker import query_reader

    client, single, database, root = setup(tmp_path)
    insert_override(database, root, "episode", ("123", 0, 2))
    _, metadata, _, _ = fixtures.build(root / "s.to", provider="s.to", now=NOW)
    publish_fixture(root / "s.to", metadata)
    # Force the worker's real overflow response with a small publication.
    monkeypatch.setattr(query_reader, "EPISODE_ASSIGNMENT_LIMIT", 0)
    search = ProviderSearch(client, database, tmp_path, ("aniworld.to", "s.to"))

    async def run():
        try:
            rows, total, headers = await search.search({"t": "tvsearch"}, now=NOW)
            assert total == len(rows) == 4
            assert {row["provider"] for row in rows} == {"s.to"}
            assert headers["X-AniBridge-Catalog-Partial"] == "true"
            assert headers["X-AniBridge-Catalog-Unavailable"] == "aniworld.to"
            with pytest.raises(Unavailable, match="assignment_limit"):
                await single.search({"t": "tvsearch"}, now=NOW)
        finally:
            await client.close()

    asyncio.run(run())


def test_only_additional_correction_lookups_count_towards_the_limit(tmp_path):
    from catalog_core import query

    client, search, _, _ = setup(tmp_path)
    corrections = [
        {"target": {"namespace": "tvdb", "external_id": str(value)}}
        for value in range(123, 132)
    ]

    async def run():
        try:
            recent = query.parse({"t": "tvsearch"})
            with pytest.raises(Unavailable, match="assignment_limit"):
                await search.assignment_titles(recent, corrections, [])
            assert client.requests == 0
            targeted = query.parse({"t": "tvsearch", "tvdbid": "123"})
            assert len(await search.assignment_titles(targeted, corrections, [])) == 8
            assert client.requests == 8
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("overflow", ["target_count", "title_response"])
def test_rss_correction_limits_preserve_sibling_items(tmp_path, monkeypatch, overflow):
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from catalog_core.query_client import QueryTooBroad
    from app.catalog import query_local
    from app.catalog.http import router

    client, _, database, root = setup(tmp_path)
    insert_override(database, root, "title", ("999", None, None))
    _, metadata, _, _ = fixtures.build(root / "s.to", provider="s.to", now=NOW)
    publish_fixture(root / "s.to", metadata)
    if overflow == "target_count":
        monkeypatch.setattr(query_local, "_MAX_ASSIGNMENT_LOOKUPS", 0)
    else:
        fetch = client.fetch

        async def limited(request):
            if request.operation == "titles":
                raise QueryTooBroad("query_too_broad")
            return await fetch(request)

        monkeypatch.setattr(client, "fetch", limited)
    app = FastAPI()
    app.include_router(router)
    app.state.catalog = SimpleNamespace(
        search=ProviderSearch(client, database, tmp_path, ("aniworld.to", "s.to"))
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as http:
            path = "/torznab/api?t=tvsearch"
            result = await http.get(path)
            assert result.status_code == 200 and b"<item>" in result.content
            assert result.headers["X-AniBridge-Catalog-Partial"] == "true"
            assert result.headers["X-AniBridge-Catalog-Unavailable"] == "aniworld.to"
            assert (await http.get(path + "&offset=99")).status_code == 503
            assert (await http.get(path + "&cat=5070")).status_code == 503
            # A broad search from the user remains a caller error.
            if overflow == "title_response":
                assert (await http.get(path + "&q=Example")).status_code == 400
        await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("match_count", [200, 201])
def test_conflicting_title_is_evidence_not_a_native_candidate(tmp_path, match_count):
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from app.catalog.http import router

    client, _, database, root = setup(tmp_path)
    insert_override(database, root, "title", ("999", None, None))
    # The fixture already contains one matching Example series.
    with closing(sqlite3.connect(root / "fixture.sqlite")) as db, db:
        for index in range(match_count):
            name = f"Example {index}" if index else "Unrelated"
            slug = f"other-{index}"
            path = f"/anime/stream/{slug}"
            tid = identity.title_id("aniworld.to", path)
            db.execute(
                "INSERT INTO title VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    tid,
                    path,
                    slug,
                    name,
                    name.lower(),
                    "series",
                    2000,
                    path,
                    NOW,
                    "complete",
                ),
            )
            if not index:
                mid = identity.mapping_id("aniworld.to", tid, "tvdb", "999")
                db.execute(
                    "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
                    (mid, tid, "tvdb", "999", "synthetic-v1", "reviewed", NOW),
                )
    publish_fixture(root, json.loads((root / "current.json").read_text()))
    _, metadata, _, _ = fixtures.build(root / "s.to", provider="s.to", now=NOW)
    publish_fixture(root / "s.to", metadata)
    app = FastAPI()
    app.include_router(router)
    app.state.catalog = SimpleNamespace(
        search=ProviderSearch(client, database, tmp_path, ("aniworld.to", "s.to"))
    )

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as http:
            result = await http.get("/torznab/api?t=tvsearch&q=Example")
            if match_count == 201:
                assert result.status_code == 400
            else:
                assert result.status_code == 200
                assert "X-AniBridge-Catalog-Partial" not in result.headers
                assert b' name="tvdbid" value="123"' in result.content
                assert b' name="tvdbid" value="999"' not in result.content
        await client.close()

    asyncio.run(run())
