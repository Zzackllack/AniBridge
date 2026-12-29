"""Synthetic demand hints; no live canonical or provider requests."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from catalog_core.providers.transport import AdmissionDeferred, Fetch

from catalog_worker.canonical import Enricher
from catalog_worker.demand_hints import hints
from catalog_worker.state import State

NOW = 1_800_000_000
SKYHOOK = "https://skyhook.sonarr.tv"
TMDB = "https://api.themoviedb.org"
RADARR = "https://api.radarr.video"


def job(mode, ids, text=""):
    return SimpleNamespace(
        mode=mode, ids=ids, text=text, season=None, episode=None, year=None
    )


def state(tmp_path):
    return State(tmp_path / "worker.sqlite", "aniworld.to")


def test_tvsearch_resolves_exact_tvdb_id_as_hints_only(tmp_path):
    ledger = state(tmp_path)
    calls = []
    payload = {
        "tvdbId": 123,
        "metadataSource": "tvdb",
        "language": "eng",
        "title": "Example Show",
        "originalTitle": "Example Original",
        "firstAired": "2020-10-31",
        "imdbId": "tt1234567",
        "aliases": ["Example", "Example"],
        "alternativeTitles": [{"title": "Alternate"}],
        "translations": [{"language": "deu", "title": "Beispiel"}],
        "episodes": [
            {
                "tvdbId": 777,
                "tvdbShowId": 123,
                "seasonNumber": 1,
                "episodeNumber": 1,
                "title": "One",
            }
        ],
    }

    async def fetch(origin, path, **kwargs):
        calls.append((origin, path, kwargs))
        return Fetch("ok", json.dumps(payload).encode())

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    result = asyncio.run(
        hints(enricher, ledger, job("tvsearch", {"tvdb": "123", "imdb": "tt1234567"}))
    )
    assert result == (
        "Example Show",
        "Example Original",
        "Example",
        "Alternate",
        "Beispiel",
    )
    assert len(calls) == 1
    origin, path, kwargs = calls[0]
    assert origin == SKYHOOK
    assert path == "/v2/tvdb/shows/eng/123/official"
    assert kwargs.get("query") is None
    assert "bearer" not in kwargs
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_request_start").fetchone()[0]
        == 1
    )
    assert ledger.db.execute("SELECT count(*) FROM canonical_title").fetchone()[0] == 0
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_descriptor").fetchone()[0]
        == 0
    )
    ledger.close()


@pytest.mark.parametrize(
    "payload",
    [
        {"tvdbId": 999, "title": "Wrong", "firstAired": "2020-01-01"},
        {"title": "Missing ID", "firstAired": "2020-01-01"},
        {"tvdbId": "123", "title": "String ID", "firstAired": "2020-01-01"},
        {"tvdbId": 123, "metadataSource": "tmdb", "title": "Wrong namespace"},
        {"tvdbId": 123, "title": "Too many aliases", "aliases": ["x"] * 101},
        {"tvdbId": 123},
        [{"tvdbId": 123, "title": "Search list"}],
        "unexpected",
    ],
)
def test_tvsearch_fails_closed_on_mismatched_or_malformed_show(tmp_path, payload):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", json.dumps(payload).encode())

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    assert asyncio.run(hints(enricher, ledger, job("tvsearch", {"tvdb": "123"}))) == ()
    assert calls == ["/v2/tvdb/shows/eng/123/official"]
    ledger.close()


def test_tvsearch_skips_disabled_source_and_unsupported_ids(tmp_path):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", b"[]")

    disabled = Enricher({"tv": "off"}, fetcher=fetch, clock=lambda: NOW)
    for ids in ({"tvdb": "123"}, {"imdb": "tt1234567"}, {"tmdb-tv": "456"}):
        assert asyncio.run(hints(disabled, ledger, job("tvsearch", ids))) == ()
    enabled = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    for ids in (
        {"tvdb": "not-a-number"},
        {"imdb": "bad"},
        {"tmdb-tv": "bad"},
    ):
        assert asyncio.run(hints(enabled, ledger, job("tvsearch", ids))) == ()
    assert asyncio.run(hints(enabled, ledger, job("movie", {"tvdb": "123"}))) == ()
    assert asyncio.run(hints(enabled, ledger, job("search", {"tvdb": "123"}))) == ()
    assert calls == []
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_request_start").fetchone()[0]
        == 0
    )
    ledger.close()


def test_movie_tmdb_source_resolves_one_detail_request(tmp_path):
    token = tmp_path / "credential"
    token.write_text("fixture-token")
    ledger = state(tmp_path)
    calls = []
    movie = {
        "id": 123,
        "title": "Example Movie",
        "original_title": "Beispiel",
        "release_date": "2020-01-01",
        "imdb_id": "tt1234567",
    }

    async def fetch(origin, path, **kwargs):
        calls.append((origin, path, kwargs))
        return Fetch("ok", json.dumps(movie).encode())

    enricher = Enricher(
        {"movie": "tmdb", "tmdb_token_file": str(token)},
        fetcher=fetch,
        clock=lambda: NOW,
    )
    result = asyncio.run(
        hints(
            enricher, ledger, job("movie", {"tmdb-movie": "123", "imdb": "tt1234567"})
        )
    )
    assert result == ("Example Movie", "Beispiel")
    assert len(calls) == 1
    origin, path, kwargs = calls[0]
    assert origin == TMDB and path == "/3/movie/123"
    assert kwargs["bearer"] == "fixture-token"
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_request_start").fetchone()[0]
        == 1
    )
    assert ledger.db.execute("SELECT count(*) FROM canonical_title").fetchone()[0] == 0
    ledger.close()


def test_movie_radarr_source_resolves_one_detail_request_without_credentials(
    tmp_path,
):
    ledger = state(tmp_path)
    calls = []
    movie = {
        "TmdbId": 123,
        "ImdbId": "tt1234567",
        "Title": "Example Movie",
        "OriginalTitle": "Beispiel",
        "Year": 2020,
        "AlternativeTitles": [{"Title": "Alternate"}],
        "Translations": [{"Title": "Übersetzung"}],
    }

    async def fetch(origin, path, **kwargs):
        calls.append((origin, path, kwargs))
        return Fetch("ok", json.dumps(movie).encode())

    enricher = Enricher(
        {"tv": "off", "movie": "radarr"}, fetcher=fetch, clock=lambda: NOW
    )
    result = asyncio.run(hints(enricher, ledger, job("movie", {"tmdb-movie": "123"})))
    assert result == (
        "Example Movie",
        "Beispiel",
        "Alternate",
        "Übersetzung",
    )
    assert len(calls) == 1
    origin, path, kwargs = calls[0]
    assert origin == RADARR and path == "/v1/movie/123"
    assert "bearer" not in kwargs
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_request_start").fetchone()[0]
        == 1
    )
    assert ledger.db.execute("SELECT count(*) FROM canonical_title").fetchone()[0] == 0
    ledger.close()


@pytest.mark.parametrize(
    "movie",
    [
        {"id": 456, "title": "Different", "original_title": "Different"},
        {"id": "123", "title": "Malformed"},
        {"id": 123},
    ],
)
def test_movie_tmdb_source_fails_closed_on_mismatched_or_invalid_detail(
    tmp_path, movie
):
    token = tmp_path / "credential"
    token.write_text("fixture-token")
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", json.dumps(movie).encode())

    enricher = Enricher(
        {"movie": "tmdb", "tmdb_token_file": str(token)},
        fetcher=fetch,
        clock=lambda: NOW,
    )
    assert (
        asyncio.run(hints(enricher, ledger, job("movie", {"tmdb-movie": "123"}))) == ()
    )
    assert calls == ["/3/movie/123"]
    ledger.close()


@pytest.mark.parametrize(
    "movie",
    [
        {"TmdbId": 456, "Title": "Different", "Year": 2020},
        {"TmdbId": 123, "Title": "", "Year": 2020},
        {"TmdbId": 123, "Title": "Example", "Year": "2020"},
    ],
)
def test_movie_radarr_source_fails_closed_on_mismatched_or_invalid_detail(
    tmp_path, movie
):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", json.dumps(movie).encode())

    enricher = Enricher({"movie": "radarr"}, fetcher=fetch, clock=lambda: NOW)
    assert (
        asyncio.run(hints(enricher, ledger, job("movie", {"tmdb-movie": "123"}))) == ()
    )
    assert calls == ["/v1/movie/123"]
    ledger.close()


def test_movie_hints_skip_disabled_source_and_invalid_ids(tmp_path):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", b"{}")

    off = Enricher({"movie": "off"}, fetcher=fetch, clock=lambda: NOW)
    for ids in ({"tmdb-movie": "123"}, {"imdb": "tt1234567"}):
        assert asyncio.run(hints(off, ledger, job("movie", ids))) == ()
    radarr = Enricher({"movie": "radarr"}, fetcher=fetch, clock=lambda: NOW)
    for ids in ({"tmdb-movie": "bad"}, {"imdb": "bad"}):
        assert asyncio.run(hints(radarr, ledger, job("movie", ids))) == ()
    assert (
        asyncio.run(hints(radarr, ledger, job("tvsearch", {"tmdb-movie": "123"}))) == ()
    )
    assert calls == []
    ledger.close()


def test_movie_radarr_imdb_resolves_exact_id_without_credentials(tmp_path):
    ledger = state(tmp_path)
    calls = []
    movie = {
        "TmdbId": 123,
        "ImdbId": "tt1234567",
        "Title": "Example Movie",
        "OriginalTitle": "Beispiel",
        "Year": 2020,
        "AlternativeTitles": [{"Title": "Alternate"}],
    }

    async def fetch(origin, path, **kwargs):
        calls.append((origin, path, kwargs))
        return Fetch("ok", json.dumps([movie]).encode())

    enricher = Enricher({"movie": "radarr"}, fetcher=fetch, clock=lambda: NOW)
    result = asyncio.run(hints(enricher, ledger, job("movie", {"imdb": "tt1234567"})))
    assert result == ("Example Movie", "Beispiel", "Alternate")
    assert len(calls) == 1
    origin, path, kwargs = calls[0]
    assert origin == RADARR and path == "/v1/movie/imdb/tt1234567"
    assert kwargs.get("query") is None and "bearer" not in kwargs
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_request_start").fetchone()[0]
        == 1
    )
    assert ledger.db.execute("SELECT count(*) FROM canonical_title").fetchone()[0] == 0
    ledger.close()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        [{"TmdbId": 123, "ImdbId": "tt7654321", "Title": "Wrong", "Year": 2020}],
        [
            {"TmdbId": 123, "ImdbId": "tt1234567", "Title": "One", "Year": 2020},
            {"TmdbId": 456, "ImdbId": "tt1234567", "Title": "Two", "Year": 2020},
        ],
        {"TmdbId": 123, "ImdbId": "tt1234567", "Title": "Object", "Year": 2020},
        [{"ImdbId": "tt1234567", "Title": "Missing ID"}],
    ],
)
def test_movie_radarr_imdb_fails_closed_on_mismatched_or_invalid_payload(
    tmp_path, payload
):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", json.dumps(payload).encode())

    enricher = Enricher({"movie": "radarr"}, fetcher=fetch, clock=lambda: NOW)
    assert (
        asyncio.run(hints(enricher, ledger, job("movie", {"imdb": "tt1234567"}))) == ()
    )
    assert calls == ["/v1/movie/imdb/tt1234567"]
    ledger.close()


def test_movie_tmdb_imdb_uses_exact_find_request(tmp_path):
    token = tmp_path / "credential"
    token.write_text("fixture-token")
    ledger = state(tmp_path)
    calls = []
    movie = {
        "id": 123,
        "title": "Example Movie",
        "original_title": "Beispiel",
        "release_date": "2020-01-01",
        "imdb_id": "tt1234567",
    }

    async def fetch(origin, path, **kwargs):
        calls.append((origin, path, kwargs))
        return Fetch(
            "ok",
            json.dumps(
                {"movie_results": [movie], "tv_results": [{"id": 999}]}
            ).encode(),
        )

    enricher = Enricher(
        {"movie": "tmdb", "tmdb_token_file": str(token)},
        fetcher=fetch,
        clock=lambda: NOW,
    )
    result = asyncio.run(hints(enricher, ledger, job("movie", {"imdb": "tt1234567"})))
    assert result == ("Example Movie", "Beispiel")
    assert len(calls) == 1
    origin, path, kwargs = calls[0]
    assert origin == TMDB and path == "/3/find/tt1234567"
    assert kwargs["query"] == {"external_source": "imdb_id"}
    assert kwargs["bearer"] == "fixture-token"
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_request_start").fetchone()[0]
        == 1
    )
    assert ledger.db.execute("SELECT count(*) FROM canonical_title").fetchone()[0] == 0
    ledger.close()


@pytest.mark.parametrize(
    "payload",
    [
        {"movie_results": []},
        {
            "movie_results": [
                {"id": 123, "title": "One", "release_date": "2020-01-01"},
                {"id": 456, "title": "Two", "release_date": "2020-01-01"},
            ]
        },
        {
            "movie_results": [
                {
                    "id": 123,
                    "title": "Wrong",
                    "imdb_id": "tt7654321",
                }
            ]
        },
        {"movie_results": [{"id": "123", "title": "Bad ID"}]},
        {"tv_results": [{"id": 999}]},
        [],
    ],
)
def test_movie_tmdb_imdb_fails_closed_on_mismatched_or_invalid_find(tmp_path, payload):
    token = tmp_path / "credential"
    token.write_text("fixture-token")
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", json.dumps(payload).encode())

    enricher = Enricher(
        {"movie": "tmdb", "tmdb_token_file": str(token)},
        fetcher=fetch,
        clock=lambda: NOW,
    )
    assert (
        asyncio.run(hints(enricher, ledger, job("movie", {"imdb": "tt1234567"}))) == ()
    )
    assert calls == ["/3/find/tt1234567"]
    ledger.close()


def test_tvsearch_imdb_uses_skyhook_identifier_search(tmp_path):
    ledger = state(tmp_path)
    calls = []
    item = {
        "tvdbId": 123,
        "imdbId": "tt1234567",
        "title": "Example Show",
        "originalTitle": "Example Original",
        "aliases": ["Example", "Example"],
        "alternativeTitles": [{"title": "Alternate"}],
        "translations": [{"language": "deu", "title": "Beispiel"}],
    }

    async def fetch(origin, path, **kwargs):
        calls.append((origin, path, kwargs))
        return Fetch("ok", json.dumps([item]).encode())

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    result = asyncio.run(
        hints(enricher, ledger, job("tvsearch", {"imdb": "tt1234567"}))
    )
    assert result == (
        "Example Show",
        "Example Original",
        "Example",
        "Alternate",
        "Beispiel",
    )
    assert len(calls) == 1
    origin, path, kwargs = calls[0]
    assert origin == SKYHOOK and path == "/v2/tvdb/search"
    assert kwargs["query"] == {
        "term": "imdb:tt1234567",
        "language": "eng",
    }
    assert "bearer" not in kwargs
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_request_start").fetchone()[0]
        == 1
    )
    assert ledger.db.execute("SELECT count(*) FROM canonical_title").fetchone()[0] == 0
    assert (
        ledger.db.execute("SELECT count(*) FROM canonical_descriptor").fetchone()[0]
        == 0
    )
    ledger.close()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        [{"tvdbId": 123, "imdbId": "tt7654321", "title": "Wrong"}],
        [
            {"tvdbId": 123, "imdbId": "tt1234567", "title": "One"},
            {"tvdbId": 456, "imdbId": "tt1234567", "title": "Two"},
        ],
        [{"tvdbId": 123, "title": "Missing IMDb"}],
        {"tvdbId": 123, "imdbId": "tt1234567", "title": "Object"},
        [{"tvdbId": 123, "imdbId": "tt1234567"}],
        [
            {
                "tvdbId": 123,
                "imdbId": "tt1234567",
                "title": "Too many aliases",
                "aliases": ["x"] * 101,
            }
        ],
    ],
)
def test_tvsearch_imdb_fails_closed_on_mismatched_or_invalid_search(tmp_path, payload):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append((path, kwargs.get("query")))
        return Fetch("ok", json.dumps(payload).encode())

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    assert (
        asyncio.run(hints(enricher, ledger, job("tvsearch", {"imdb": "tt1234567"})))
        == ()
    )
    assert calls == [
        (
            "/v2/tvdb/search",
            {"term": "imdb:tt1234567", "language": "eng"},
        )
    ]
    ledger.close()


def test_tvsearch_tmdb_tv_uses_exact_skyhook_identifier_search(tmp_path):
    ledger = state(tmp_path)
    calls = []
    item = {
        "tvdbId": 789,
        "tmdbId": 456,
        "title": "Example Show",
        "aliases": ["Example"],
    }

    async def fetch(origin, path, **kwargs):
        calls.append((origin, path, kwargs))
        return Fetch("ok", json.dumps([item]).encode())

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    result = asyncio.run(hints(enricher, ledger, job("tvsearch", {"tmdb-tv": "456"})))
    assert result == ("Example Show", "Example")
    assert len(calls) == 1
    origin, path, kwargs = calls[0]
    assert origin == SKYHOOK and path == "/v2/tvdb/search"
    assert kwargs["query"] == {"term": "tmdb:456", "language": "eng"}
    assert "bearer" not in kwargs
    ledger.close()


@pytest.mark.parametrize(
    "payload",
    [
        [],
        [{"tvdbId": 123, "tmdbId": 789, "title": "Wrong"}],
        [{"tvdbId": 123, "tmdbId": "456", "title": "String ID"}],
        [
            {"tvdbId": 123, "tmdbId": 456, "title": "One"},
            {"tvdbId": 789, "tmdbId": 456, "title": "Two"},
        ],
    ],
)
def test_tvsearch_tmdb_tv_fails_closed_on_mismatched_or_invalid_search(
    tmp_path, payload
):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append((path, kwargs.get("query")))
        return Fetch("ok", json.dumps(payload).encode())

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    assert (
        asyncio.run(hints(enricher, ledger, job("tvsearch", {"tmdb-tv": "456"}))) == ()
    )
    assert calls == [("/v2/tvdb/search", {"term": "tmdb:456", "language": "eng"})]
    ledger.close()


def test_source_cooldown_and_rate_quota_defer_without_requests(tmp_path):
    ledger = state(tmp_path)
    calls = []
    item = {"tvdbId": 123, "title": "Example", "year": 2020}

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", json.dumps([item]).encode())

    paused = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    paused.cooldowns.pause(SKYHOOK, 600, NOW)
    with pytest.raises(AdmissionDeferred) as deferred:
        asyncio.run(hints(paused, ledger, job("tvsearch", {"tvdb": "123"})))
    assert deferred.value.seconds == 600
    assert calls == []

    exhausted = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    with ledger.db:
        ledger.db.executemany(
            "INSERT INTO canonical_request_start VALUES(?)", [(NOW,)] * 30
        )
    with pytest.raises(AdmissionDeferred) as deferred:
        asyncio.run(hints(exhausted, ledger, job("tvsearch", {"tvdb": "123"})))
    assert deferred.value.seconds == 60
    assert calls == []
    ledger.close()


def test_throttled_response_pauses_shared_origin_and_defers(tmp_path):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("rate_limited", status=429, retry_after=120)

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    with pytest.raises(AdmissionDeferred) as deferred:
        asyncio.run(hints(enricher, ledger, job("tvsearch", {"tvdb": "123"})))
    assert deferred.value.seconds == 120
    assert calls == ["/v2/tvdb/shows/eng/123/official"]
    assert enricher.cooldowns.delay(SKYHOOK, NOW) == 120
    with pytest.raises(AdmissionDeferred) as deferred:
        asyncio.run(hints(enricher, ledger, job("tvsearch", {"tvdb": "123"})))
    assert deferred.value.seconds == 120
    assert calls == ["/v2/tvdb/shows/eng/123/official"]
    ledger.close()


@pytest.mark.parametrize(
    "failure",
    ["timeout", "oserror", "transport", "http-error", "invalid-json"],
)
def test_path_transport_and_source_failures_defer(tmp_path, failure):
    ledger = state(tmp_path)

    async def fetch(origin, path, **kwargs):
        if failure == "timeout":
            raise TimeoutError("injected")
        if failure == "oserror":
            raise OSError("injected")
        if failure == "invalid-json":
            return Fetch("ok", b"not json")
        if failure == "http-error":
            return Fetch("http_error", status=400)
        return Fetch("transport_failure", status=502)

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    with pytest.raises(AdmissionDeferred) as deferred:
        asyncio.run(hints(enricher, ledger, job("tvsearch", {"tvdb": "123"})))
    assert deferred.value.seconds == 60
    ledger.close()


def test_terminal_not_found_returns_no_hints_without_deferring(tmp_path):
    ledger = state(tmp_path)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("not_found", status=404)

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    assert asyncio.run(hints(enricher, ledger, job("tvsearch", {"tvdb": "123"}))) == ()
    assert calls == ["/v2/tvdb/shows/eng/123/official"]
    ledger.close()


def test_unexpected_fetch_errors_propagate_without_catch_all(tmp_path):
    ledger = state(tmp_path)

    async def fetch(origin, path, **kwargs):
        raise RuntimeError("injected")

    enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
    with pytest.raises(RuntimeError, match="injected"):
        asyncio.run(hints(enricher, ledger, job("tvsearch", {"tvdb": "123"})))
    ledger.close()


def test_hints_serialize_under_the_enricher_lock(tmp_path):
    ledger = state(tmp_path)
    calls = []
    show = {"tvdbId": 123, "title": "Example", "firstAired": "2020-01-01"}

    async def fetch(origin, path, **kwargs):
        calls.append(path)
        return Fetch("ok", json.dumps(show).encode())

    async def scenario():
        enricher = Enricher({}, fetcher=fetch, clock=lambda: NOW)
        held = asyncio.Event()
        release = asyncio.Event()

        async def hold():
            async with enricher.lock:
                held.set()
                await release.wait()

        holder = asyncio.create_task(hold())
        await held.wait()
        pending = asyncio.create_task(
            hints(enricher, ledger, job("tvsearch", {"tvdb": "123"}))
        )
        await asyncio.sleep(0)
        assert not pending.done() and calls == []
        release.set()
        await holder
        assert await pending == ("Example",)
        assert calls == ["/v2/tvdb/shows/eng/123/official"]

    asyncio.run(scenario())
    ledger.close()
