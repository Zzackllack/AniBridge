"""Cold TMDb movie demand through discovery, keyless Radarr and publication."""

import asyncio
import json
import time

import pytest
from catalog_core import demand, demand_channel, query
from catalog_core.identity import title_id
from catalog_core.protocol import Request
from catalog_core.providers.transport import Fetch

from catalog_worker import filmo, megakino
from catalog_worker.canonical import Enricher
from catalog_worker.collector import Collector, Ready
from catalog_worker.config import load
from catalog_worker.demand_runner import DemandRunner
from catalog_worker.query_reader import execute
from catalog_worker.read_catalog import publish
from catalog_worker.state import State

ORIGIN = "https://movies.fixture"
RADARR = "https://api.radarr.video"
MOVIE = {
    "TmdbId": 123,
    "Title": "Example Movie",
    "OriginalTitle": "Example Original",
    "Year": 2020,
}
PATHS = {
    "megakino": "/films/123-example-movie.html",
    "filmo.to": "/movies/example-movie",
}


def listing_page(provider, path):
    if provider == "megakino":
        body = (
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            f"<url><loc>{ORIGIN}{path}</loc></url></urlset>"
        ).encode()
        return megakino.parse(body, "listing", origin=ORIGIN)
    body = (
        f'<div class="movie-poster-grid-card"><a href="{path}">Example Movie</a></div>'
    ).encode()
    return filmo.parse(body, "listing", "/movies", origin=ORIGIN)


def detail_page(provider, path):
    if provider == "megakino":
        movie = {
            "@type": "Movie",
            "url": ORIGIN + path,
            "datePublished": "2020-01-01",
            "inLanguage": "de",
        }
        body = (
            "<html><body><h1>Example Movie</h1>"
            f'<script type="application/ld+json">{json.dumps(movie)}</script>'
            '<iframe src="https://player.invalid/private" '
            'data-language-label="Deutsch"></iframe></body></html>'
        ).encode()
        return megakino.parse(body, "detail", path, origin=ORIGIN)
    body = (
        b'<div id="movie-detail-page" data-movie-id="41">'
        b"<h1>Example Movie</h1>"
        b"<dl><dt>Release Year</dt><dd>2020</dd></dl>"
        b'<div class="provider-row">'
        b'<span class="provider-row__lang">Deutsch Dub</span>'
        b'<div data-provider-chip data-movie-link-id="817" aria-label="VOE">'
        b'<span class="provider-chip__metadata-tag">1080p BluRay</span>'
        b"</div></div></div>"
    )
    return filmo.parse(body, "detail", path, origin=ORIGIN)


@pytest.mark.parametrize("provider", ["megakino", "filmo.to"])
@pytest.mark.parametrize(
    "outage,profile", [(False, None), (True, None), (True, "balanced")]
)
def test_demand_movie_cold_tmdb_lookup_enriches_and_publishes(
    tmp_path, provider, outage, profile
):
    now = int(time.time())
    path = PATHS[provider]
    config_path = tmp_path / "worker.json"
    config_path.write_text(
        json.dumps(
            {
                "providers": {provider: ORIGIN},
                "canonical_sources": {"tv": "off", "movie": "radarr"},
                "publication_sources": ["radarr-skyhook-v1"],
                "state_dir": str(tmp_path / "state"),
                "output_dir": str(tmp_path / "read"),
                "source_id": "demand-movie",
                **({"indexing_profile": profile} if profile else {}),
            }
        )
    )
    config = load(config_path)
    config.state_dir.mkdir()
    config.output_dir.mkdir()
    state = State(config.state_dir / f"{provider}.sqlite", provider)
    calls = []

    async def fetch(origin, request_path, query=None, **options):
        assert origin == RADARR and "bearer" not in options
        calls.append((request_path, query))
        if request_path == "/v1/search":
            if outage:
                return Fetch("transport_failure")
            body = [MOVIE]
        elif request_path == "/v1/movie/123":
            body = MOVIE
        else:
            raise AssertionError(request_path)
        return Fetch("ok", json.dumps(body).encode())

    collector = Collector(config, state, fetcher=object())
    enricher = Enricher(config.canonical_sources, fetcher=fetch)
    wakeup = asyncio.Event()
    key = demand.submit(
        tmp_path, provider, query.parse({"t": "movie", "tmdbid": "123"}), now
    )
    assert key

    async def scenario():
        runner = DemandRunner(tmp_path, collector, enricher, wakeup)
        # The cold ID resolves names from Radarr, then defers while discovery is pending.
        await runner.step()
        assert calls == [("/v1/movie/123", None)]
        assert collector.priority_path is None
        assert demand.status(tmp_path, key, int(time.time())) == "pending"

        discovery = collector.prepare(signal_allowed=False)
        assert discovery and discovery.listing
        collector.apply(Ready(discovery, listing_page(provider, path)))

        runner.progress[key].resume_at = 0
        await runner.step()
        assert calls == [("/v1/movie/123", None)]
        assert collector.priority_path == path

        plan = collector.prepare()
        assert plan and plan.path == path and plan.work["interactive"]
        collector.apply(Ready(plan, detail_page(provider, path)))

        await runner.step()
        await runner.step()
        if outage:
            # One failed mapping sets a durable 300s backoff, longer than the
            # job lifetime. A new search cannot reset or extend that backoff.
            assert not wakeup.is_set()
            retry_at = state.db.execute(
                "SELECT next_due FROM mapping_input WHERE failures=1"
            ).fetchone()[0]
            assert retry_at >= now + 300
            if profile:
                assert demand.status(tmp_path, key, int(time.time())) == "miss"
                (diagnostic,) = demand.diagnostics(tmp_path, int(time.time()))
                assert diagnostic.phase == "failed"
                assert diagnostic.retry_at >= retry_at
                assert (
                    demand.submit(
                        tmp_path,
                        provider,
                        query.parse({"t": "movie", "tmdbid": "123"}),
                        int(time.time()),
                    )
                    is None
                )
                return
            assert demand.status(tmp_path, key, int(time.time())) == "expired"
            replacement = demand.submit(
                tmp_path,
                provider,
                query.parse({"t": "movie", "tmdbid": "123"}),
                int(time.time()),
            )
            assert replacement and replacement != key
            await runner.step()
            assert demand.status(tmp_path, replacement, int(time.time())) == "expired"
            assert sum(path == "/v1/search" for path, _ in calls) == 1
            assert (
                state.db.execute("SELECT next_due FROM mapping_input").fetchone()[0]
                == retry_at
            )
            return
        assert wakeup.is_set()
        assert calls == [
            ("/v1/movie/123", None),
            ("/v1/search", {"q": "Example Movie", "year": "2020"}),
        ]
        assert demand.status(tmp_path, key, int(time.time())) == "pending"

        newest = publish(config, state, int(time.time()))
        await runner.step()
        assert demand.status(tmp_path, key, int(time.time())) == "published"
        assert demand_channel.hint(tmp_path, provider) == newest["revision"] == 1

        public = execute(
            config.output_dir,
            Request(
                operation="titles",
                provider=provider,
                params={"t": "movie", "tmdbid": "123"},
            ),
            int(time.time()),
        )
        assert public.total == 1
        title = public.titles[0]
        assert title.title_id == title_id(provider, path)
        assert {
            (mapping.namespace, mapping.external_id, mapping.source)
            for mapping in title.mappings
        } == {("tmdb-movie", "123", "radarr-skyhook-v1")}

        offers = execute(
            config.output_dir,
            Request(
                operation="native",
                provider=provider,
                params={"t": "search"},
                title_ids=[title.title_id],
                limit=100,
            ),
            int(time.time()),
        )
        assert offers.total == 1
        row = offers.rows[0]
        assert (row.kind, row.namespace, row.external_id) == (
            "movie",
            "tmdb-movie",
            "123",
        )
        if provider == "filmo.to":
            assert row.release_metadata["host"] == "VOE"
            assert row.variant_anchor
        else:
            assert row.language == "de-dub"

    try:
        asyncio.run(scenario())
    finally:
        state.close()
