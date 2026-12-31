"""Test-only upstream fixture for the household benchmark and acceptance run.

Mounted read-only through a compose override, never copied into an image. It
intercepts only the collector's provider and canonical HTTP fetcher boundary;
real collector scheduling, parser children, priority queue, publication and
Torznab API code all run unchanged. Every request is closed to a synthetic
response and logged as one JSON line with the HOUSEHOLD_FIXTURE_EVENT prefix.

The default fixture is the original two-title acceptance fixture. Extended
benchmarks opt in to the additional ``known-show`` and ``mapped-show`` titles
and to deterministic hold points under /control. Production images never see
this module.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

PREFIX = "HOUSEHOLD_FIXTURE_EVENT "
SCENARIOS = os.environ.get("HOUSEHOLD_FIXTURE_SCENARIOS") == "1"
GATED = SCENARIOS and os.environ.get("HOUSEHOLD_FIXTURE_GATES") == "1"
CONTROL = Path("/control")
GATE_TIMEOUT_S = 180.0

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

SHOWS = {
    TV_SLUG: {
        "title": TV_SHOW,
        "year": TV_YEAR,
        "tvdb": TVDB_ID,
        "imdb": TV_IMDB,
        "tmdb": TV_TMDB,
        "episode_title": TV_EPISODE_TITLE,
        "episode_de": "Eins",
        "episode_id": TV_EPISODE_ID,
    },
    "known-show": {
        "title": "Known Show",
        "year": 2021,
        "tvdb": 124,
        "imdb": "tt9900003",
        "tmdb": 990003,
        "episode_title": "Pilot",
        "episode_de": "Folge Eins",
        "episode_id": 990102,
    },
    "mapped-show": {
        "title": "Mapped Show",
        "year": 2022,
        "tvdb": 125,
        "imdb": "tt9900004",
        "tmdb": 990004,
        "episode_title": "Start",
        "episode_de": "Anfang",
        "episode_id": 990103,
    },
}
if not SCENARIOS:
    SHOWS = {TV_SLUG: SHOWS[TV_SLUG]}
SHOW_ORDER = ("example-show", "known-show", "mapped-show")
SHOWS_BY_TVDB = {str(item["tvdb"]): (slug, item) for slug, item in SHOWS.items()}


def _env_ms(name: str) -> float:
    try:
        return max(0.0, float(os.environ.get(name, "0"))) / 1000.0
    except ValueError:
        return 0.0


def _emit(record: dict) -> None:
    print(PREFIX + json.dumps(record, sort_keys=True), flush=True)


def _admission_event(
    kind: str, provider: str, path: str, query: dict | None, started: float
) -> None:
    record = {
        "at": round(started, 3),
        "started": round(started, 3),
        "duration_ms": 0.0,
        "kind": f"{kind}_start",
        "provider": provider,
        "path": path,
    }
    if query:
        record["query"] = query
    _emit(record)


def _event(
    kind: str,
    provider: str,
    path: str,
    query: dict | None,
    started: float,
    *,
    outcome: str = "ok",
) -> None:
    finished = time.time()
    record = {
        "at": round(finished, 3),
        "started": round(started, 3),
        "duration_ms": round((finished - started) * 1000, 1),
        "kind": kind,
        "provider": provider,
        "path": path,
        "outcome": outcome,
    }
    if query:
        record["query"] = query
    _emit(record)


def _gate_tag(provider: str, path: str) -> str | None:
    if not GATED:
        return None
    if provider in ("aniworld.to", "s.to") and path in ("/animes", "/serien"):
        return "listing"
    if provider == "filmo.to" and path == "/movies":
        return "listing"
    if provider == "aniworld.to" and path == "/anime/known-show":
        return "title-known"
    if provider == "s.to" and path == "/serie/known-show":
        return "title-known"
    if provider in ("aniworld.to", "s.to"):
        prefix = (
            "/anime/mapped-show/"
            if provider == "aniworld.to"
            else "/serie/mapped-show/"
        )
        if path.startswith(prefix) and ("/episode-" in path or "/film-" in path):
            return "offers-mapped"
    return None


async def _hold(tag: str, provider: str) -> None:
    """Publish a seen marker and wait until the host releases this hold point."""
    try:
        CONTROL.mkdir(parents=True, exist_ok=True)
        marker = CONTROL / f"seen-{tag}-{provider}"
        if not marker.exists():
            marker.write_text(str(time.time()))
        blocker = CONTROL / f"release-{tag}"
        deadline = time.monotonic() + GATE_TIMEOUT_S
        while not blocker.exists():
            if time.monotonic() >= deadline:
                raise ValueError(f"household fixture gate timeout: {tag}/{provider}")
            await asyncio.sleep(0.02)
    except OSError as exc:
        raise ValueError(f"household fixture control unavailable: {exc}") from None


def _show_page(slug: str, provider: str) -> bytes:
    show = SHOWS[slug]
    if provider == "aniworld.to":
        if slug == TV_SLUG:
            return (
                f"<html><body><h1>{show['title']}</h1>"
                f'<a href="/anime/stream/{slug}/staffel-1">Season 1</a>'
                f'<span itemprop="startDate"><a href="https://aniworld.to/animes/jahr/{show["year"]}">{show["year"]}</a></span>'
                "</body></html>"
            ).encode()
        return (
            f"<html><body><h1>{show['title']}</h1>"
            f'<a href="/anime/stream/{slug}/staffel-1">Season 1</a>'
            f'<span itemprop="startDate"><a href="https://aniworld.to/animes/jahr/{show["year"]}">{show["year"]}</a></span>'
            "</body></html>"
        ).encode()
    return (
        f"<html><body><h1>{show['title']}</h1>"
        f'<a href="/jahr/{show["year"]}">{show["year"]}</a>'
        f'<a href="/serie/{slug}/staffel-1">Season 1</a>'
        "</body></html>"
    ).encode()


def aniworld_page(path: str) -> bytes | None:
    if path == "/animes":
        links = "".join(
            f'<a href="/anime/stream/{slug}">{SHOWS[slug]["title"]}</a>'
            for slug in SHOW_ORDER
            if slug in SHOWS
        )
        return f"<html><body>{links}</body></html>".encode()
    if path.startswith("/anime/") and path.count("/") == 2:
        slug = path.rsplit("/", 1)[1]
        if slug in SHOWS:
            return _show_page(slug, "aniworld.to")
    if path.startswith("/anime/") and path.endswith("/staffel-1"):
        slug = path.split("/")[2]
        if slug in SHOWS:
            return (
                f'<html><body><a href="/anime/stream/{slug}/staffel-1/episode-1">'
                f"{SHOWS[slug]['episode_title']}</a></body></html>"
            ).encode()
    if path.startswith("/anime/") and path.endswith("/staffel-1/episode-1"):
        slug = path.split("/")[2]
        if slug in SHOWS:
            show = SHOWS[slug]
            return (
                "<html><body>"
                '<h1 class="episode-title">'
                f'<span class="episode-title__context">{show["title"]} &#183; Staffel 1 &#183; Episode 1</span>'
                f'<span class="episode-title__main">{show["episode_title"]}</span>'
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
        links = "".join(
            f'<a href="/serie/{slug}">{SHOWS[slug]["title"]}</a>'
            for slug in SHOW_ORDER
            if slug in SHOWS
        )
        return f"<html><body>{links}</body></html>".encode()
    if path.startswith("/serie/") and path.count("/") == 2:
        slug = path.rsplit("/", 1)[1]
        if slug in SHOWS:
            return _show_page(slug, "s.to")
    if path.startswith("/serie/") and path.endswith("/staffel-1"):
        slug = path.split("/")[2]
        if slug in SHOWS:
            return (
                f'<html><body><a href="/serie/{slug}/staffel-1/episode-1">'
                f"{SHOWS[slug]['episode_title']}</a></body></html>"
            ).encode()
    if path.startswith("/serie/") and path.endswith("/staffel-1/episode-1"):
        slug = path.split("/")[2]
        if slug in SHOWS:
            show = SHOWS[slug]
            return (
                f"<html><body><h1>{show['title']}</h1>"
                f"<h2>S01E01: {show['episode_title']}</h2>"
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
        started = time.time()
        query = options.get("query") or {}
        _admission_event("provider", provider, path, query, started)
        outcome = "error"
        try:
            tag = _gate_tag(provider, path)
            if tag:
                await _hold(tag, provider)
            latency = _env_ms("HOUSEHOLD_FIXTURE_PROVIDER_LATENCY_MS")
            if tag == "listing":
                latency += _env_ms("HOUSEHOLD_FIXTURE_LISTING_LATENCY_MS")
            if latency:
                await asyncio.sleep(latency)
            body = {
                "aniworld.to": aniworld_page,
                "s.to": sto_page,
                "filmo.to": filmo_page,
            }[provider](path)
            if body is None:
                raise ValueError(
                    f"undeclared household fixture provider path: {provider} {path}"
                )
            outcome = "ok"
            return Fetch("ok", body)
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            # Every admitted request emits once with its terminal outcome.
            _event("provider", provider, path, query, started, outcome=outcome)

    return fetch


def _tv_row(show: dict) -> dict:
    return {
        "tvdbId": show["tvdb"],
        "title": show["title"],
        "firstAired": f"{show['year']}-01-01",
        "year": show["year"],
        "imdbId": show["imdb"],
        "tmdbId": show["tmdb"],
    }


def _episode(show: dict, language: str) -> dict:
    return {
        "seasonNumber": 1,
        "episodeNumber": 1,
        "title": show["episode_de"] if language == "deu" else show["episode_title"],
        "tvdbId": show["episode_id"],
        "tvdbShowId": show["tvdb"],
    }


def canonical_fetcher():
    from catalog_core.providers.transport import Fetch

    movie = {
        "TmdbId": MOVIE_TMDB,
        "ImdbId": MOVIE_IMDB,
        "Title": MOVIE_TITLE,
        "OriginalTitle": MOVIE_TITLE,
        "Year": MOVIE_YEAR,
    }

    async def fetch(origin: str, path: str, **options) -> Fetch:
        await options["before_request"]()
        started = time.time()
        query = options.get("query") or {}
        host = origin.split("://", 1)[-1]
        provider_name = (
            "skyhook"
            if host == "skyhook.sonarr.tv"
            else "radarr"
            if host == "api.radarr.video"
            else host
        )
        _admission_event("canonical", provider_name, path, query, started)
        outcome = "error"
        try:
            if host == "skyhook.sonarr.tv":
                if path == "/v2/tvdb/search":
                    term = str(query.get("term", "")).strip().casefold()
                    matches = []
                    for slug in SHOW_ORDER:
                        if slug not in SHOWS:
                            continue
                        show = SHOWS[slug]
                        names = {show["title"].casefold(), slug}
                        if (
                            term in names
                            or term == "imdb:" + show["imdb"].casefold()
                            or term == "tmdb:" + str(show["tmdb"])
                        ):
                            matches.append(_tv_row(show))
                    payload = matches
                elif path.startswith("/v2/tvdb/shows/") and path.endswith("/official"):
                    parts = path.split("/")
                    if len(parts) >= 7 and parts[2] == "tvdb" and parts[3] == "shows":
                        language, external = parts[4], parts[5]
                        found = SHOWS_BY_TVDB.get(external)
                        if not found or language not in ("eng", "deu"):
                            raise ValueError(
                                f"undeclared household fixture Skyhook path: {path}"
                            )
                        _, show = found
                        row = _tv_row(show)
                        payload = {
                            **row,
                            "originalTitle": show["title"],
                            "metadataSource": "tvdb",
                            "language": language,
                            "episodes": [
                                {
                                    **_episode(show, language),
                                    "metadataId": show["episode_id"],
                                    "metadataShowId": show["tvdb"],
                                }
                            ],
                        }
                    else:
                        raise ValueError(
                            f"undeclared household fixture Skyhook path: {path}"
                        )
                elif path.startswith("/v1/tvdb/shows/en/"):
                    external = path.rsplit("/", 1)[1]
                    found = SHOWS_BY_TVDB.get(external)
                    if not found:
                        raise ValueError(
                            f"undeclared household fixture Skyhook path: {path}"
                        )
                    _, show = found
                    payload = {
                        **_tv_row(show),
                        "originalTitle": show["title"],
                        "episodes": [_episode(show, "eng")],
                    }
                else:
                    raise ValueError(
                        f"undeclared household fixture Skyhook path: {path}"
                    )
                if _env_ms("HOUSEHOLD_FIXTURE_CANONICAL_LATENCY_MS"):
                    await asyncio.sleep(
                        _env_ms("HOUSEHOLD_FIXTURE_CANONICAL_LATENCY_MS")
                    )
                outcome = "ok"
                return Fetch("ok", json.dumps(payload).encode())
            if host == "api.radarr.video":
                if path == f"/v1/movie/{MOVIE_TMDB}":
                    payload = movie
                elif path == f"/v1/movie/imdb/{MOVIE_IMDB}":
                    payload = [movie]
                elif path == "/v1/search":
                    payload = [movie]
                else:
                    raise ValueError(
                        f"undeclared household fixture Radarr path: {path}"
                    )
                if _env_ms("HOUSEHOLD_FIXTURE_CANONICAL_LATENCY_MS"):
                    await asyncio.sleep(
                        _env_ms("HOUSEHOLD_FIXTURE_CANONICAL_LATENCY_MS")
                    )
                outcome = "ok"
                return Fetch("ok", json.dumps(payload).encode())
            raise ValueError(f"undeclared household fixture canonical origin: {origin}")
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            _event("canonical", provider_name, path, query, started, outcome=outcome)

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
