"""Test-only upstream fixture for the household benchmark and acceptance run.

Mounted read-only through a compose override, never copied into an image. It
intercepts only the collector's provider and canonical HTTP fetcher boundary;
real collector scheduling, parser children, priority queue, publication and
Torznab API code all run unchanged. Every request is closed to a synthetic
response and logged as one JSON line with the HOUSEHOLD_FIXTURE_EVENT prefix.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

PREFIX = "HOUSEHOLD_FIXTURE_EVENT "
TV_SHOW = "Example Show"
TV_SLUG = "example-show"
TV_YEAR = 2020
TVDB_ID = 123
TV_IMDB = "tt9900002"
TV_TMDB = 990002
TV_EPISODE_TITLE = "One"
TV_EPISODE_ID = 990101

MOVIE_TITLE = "Fixture Movie"
MOVIE_YEAR = 2020
MOVIE_SLUG = "fixture-movie"
MOVIE_TMDB = 990001
MOVIE_IMDB = "tt9900001"


def event(kind: str, provider: str, path: str, query: dict | None = None) -> None:
    record = {
        "at": round(time.time(), 3),
        "kind": kind,
        "provider": provider,
        "path": path,
    }
    if query:
        record["query"] = query
    print(PREFIX + json.dumps(record, sort_keys=True), flush=True)


def aniworld_page(path: str) -> bytes | None:
    if path == "/animes":
        return (
            f'<html><body><a href="/anime/stream/{TV_SLUG}">{TV_SHOW}</a></body></html>'
        ).encode()
    if path == f"/anime/{TV_SLUG}":
        return (
            f"<html><body><h1>{TV_SHOW}</h1>"
            f'<a href="/anime/stream/{TV_SLUG}/staffel-1">Season 1</a>'
            f'<span itemprop="startDate"><a href="https://aniworld.to/animes/jahr/{TV_YEAR}">{TV_YEAR}</a></span>'
            "</body></html>"
        ).encode()
    if path == f"/anime/{TV_SLUG}/staffel-1":
        return (
            f'<html><body><a href="/anime/stream/{TV_SLUG}/staffel-1/episode-1">'
            f"{TV_EPISODE_TITLE}</a></body></html>"
        ).encode()
    if path == f"/anime/{TV_SLUG}/staffel-1/episode-1":
        return (
            "<html><body>"
            '<h1 class="episode-title">'
            f'<span class="episode-title__context">{TV_SHOW} &#183; Staffel 1 &#183; Episode 1</span>'
            f'<span class="episode-title__main">{TV_EPISODE_TITLE}</span>'
            "</h1>"
            '<button data-provider-name="VOE" data-play-url="/r?t=private" data-language-id="1"></button>'
            '<button data-provider-name="VOE" data-play-url="/r?t=private" data-language-id="2"></button>'
            "</body></html>"
        ).encode()
    if path == "/neue-episoden":
        return b'<html><body><div class="newEpisodeList"></div></body></html>'
    return None


def sto_page(path: str) -> bytes | None:
    if path == "/serien":
        return (
            f'<html><body><a href="/serie/{TV_SLUG}">{TV_SHOW}</a></body></html>'
        ).encode()
    if path == f"/serie/{TV_SLUG}":
        return (
            f"<html><body><h1>{TV_SHOW}</h1>"
            f'<a href="/jahr/{TV_YEAR}">{TV_YEAR}</a>'
            f'<a href="/serie/{TV_SLUG}/staffel-1">Season 1</a>'
            "</body></html>"
        ).encode()
    if path == f"/serie/{TV_SLUG}/staffel-1":
        return (
            f'<html><body><a href="/serie/{TV_SLUG}/staffel-1/episode-1">'
            f"{TV_EPISODE_TITLE}</a></body></html>"
        ).encode()
    if path == f"/serie/{TV_SLUG}/staffel-1/episode-1":
        return (
            f"<html><body><h1>{TV_SHOW}</h1><h2>S01E01: {TV_EPISODE_TITLE}</h2>"
            '<div class="player-wrap">'
            '<button data-provider-name="VOE" data-play-url="/r/private" data-language-label="Deutsch"></button>'
            '<button data-provider-name="VOE" data-play-url="/r/private" data-language-label="Englisch"></button>'
            "</div></body></html>"
        ).encode()
    if path == "/neue-episoden":
        return b'<html><body><table class="new-episodes-table"></table></body></html>'
    return None


def filmo_page(path: str) -> bytes | None:
    if path == "/movies":
        return (
            "<!doctype html><html><body>"
            f'<a class="movie-poster-grid-card" href="/movies/{MOVIE_SLUG}">{MOVIE_TITLE}</a>'
            "</body></html>"
        ).encode()
    if path == f"/movies/{MOVIE_SLUG}":
        return (
            "<!doctype html><html><head>"
            f'<meta name="imdb" content="{MOVIE_IMDB}">'
            "</head><body>"
            '<div id="movie-detail-page" data-movie-id="41">'
            f"<h1>{MOVIE_TITLE}</h1>"
            f"<dl><dt>Release Year</dt><dd>{MOVIE_YEAR}</dd></dl>"
            '<div class="provider-rows"><div class="provider-row">'
            '<span class="provider-row__lang">Deutsch / English</span>'
            '<button data-provider-chip data-movie-link-id="42" aria-label="VOE">'
            '<span class="provider-chip__metadata-tag">WEB</span>'
            '<span class="provider-chip__metadata-tag">720p</span>'
            "</button></div></div></div>"
            "</body></html>"
        ).encode()
    return None


def provider_fetcher(provider: str):
    from catalog_core.providers.transport import Fetch

    async def fetch(origin: str, path: str, **options) -> Fetch:
        await options["before_request"]()
        query = options.get("query") or {}
        event("provider", provider, path, query)
        body = {
            "aniworld.to": aniworld_page,
            "s.to": sto_page,
            "filmo.to": filmo_page,
        }[provider](path)
        if body is None:
            raise ValueError(
                f"undeclared household fixture provider path: {provider} {path}"
            )
        return Fetch("ok", body)

    return fetch


def canonical_fetcher():
    from catalog_core.providers.transport import Fetch

    tv_row = {
        "tvdbId": TVDB_ID,
        "title": TV_SHOW,
        "firstAired": f"{TV_YEAR}-01-01",
        "year": TV_YEAR,
        "imdbId": TV_IMDB,
        "tmdbId": TV_TMDB,
    }
    episode = {
        "seasonNumber": 1,
        "episodeNumber": 1,
        "title": TV_EPISODE_TITLE,
        "tvdbId": TV_EPISODE_ID,
        "tvdbShowId": TVDB_ID,
    }
    movie = {
        "TmdbId": MOVIE_TMDB,
        "ImdbId": MOVIE_IMDB,
        "Title": MOVIE_TITLE,
        "OriginalTitle": MOVIE_TITLE,
        "Year": MOVIE_YEAR,
    }

    async def fetch(origin: str, path: str, **options) -> Fetch:
        await options["before_request"]()
        query = options.get("query") or {}
        host = origin.split("://", 1)[-1]
        if host == "skyhook.sonarr.tv":
            if path == "/v2/tvdb/search":
                payload = [tv_row]
            elif path == f"/v2/tvdb/shows/eng/{TVDB_ID}/official":
                payload = {
                    **tv_row,
                    "originalTitle": TV_SHOW,
                    "metadataSource": "tvdb",
                    "language": "eng",
                    "episodes": [
                        {
                            **episode,
                            "metadataId": TV_EPISODE_ID,
                            "metadataShowId": TVDB_ID,
                        }
                    ],
                }
            elif path == f"/v2/tvdb/shows/deu/{TVDB_ID}/official":
                payload = {
                    **tv_row,
                    "originalTitle": TV_SHOW,
                    "metadataSource": "tvdb",
                    "language": "deu",
                    "episodes": [
                        {
                            **episode,
                            "title": "Eins",
                            "metadataId": TV_EPISODE_ID,
                            "metadataShowId": TVDB_ID,
                        }
                    ],
                }
            elif path == f"/v1/tvdb/shows/en/{TVDB_ID}":
                payload = {**tv_row, "originalTitle": TV_SHOW, "episodes": [episode]}
            else:
                raise ValueError(f"undeclared household fixture Skyhook path: {path}")
            event("canonical", "skyhook", path, query)
            return Fetch("ok", json.dumps(payload).encode())
        if host == "api.radarr.video":
            if path == f"/v1/movie/{MOVIE_TMDB}":
                payload = movie
            elif path == f"/v1/movie/imdb/{MOVIE_IMDB}":
                payload = [movie]
            elif path == "/v1/search":
                payload = [movie]
            else:
                raise ValueError(f"undeclared household fixture Radarr path: {path}")
            event("canonical", "radarr", path, query)
            return Fetch("ok", json.dumps(payload).encode())
        raise ValueError(f"undeclared household fixture canonical origin: {origin}")

    return fetch


def install() -> None:
    try:
        from catalog_worker import canonical
        from catalog_worker.canonical import Enricher
        from catalog_worker.collector import Collector
    except ImportError:
        return
    if getattr(Collector, "_household_fixture_installed", False):
        return
    default_fetch = canonical.fetch

    original_collector_init = Collector.__init__

    def collector_init(self, config, state, fetcher=None, *args, **kwargs):
        if fetcher is None:
            fetcher = provider_fetcher(state.provider)
        original_collector_init(self, config, state, fetcher, *args, **kwargs)

    original_enricher_init = Enricher.__init__

    def enricher_init(self, sources, *args, **kwargs):
        if args:
            if args[0] is default_fetch or args[0] is None:
                args = (canonical_fetcher(), *args[1:])
        else:
            fetcher = kwargs.get("fetcher", default_fetch)
            if fetcher is default_fetch or fetcher is None:
                kwargs["fetcher"] = canonical_fetcher()
        original_enricher_init(self, sources, *args, **kwargs)

    Collector.__init__ = collector_init
    Enricher.__init__ = enricher_init
    Collector._household_fixture_installed = True
    print("HOUSEHOLD_FIXTURE_INSTALLED", flush=True)


def _worker_command() -> bool:
    try:
        command = (
            Path("/proc/self/cmdline")
            .read_bytes()
            .replace(b"\0", b" ")
            .decode("utf-8", "replace")
        )
    except OSError:
        return True
    return "--status" not in command and (
        "catalog_worker.cli" in command or "anibridge-catalog-worker" in command
    )


if os.environ.get("HOUSEHOLD_FIXTURE") == "1" and _worker_command():
    install()
