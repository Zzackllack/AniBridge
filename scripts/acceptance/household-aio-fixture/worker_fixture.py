"""Closed upstream fixture for cold AIO catalog discovery.

Mounted read-only with the household acceptance overlay. It serves only the
declared synthetic provider and canonical responses, logs what was served, and
keeps the requested target cold behind a marker until the driver is ready.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from catalog_core.providers.transport import AdmissionDeferred, Fetch

sys.path.insert(0, "/query-pilot-acceptance")
import filmo_fixture  # noqa: E402

EVENTS = Path("/data/household-aio-fixture-events.jsonl")
CONTROL = Path("/fixture-control")

CONTROL_TV = {
    "path": "/anime/stream/control-show",
    "slug": "control-show",
    "title": "Control Show",
    "year": 2020,
    "tvdb": 123,
    "imdb": "tt9900200",
    "tmdb": 990200,
    "episodes": [
        {
            "native": 1,
            "canonical": 1,
            "title": "Control Pilot",
            "deu": "Kontrollpilot",
            "id": 990201,
        }
    ],
}
TARGET_TV = {
    "path": "/anime/stream/generated-client-fixture",
    "slug": "generated-client-fixture",
    "title": "Breaking Bad",
    "year": 2008,
    "tvdb": 81189,
    "imdb": "tt0903747",
    "tmdb": 1396,
    "episodes": [
        {"native": 1, "canonical": 2, "title": "Two", "deu": "Zwei", "id": 990102},
        {"native": 2, "canonical": 1, "title": "One", "deu": "Eins", "id": 990101},
    ],
}
COLD_TV = {
    "path": "/anime/stream/prowlarr-cold-show",
    "slug": "prowlarr-cold-show",
    "title": "Cold Prowlarr Show",
    "year": 2021,
    "tvdb": 456,
    "imdb": "tt9900456",
    "tmdb": 990456,
    "episodes": [
        {
            "native": 1,
            "canonical": 1,
            "title": "Cold Pilot",
            "deu": "Kalte Pilotfolge",
            "id": 990301,
        }
    ],
}

TARGET_MOVIE = {
    "path": filmo_fixture.MOVIE_PATH,
    "slug": filmo_fixture.MOVIE_PATH.rsplit("/", 1)[-1],
    "title": filmo_fixture.TITLE,
    "year": filmo_fixture.YEAR,
    "tmdb": int(filmo_fixture.TMDB_MOVIE_ID),
    "imdb": filmo_fixture.IMDB_ID,
    "detail": filmo_fixture.DETAIL_HTML,
}
CONTROL_MOVIE = {
    "path": "/movies/control-movie",
    "slug": "control-movie",
    "title": "Control Movie",
    "year": 2020,
    "tmdb": 999002,
    "imdb": "tt9990002",
    "detail": """<!doctype html><html><head><meta name="imdb" content="tt9990002"></head><body>
<div id="movie-detail-page" data-movie-id="41">
<h1>Control Movie</h1>
<dl><dt>Release Year</dt><dd>2020</dd></dl>
<div class="provider-rows"><div class="provider-row">
<span class="provider-row__lang">Deutsch / English</span>
<button data-provider-chip data-movie-link-id="41" aria-label="Byse">
<span class="provider-chip__metadata-tag">WEB</span>
<span class="provider-chip__metadata-tag">720p</span>
</button></div></div></div></body></html>""",
}
COLD_MOVIE = {
    "path": "/movies/prowlarr-cold-movie",
    "slug": "prowlarr-cold-movie",
    "title": "Cold Prowlarr Movie",
    "year": 2021,
    "tmdb": 999003,
    "imdb": "tt9990003",
    "detail": """<!doctype html><html><head><meta name="imdb" content="tt9990003"></head><body>
<div id="movie-detail-page" data-movie-id="43">
<h1>Cold Prowlarr Movie</h1>
<dl><dt>Release Year</dt><dd>2021</dd></dl>
<div class="provider-rows"><div class="provider-row">
<span class="provider-row__lang">Deutsch / English</span>
<button data-provider-chip data-movie-link-id="43" aria-label="Byse">
<span class="provider-chip__metadata-tag">WEB</span>
<span class="provider-chip__metadata-tag">720p</span>
</button></div></div></div></body></html>""",
}


def scenario() -> str:
    return os.environ.get("HOUSEHOLD_AIO_FIXTURE", "tv")


def _marker(name: str) -> bool:
    return (CONTROL / name).is_file()


def _event(
    kind: str,
    provider: str,
    path: str,
    query: dict | None,
    serve: bool,
    gate: str | None,
) -> None:
    record = {
        "at": round(time.time(), 3),
        "kind": kind,
        "provider": provider,
        "path": path,
        "served": serve,
    }
    if query:
        record["query"] = query
    if gate:
        record["gate"] = gate
    with EVENTS.open("a") as stream:
        stream.write(json.dumps(record, sort_keys=True) + "\n")


def _tv_titles() -> list[dict]:
    mode = scenario()
    if mode == "first-use":
        return [TARGET_TV]
    return [CONTROL_TV, TARGET_TV, COLD_TV]


def _canonical_aniworld_path(path: str) -> str:
    if path.startswith("/anime/") and not path.startswith("/anime/stream/"):
        return "/anime/stream/" + path[len("/anime/") :]
    return path


def aniworld_page(path: str) -> bytes | None:
    titles = _tv_titles()
    path = _canonical_aniworld_path(path)
    if path == "/animes":
        return (
            "<html><body>"
            + "".join(
                f'<a href="{item["path"]}">{item["title"]}</a>' for item in titles
            )
            + "</body></html>"
        ).encode()
    for item in titles:
        if path == item["path"]:
            return (
                f"<html><body><h1>{item['title']}</h1>"
                f'<a href="{item["path"]}/staffel-1">Season 1</a>'
                f'<span itemprop="startDate"><a href="https://aniworld.to/animes/jahr/{item["year"]}">{item["year"]}</a></span>'
                "</body></html>"
            ).encode()
        if path == f"{item['path']}/staffel-1":
            rows = "".join(
                f'<tr itemtype="http://schema.org/Episode">'
                f'<td><a href="{item["path"]}/staffel-1/episode-{episode["native"]}">'
                f"<strong>{episode['title']}</strong></a></td>"
                '<td><img class="flag" src="/img/flag/german.svg">'
                '<img class="flag" src="/img/flag/japanese-english.svg"></td>'
                "</tr>"
                for episode in item["episodes"]
            )
            return (
                f"<html><body><table><tbody>{rows}</tbody></table></body></html>"
            ).encode()
        for episode in item["episodes"]:
            if path == f"{item['path']}/staffel-1/episode-{episode['native']}":
                return (
                    "<html><body>"
                    '<h1 class="episode-title">'
                    f'<span class="episode-title__context">{item["title"]} &#183; Staffel 1 &#183; Episode {episode["native"]}</span>'
                    f'<span class="episode-title__main">{episode["title"]}</span>'
                    "</h1>"
                    '<button data-provider-name="VOE" data-play-url="/r?t=private" data-language-id="1"></button>'
                    '<button data-provider-name="VOE" data-play-url="/r?t=private" data-language-id="2"></button>'
                    "</body></html>"
                ).encode()
    if path == "/neue-episoden":
        return b'<html><body><div class="newEpisodeList"></div></body></html>'
    return None


def filmo_page(path: str) -> bytes | None:
    movies = (
        [TARGET_MOVIE]
        if scenario() == "first-use"
        else [CONTROL_MOVIE, TARGET_MOVIE, COLD_MOVIE]
    )
    if path == "/movies":
        return (
            "<!doctype html><html><head></head><body>"
            + "".join(
                f'<div class="movie-poster-grid-card"><a href="{movie["path"]}">{movie["title"]}</a></div>'
                for movie in movies
            )
            + "</body></html>"
        ).encode()
    for movie in movies:
        if path == movie["path"]:
            return movie["detail"].encode()
    return None


def _tv_gate(item: dict) -> str | None:
    if item is TARGET_TV:
        return "allow-tv-main"
    if item is COLD_TV:
        return "allow-tv-prowlarr"
    return None


def _movie_gate(item: dict) -> str | None:
    if item is TARGET_MOVIE:
        return "allow-movie-main"
    if item is COLD_MOVIE:
        return "allow-movie-prowlarr"
    return None


def provider_gate(provider: str, path: str) -> str | None:
    if provider == "aniworld.to":
        path = _canonical_aniworld_path(path)
        for item in _tv_titles():
            if path == item["path"] or path.startswith(item["path"] + "/"):
                return _tv_gate(item)
        return None
    if provider == "filmo.to":
        movies = (
            [TARGET_MOVIE]
            if scenario() == "first-use"
            else [CONTROL_MOVIE, TARGET_MOVIE, COLD_MOVIE]
        )
        for movie in movies:
            if path == movie["path"]:
                return _movie_gate(movie)
    return None


def _classify_canonical(host: str, path: str, query: dict) -> str | None:
    parts = set(path.casefold().split("/"))
    terms = {str(value).casefold() for value in query.values()}
    if host == "skyhook.sonarr.tv":
        targets = ((TARGET_TV, "allow-tv-main"), (COLD_TV, "allow-tv-prowlarr"))
    elif host == "api.radarr.video":
        targets = (
            (TARGET_MOVIE, "allow-movie-main"),
            (COLD_MOVIE, "allow-movie-prowlarr"),
        )
    else:
        return None
    for target, gate in targets:
        ids = {str(target[key]) for key in ("tvdb", "tmdb", "imdb") if key in target}
        if (
            parts & ids
            or terms & ids
            or any(target["title"].casefold() in term for term in terms)
        ):
            return gate
    return None


def provider_fetcher(provider: str):
    async def fetch(origin: str, path: str, **options) -> Fetch:
        query = options.get("query") or {}
        gate = provider_gate(provider, path)
        if gate and not _marker(gate):
            raise AdmissionDeferred(2)
        await options["before_request"]()
        _event("provider", provider, path, query, True, gate)
        if provider == "aniworld.to":
            body = aniworld_page(path)
        elif provider == "filmo.to":
            body = filmo_page(path)
        else:
            body = None
        if body is None:
            raise ValueError(
                f"undeclared household AIO fixture provider path: {provider} {path}"
            )
        return Fetch("ok", body)

    return fetch


def _series_rows() -> list[dict]:
    rows = []
    for item in _tv_titles():
        if (gate := _tv_gate(item)) and not _marker(gate):
            continue
        rows.append(
            {
                "tvdbId": item["tvdb"],
                "title": item["title"],
                "firstAired": f"{item['year']}-01-01",
                "year": item["year"],
                "imdbId": item["imdb"],
                "tmdbId": item["tmdb"],
            }
        )
    return rows


def _series_payload(item: dict, language: str) -> dict:
    episodes = []
    for episode in item["episodes"]:
        title = episode["title"] if language == "eng" else episode["deu"]
        episodes.append(
            {
                "seasonNumber": 1,
                "episodeNumber": episode["canonical"],
                "title": title,
                "tvdbId": episode["id"],
                "tvdbShowId": item["tvdb"],
                "metadataId": episode["id"],
                "metadataShowId": item["tvdb"],
            }
        )
    return {
        "tvdbId": item["tvdb"],
        "title": item["title"],
        "originalTitle": item["title"],
        "firstAired": f"{item['year']}-01-01",
        "year": item["year"],
        "imdbId": item["imdb"],
        "tmdbId": item["tmdb"],
        "metadataSource": "tvdb",
        "language": language,
        "episodes": episodes,
    }


def _movie_rows() -> list[dict]:
    movies = (
        [TARGET_MOVIE]
        if scenario() == "first-use"
        else [CONTROL_MOVIE, TARGET_MOVIE, COLD_MOVIE]
    )
    return [
        {
            "TmdbId": movie["tmdb"],
            "ImdbId": movie["imdb"],
            "Title": movie["title"],
            "OriginalTitle": movie["title"],
            "Year": movie["year"],
        }
        for movie in movies
        if not (gate := _movie_gate(movie)) or _marker(gate)
    ]


def canonical_fetcher():
    async def fetch(origin: str, path: str, **options) -> Fetch:
        query = options.get("query") or {}
        host = origin.split("://", 1)[-1]
        gate = _classify_canonical(host, path, query)
        if gate and not _marker(gate):
            raise AdmissionDeferred(2)
        await options["before_request"]()
        _event("canonical", host, path, query, True, gate)
        if host == "skyhook.sonarr.tv":
            if path == "/v2/tvdb/search":
                payload = _series_rows()
            else:
                parts = path.split("/")
                if (
                    len(parts) >= 5
                    and parts[1] == "v2"
                    and parts[2] == "tvdb"
                    and parts[3] == "shows"
                ):
                    language, external = parts[4], parts[5] if len(parts) > 5 else ""
                    item = next(
                        (row for row in _tv_titles() if str(row["tvdb"]) == external),
                        None,
                    )
                    if item is None:
                        raise ValueError(
                            f"undeclared household AIO Skyhook show: {path}"
                        )
                    payload = _series_payload(item, language)
                elif (
                    len(parts) >= 5
                    and parts[1] == "v1"
                    and parts[2] == "tvdb"
                    and parts[3] == "shows"
                ):
                    external = parts[5] if len(parts) > 5 else ""
                    item = next(
                        (row for row in _tv_titles() if str(row["tvdb"]) == external),
                        None,
                    )
                    if item is None:
                        raise ValueError(
                            f"undeclared household AIO Skyhook show: {path}"
                        )
                    payload = _series_payload(item, "eng")
                else:
                    raise ValueError(f"undeclared household AIO Skyhook path: {path}")
            return Fetch("ok", json.dumps(payload).encode())
        if host == "api.radarr.video":
            rows = _movie_rows()
            if path == "/v1/search":
                payload = rows
            elif path.startswith("/v1/movie/imdb/"):
                imdb = path.rsplit("/", 1)[-1]
                payload = [row for row in rows if row["ImdbId"] == imdb]
            elif path.startswith("/v1/movie/"):
                movie_id = path.rsplit("/", 1)[-1]
                match = next(
                    (row for row in rows if str(row["TmdbId"]) == movie_id), None
                )
                if match is None:
                    raise ValueError(f"undeclared household AIO Radarr movie: {path}")
                payload = match
            else:
                raise ValueError(f"undeclared household AIO Radarr path: {path}")
            return Fetch("ok", json.dumps(payload).encode())
        raise ValueError(f"undeclared household AIO canonical origin: {origin}")

    return fetch


def install() -> None:
    try:
        from catalog_worker import canonical
        from catalog_worker.canonical import Enricher
        from catalog_worker.collector import Collector
    except ImportError:
        return
    if getattr(Collector, "_household_aio_fixture_installed", False):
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
    Collector._household_aio_fixture_installed = True
    print("HOUSEHOLD_AIO_FIXTURE_INSTALLED", file=sys.stderr, flush=True)
