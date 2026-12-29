"""Metadata API to local corrections/RSS and frozen durable acceptance."""

import asyncio
import json
import shutil
import sqlite3
import time
import xml.etree.ElementTree as ET
from uuid import uuid4

from contextlib import closing
import httpx
import pytest
from catalog_core import artifact, fixtures, identity, magnet, schema
from catalog_core.query_client import Cache, Client, Unavailable

from app.catalog import operator
from app.catalog.config import Config
from app.catalog.jobs import Jobs
from app.catalog.overrides import fingerprint
from app.catalog.query_local import Search
from app.catalog.search import rss
from app.catalog.state_schema import STATEMENTS

# The collector package is an explicit API test dependency (see pyproject).
from catalog_worker.query_server import create_app

TOKEN = "disposable-query-fixture-token"
NOW = int(time.time())


def publish_fixture(root, metadata, source="fixture.sqlite"):
    """Publish test bytes with the same immutable name as the worker."""
    digest = artifact.sha256(root / source)
    metadata["database"] = f"read-{digest}.sqlite"
    metadata["artifact"]["sqlite_sha256"] = digest
    shutil.copyfile(root / source, root / metadata["database"])
    (root / "current.json").write_text(json.dumps(metadata))


def setup(tmp_path):
    root = tmp_path / "read"
    _, metadata, _, _ = fixtures.build(root, now=NOW)
    publish_fixture(root, metadata)
    database = tmp_path / "private.sqlite"
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "CREATE TABLE job(id TEXT PRIMARY KEY,status TEXT,progress REAL,downloaded_bytes INTEGER,total_bytes INTEGER,speed REAL,eta INTEGER,message TEXT,result_path TEXT,source_site TEXT,created_at TEXT,updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE clienttask(hash TEXT PRIMARY KEY,name TEXT,slug TEXT,season INTEGER,episode INTEGER,language TEXT,site TEXT,job_id TEXT,save_path TEXT,category TEXT,added_on TEXT,completion_on TEXT,state TEXT)"
        )
        for statement in STATEMENTS:
            db.execute(statement)
    app = create_app(root, TOKEN, now=NOW)
    client = Client(
        "http://127.0.0.1",
        "synthetic",
        TOKEN,
        Cache(tmp_path / "cache"),
        transport=httpx.ASGITransport(app=app),
    )
    return client, Search(client, database, tmp_path), database, root


def insert_override(database, root, entity_kind, target):
    with closing(schema.connect(root / "fixture.sqlite")) as catalog:
        row = catalog.execute("SELECT * FROM entity").fetchone()
        body = {
            "provider": "aniworld.to",
            "entity_kind": entity_kind,
            "title_id": row["title_id"],
            "entity_id": row["entity_id"] if entity_kind == "episode" else None,
            "target": {
                "namespace": "tvdb",
                "external_id": target[0],
                "season": target[1],
                "episode": target[2],
            },
            "reason": "Reviewed fixture correspondence",
            "enabled": True,
        }
        body["fingerprint"] = fingerprint(catalog, body)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "INSERT INTO catalog_override VALUES(?,?,?,?,?,?,1,?,?)",
            (
                str(uuid4()),
                "aniworld.to",
                body["title_id"],
                body["entity_id"],
                "tvdb",
                json.dumps(body),
                NOW,
                NOW,
            ),
        )


def test_local_correction_discovers_new_id_before_season_filter(tmp_path):
    client, search, database, root = setup(tmp_path)
    insert_override(database, root, "title", ("999", None, None))
    insert_override(database, root, "episode", ("999", 3, 9))

    async def run():
        rows, total, _ = await search.search(
            {
                "t": "tvsearch",
                "tvdbid": "999",
                "season": "3",
                "ep": "9",
                "limit": "1",
                "offset": "1",
            },
            now=NOW,
        )
        assert total == 4 and len(rows) == 1
        assert (rows[0]["season"], rows[0]["episode"]) == (3, 9)
        assert (rows[0]["native_season"], rows[0]["native_episode"]) == (1, 2)
        # This fixture has two native pages: both must be fetched before the
        # local correction and final page slice. This is not a universal
        # request count for other catalog sizes or provider merges.
        assert client.requests == 2
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("DELETE FROM catalog_override")
        original, total, _ = await search.search(
            {"t": "tvsearch", "tvdbid": "123", "season": "0", "ep": "1"}, now=NOW
        )
        assert total == 4 and any(
            r["release_id"] == rows[0]["release_id"] for r in original
        )
        await client.close()

    asyncio.run(run())


def test_rss_language_and_frozen_grab_after_outage(tmp_path):
    client, search, database, _ = setup(tmp_path)

    async def run():
        rows, total, _ = await search.search(
            {"t": "tvsearch", "tvdbid": "123", "season": "0"},
            now=NOW,
            languages={"aniworld.to": {"de-dub", "en-sub"}},
        )
        assert total == 2 and {r["language"] for r in rows} == {"de-dub", "en-sub"}
        feed = rss(rows, total, 0, seeders=17, leechers=4)
        assert b"720p" not in feed and b"H264" not in feed
        payload = {key: rows[0][key] for key in magnet.PAYLOAD_FIELDS - {"canonical"}}
        payload["canonical"] = {
            key: rows[0][key]
            for key in ("namespace", "external_id", "season", "episode")
        }
        downloads = tmp_path / "downloads"
        downloads.mkdir()
        jobs = Jobs(database, downloads, {"aniworld.to"})
        job = jobs.admit(magnet.encode(payload, "Example"), NOW, paused=True)[0]
        frozen = jobs.get(job)["payload"]
        await client.close()
        jobs = Jobs(database, downloads, {"aniworld.to"})
        jobs.recover(NOW + 60, startup=True)
        assert jobs.get(job)["status"] == "paused"
        jobs.action(job, "resume", NOW + 61)
        claim = jobs.claim(NOW + 61)
        jobs.finish(job, claim["generation"], "challenge", NOW + 62)
        assert jobs.get(job)["status"] == "blocked"
        jobs.action(job, "retry", NOW + 123)
        assert jobs.get(job)["payload"] == frozen
        assert jobs.get(job)["status"] == "queued"

    asyncio.run(run())


def test_recent_mode_variant_pagination(tmp_path):
    client, search, _, _ = setup(tmp_path)

    async def run():
        rows, total, _ = await search.search(
            {"t": "search", "limit": "3", "offset": "1"},
            now=NOW,
            modes=("download", "strm"),
            languages={"aniworld.to": {"de-dub", "en-sub"}},
        )
        assert total == 4 and len(rows) == 3
        assert rows[0]["mode"] == "strm"
        # The provider total is global; the projected page is window-bounded.
        tiny_rows, tiny_total, _ = await search.search(
            {"t": "search", "limit": "1"},
            now=NOW,
            modes=("download", "strm"),
            languages={"aniworld.to": {"de-dub", "en-sub"}},
        )
        assert tiny_total == 4 and len(tiny_rows) == 1
        filtered_rows, filtered_total, _ = await search.search(
            {"t": "search", "cat": "2000"},
            now=NOW,
            modes=("download", "strm"),
        )
        assert filtered_rows == [] and filtered_total == 0
        await client.close()

    asyncio.run(run())


def test_provider_window_can_project_all_10100_recent_rows(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.catalog import query_local

    client, search, _, _ = setup(tmp_path)
    parsed = query_local.query.parse({"t": "search", "limit": "100", "offset": "10000"})
    # ProviderSearch requests this top-of-catalog window for global merging.
    parsed = query_local.replace(parsed, offset=0, limit=10100)
    limits = []

    async def fake_call(function, *args, **kwargs):
        if function is query_local.materialize:
            return {"provider": "aniworld.to"}
        limits.append(args[1].limit)
        return [], 0, {}

    monkeypatch.setattr(query_local, "call", fake_call)

    async def run():
        rows, total, _ = await search.project(
            [SimpleNamespace(total=12000)],
            parsed,
            [],
            now=NOW,
            modes=("download",),
            languages=None,
            anime_category=5070,
            movie_category=2000,
        )
        assert limits == [10100]
        assert rows == []
        assert total == 12000
        await client.close()

    asyncio.run(run())


def test_production_torznab_route_and_explicit_outage(tmp_path):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from app.catalog.http import router

    client, search, _, _ = setup(tmp_path)
    app = FastAPI()
    app.state.catalog = SimpleNamespace(search=search)
    app.include_router(router)

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as http:
            params = {"t": "tvsearch", "tvdbid": "123", "season": "0"}
            result = await http.get("/torznab/api", params=params)
            assert result.status_code == 200
            assert b"<item>" in result.content
            await client.http.aclose()

            async def unavailable(request):
                return httpx.Response(503)

            client.http = httpx.AsyncClient(transport=httpx.MockTransport(unavailable))
            client.ttl_s = 0
            stale = await http.get("/torznab/api", params=params)
            assert (
                stale.status_code == 200
                and stale.headers["X-AniBridge-Catalog-Stale"] == "true"
            )
            missing = await http.get(
                "/torznab/api", params={"t": "tvsearch", "tvdbid": "99999"}
            )
            assert missing.status_code == 503 and b'code="900"' in missing.content
            # The expired title/native entries were positive. Once the local
            # year filter removes every row they cannot prove an empty result.
            filtered = await http.get("/torznab/api", params={**params, "year": "1901"})
            assert filtered.status_code == 503 and b'code="900"' in filtered.content
            assert (
                await http.get("/torznab/api", params={"t": "caps"})
            ).status_code == 200
        await client.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "seeders,leechers,expected",
    [(17, 4, (17, 4, 21)), (0, 0, (0, 0, 0)), (-2, 6, (0, 6, 6)), (6, -2, (6, 0, 6))],
)
def test_query_torznab_honors_configured_swarm_counts(
    tmp_path, monkeypatch, seeders, leechers, expected
):
    from types import SimpleNamespace

    from fastapi import FastAPI
    from app import config
    from app.catalog.http import router

    monkeypatch.setattr(config, "TORZNAB_FAKE_SEEDERS", seeders)
    monkeypatch.setattr(config, "TORZNAB_FAKE_LEECHERS", leechers)
    monkeypatch.setattr(config, "STRM_FILES_MODE", "both")
    client, search, _, _ = setup(tmp_path)
    app = FastAPI()
    app.state.catalog = SimpleNamespace(search=search)
    app.include_router(router)

    async def run():
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local"
            ) as http:
                response = await http.get(
                    "/torznab/api",
                    params={"t": "tvsearch", "tvdbid": "123", "season": "0"},
                )
                assert response.status_code == 200
                items = ET.fromstring(response.content).findall("./channel/item")
                assert items and {
                    item.findtext("title").endswith(".STRM") for item in items
                } == {True, False}
                for item in items:
                    attributes = {
                        row.attrib["name"]: row.attrib["value"]
                        for row in item.findall(
                            "{http://torznab.com/schemas/2015/feed}attr"
                        )
                    }
                    assert (
                        tuple(
                            int(attributes.get(name, -1))
                            for name in ("seeders", "leechers", "peers")
                        )
                        == expected
                    )
        finally:
            await client.close()

    asyncio.run(run())


def test_sql_template_provider_must_stay_in_the_closed_enum():
    from app.catalog.refresh_observations import cache_kind
    from app.catalog.refresh_queries import branches

    with pytest.raises(ValueError, match="unknown provider"):
        cache_kind("seen", "aniworld.to' OR 1=1 --")
    with pytest.raises(ValueError, match="unknown provider"):
        branches(
            "",
            "catalog_read_0",
            "aniworld.to' OR 1=1 --",
            "SELECT count(*) FROM release r",
            (),
            False,
        )


def test_tmdb_request_uses_tmdb_episode_coordinates(tmp_path):
    from catalog_core import identity

    client, search, _, root = setup(tmp_path)
    with closing(sqlite3.connect(root / "fixture.sqlite")) as db, db:
        tid = db.execute("SELECT title_id FROM title").fetchone()[0]
        eid = db.execute("SELECT entity_id FROM entity").fetchone()[0]
        mid = identity.mapping_id("aniworld.to", tid, "tmdb-tv", "456")
        db.execute(
            "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
            (mid, tid, "tmdb-tv", "456", "synthetic-v1", "reviewed", NOW),
        )
        db.execute(
            "INSERT INTO canonical_episode VALUES(?,?,?,?,?,?,?)",
            (mid, eid, 3, 9, None, "reviewed", NOW),
        )
    metadata = json.loads((root / "current.json").read_text())
    publish_fixture(root, metadata)

    async def run():
        rows, total, _ = await search.search(
            {"t": "tvsearch", "tmdbid": "456", "season": "3", "ep": "9"}, now=NOW
        )
        assert total == 4 and all(
            (r["namespace"], r["season"], r["episode"]) == ("tmdb-tv", 3, 9)
            for r in rows
        )
        assert all((r["native_season"], r["native_episode"]) == (1, 2) for r in rows)
        await client.close()

    asyncio.run(run())


def test_query_keeps_matching_alias_when_publication_has_over_32(tmp_path):
    client, search, _, root = setup(tmp_path)
    with closing(sqlite3.connect(root / "fixture.sqlite")) as db, db:
        title_id = db.execute("SELECT title_id FROM title LIMIT 1").fetchone()[0]
        db.executemany(
            "INSERT INTO alias VALUES(?,?,?)",
            [(title_id, f"earlier {i:03}", f"Earlier {i:03}") for i in range(99)]
            + [(title_id, "zzz matching alias", "ZZZ Matching Alias")],
        )
    publish_fixture(root, json.loads((root / "current.json").read_text()))

    async def run():
        try:
            rows, total, _ = await search.search(
                {"t": "search", "q": "ZZZ Matching Alias"}, now=NOW
            )
            assert len(rows) == total == 4
            assert {row["title_id"] for row in rows} == {title_id}
        finally:
            await client.close()

    asyncio.run(run())


def test_recent_uses_published_id_if_local_target_moves_to_an_older_title(tmp_path):
    client, search, database, root = setup(tmp_path)
    insert_override(database, root, "title", ("999", None, None))
    path = "/anime/stream/older-title"
    title_id = identity.title_id("aniworld.to", path)
    entity_path = f"{path}/staffel-1/episode-1"
    entity_id = identity.entity_id("aniworld.to", entity_path)
    seen = NOW - 31 * 86400
    with closing(sqlite3.connect(root / "fixture.sqlite")) as db, db:
        db.execute(
            "INSERT INTO title VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                title_id,
                path,
                "older-title",
                "Older Title",
                "older title",
                "series",
                2000,
                path,
                seen,
                "complete",
            ),
        )
        db.execute(
            "INSERT INTO entity VALUES(?,?,?,?,?,?,?,?,?)",
            (
                entity_id,
                title_id,
                entity_path,
                "episode",
                1,
                1,
                None,
                entity_path,
                seen,
            ),
        )
        db.execute(
            "INSERT INTO release VALUES(?,?,?,?,?)",
            (
                identity.release_id("aniworld.to", entity_id, "de-dub"),
                entity_id,
                "de-dub",
                seen,
                seen,
            ),
        )
        db.execute(
            "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
            (
                identity.mapping_id("aniworld.to", title_id, "tvdb", "999"),
                title_id,
                "tvdb",
                "999",
                "synthetic-v1",
                "reviewed",
                NOW,
            ),
        )
    metadata = json.loads((root / "current.json").read_text())
    metadata["counts"]["release"] += 1
    publish_fixture(root, metadata)

    async def run():
        try:
            rows, total, _ = await search.search({"t": "tvsearch"}, now=NOW)
            assert len(rows) == total == 4
            assert {row["external_id"] for row in rows} == {"123"}
            assert {(row["season"], row["episode"]) for row in rows} == {(0, 1)}
            assert client.requests == 2
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("has_old_release", [True, False])
def test_episode_assignment_conflict_outside_a_release_page(
    tmp_path, has_old_release, monkeypatch
):
    client, search, database, root = setup(tmp_path)
    insert_override(database, root, "episode", ("123", 0, 2))
    path = "/anime/stream/example/staffel-1/episode-3"
    provider = "aniworld.to"
    owner = identity.entity_id(provider, path)
    metadata = json.loads((root / "current.json").read_text())
    with closing(sqlite3.connect(root / "fixture.sqlite")) as db, db:
        title_id, mapping_id = db.execute(
            "SELECT title_id,mapping_id FROM canonical_title"
        ).fetchone()
        db.execute(
            "INSERT INTO entity VALUES(?,?,?,?,?,?,?,?,?)",
            (owner, title_id, path, "episode", 1, 3, "Third", path, NOW),
        )
        db.execute(
            "INSERT INTO canonical_episode VALUES(?,?,?,?,?,?,?)",
            (mapping_id, owner, 0, 2, None, "reviewed", NOW),
        )
        if has_old_release:
            db.execute(
                "INSERT INTO release VALUES(?,?,?,?,?)",
                (
                    identity.release_id(provider, owner, "en-sub"),
                    owner,
                    "en-sub",
                    NOW - 31 * 86400,
                    NOW,
                ),
            )
            metadata["counts"]["release"] += 1
    metadata["counts"]["entity"] += 1
    metadata["counts"]["canonical_episode"] += 1
    publish_fixture(root, metadata)

    async def run():
        try:
            rows, total, _ = await search.search({"t": "tvsearch"}, now=NOW)
            assert len(rows) == total == 4
            assert {(row["native_episode"], row["episode"]) for row in rows} == {(2, 1)}
            rows, total, _ = await search.search(
                {"t": "tvsearch", "tvdbid": "123", "season": "0", "ep": "2"},
                now=NOW,
                languages={provider: {"de-dub"}},
            )
            assert not rows and total == 0
            if not has_old_release:
                # The correction CLI must reject the same conflict before its
                # local validation reads the release-only batch.
                with closing(sqlite3.connect(database)) as db, db:
                    correction = json.loads(
                        db.execute("SELECT body FROM catalog_override").fetchone()[0]
                    )
                    correction.pop("fingerprint")
                    db.execute("DELETE FROM catalog_override")
                config = Config(
                    "query", "http://127.0.0.1", "synthetic", api_token=TOKEN
                )
                monkeypatch.setattr(
                    operator, "Client", lambda *_args, **_kwargs: client
                )
                with pytest.raises(
                    ValueError, match="assignment belongs to another episode"
                ):
                    await operator.apply(config, database, tmp_path, correction)
        finally:
            await client.close()

    asyncio.run(run())


def test_missing_assignment_support_fails_closed_only_for_affected_search(tmp_path):
    client, search, database, root = setup(tmp_path)
    insert_override(database, root, "episode", ("123", 0, 2))
    worker = create_app(root, TOKEN, now=NOW)
    requests = []

    async def old_worker(scope, receive, send):
        message = await receive()
        body = json.loads(message.get("body", b"{}"))
        requests.append(body)
        if body["operation"] == "assignments":
            # The old request parser rejects operations outside its v1 enum.
            await send({"type": "http.response.start", "status": 400, "headers": []})
            await send({"type": "http.response.body", "body": b"{}"})
            return

        async def replay():
            nonlocal message
            first = message
            if first is not None:
                message = None
                return first
            return await receive()

        await worker(scope, replay, send)

    async def run():
        await client.close()
        client.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=old_worker),
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        try:
            with pytest.raises(Unavailable, match="http_400"):
                await search.search({"t": "tvsearch"}, now=NOW)
            assert [request["operation"] for request in requests] == [
                "recent",
                "titles",
                "assignments",
            ]
            assignments = requests[-1]
            assert assignments["params"] == {"t": "search"}
            assert len(assignments["title_ids"]) == 1
            assert (
                not {"include_entities", "coordinate_namespace", "season", "episode"}
                & assignments.keys()
            )
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("DELETE FROM catalog_override")
            rows, total, _ = await search.search({"t": "tvsearch"}, now=NOW)
            assert len(rows) == total == 4
        finally:
            await client.close()

    asyncio.run(run())
