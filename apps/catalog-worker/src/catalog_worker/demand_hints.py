"""Resolve an unknown external ID into unverified title hints.

Hints only seed provider discovery and matching. They never create a canonical
mapping or descriptor. Malformed payloads, mismatches and ambiguity return no
hints; transient source failures defer to the parent runner.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING

from catalog_core.identity import validate_external_id
from catalog_core.json_codec import require
from catalog_core.providers.transport import AdmissionDeferred

from . import parent_evidence, radarr_movie_canonical
from .canonical import Enricher
from .canonical import titles as series_titles
from .canonical_failures import CanonicalUnavailable
from .movie_canonical import ORIGIN as TMDB_ORIGIN
from .movie_canonical import titles as movie_titles
from .radarr_movie_canonical import ORIGIN as RADARR_ORIGIN
from .state import State

if TYPE_CHECKING:
    from catalog_core.demand import Job

DEFERRED_SECONDS = 60


def _names(values: Iterable[str]) -> tuple[str, ...]:
    return tuple(name for name in dict.fromkeys(values) if name.strip())


def _prepare(enricher: Enricher, state: State) -> None:
    # Admission records durable quota in current_state; the shared counter also
    # needs every participating provider ledger even before its first tick.
    if state not in enricher.states:
        enricher.states.append(state)
    enricher.current_state = state


async def _tvdb_hints(enricher: Enricher, state: State, tvdb: str) -> tuple[str, ...]:
    if enricher.sources.get("tv", "skyhook") != "skyhook":
        return ()
    _prepare(enricher, state)
    # Sonarr v5 resolves a bare TVDB ID through the official-season show route,
    # not the text search endpoint (tvdb: prefixes are client-side parsing).
    payload = await enricher.request(
        "/v2/tvdb/shows/eng/" + tvdb + "/official", remember_hint=True
    )
    if not isinstance(payload, dict):
        return ()
    raw_id = payload.get("tvdbId")
    if type(raw_id) is not int or str(raw_id) != tvdb:
        return ()
    if payload.get("metadataSource") not in (None, "tvdb"):
        return ()
    parent = parent_evidence.compact(payload)
    return _names(parent["names"])


def _exact_search_id(item: dict, field: str, expected: str) -> bool:
    value = item.get(field)
    if field == "tmdbId":
        return type(value) is int and str(value) == expected
    return value == expected


async def _skyhook_identifier_hints(
    enricher: Enricher, state: State, term: str, field: str, expected: str
) -> tuple[str, ...]:
    if enricher.sources.get("tv", "skyhook") != "skyhook":
        return ()
    _prepare(enricher, state)
    payload = await enricher.request(
        "/v2/tvdb/search", {"term": term, "language": "eng"}
    )
    require(
        isinstance(payload, list) and len(payload) <= 1000, "invalid canonical search"
    )
    exact = [
        item
        for item in payload
        if isinstance(item, dict) and _exact_search_id(item, field, expected)
    ]
    parsed = series_titles(exact)
    if len(parsed) != 1:
        return ()
    return _names(parent_evidence.compact(exact[0])["names"])


async def _tmdb_movie_hints(
    enricher: Enricher, state: State, tmdb: str
) -> tuple[str, ...]:
    if enricher.sources.get("movie", "off") != "tmdb":
        return ()
    token = enricher.token
    if not isinstance(token, str) or not token:
        return ()
    _prepare(enricher, state)
    payload = await enricher.request(
        "/3/movie/" + tmdb, origin=TMDB_ORIGIN, bearer=token
    )
    candidates = movie_titles([payload])
    matches = [
        candidate
        for candidate in candidates
        if candidate.namespace == "tmdb-movie"
        and candidate.external_id == tmdb
        and candidate.kind == "movie"
    ]
    if len(matches) != 1:
        return ()
    return _names(matches[0].titles)


async def _radarr_movie_hints(
    enricher: Enricher, state: State, tmdb: str
) -> tuple[str, ...]:
    if enricher.sources.get("movie", "off") != "radarr":
        return ()
    _prepare(enricher, state)
    payload = await enricher.request(
        "/v1/movie/" + tmdb, origin=RADARR_ORIGIN, remember_hint=True
    )
    # Reuse the detail validator from the existing keyless movie adapter; its
    # public lookup performs an extra request that this one-request path forbids.
    candidate, _, movie_id = radarr_movie_canonical._movie(payload)
    if (
        str(movie_id) != tmdb
        or candidate.namespace != "tmdb-movie"
        or candidate.external_id != tmdb
        or candidate.kind != "movie"
    ):
        return ()
    return _names(candidate.titles)


async def _movie_imdb_hints(
    enricher: Enricher, state: State, imdb: str
) -> tuple[str, ...]:
    source = enricher.sources.get("movie", "off")
    if source == "tmdb":
        token = enricher.token
        if not isinstance(token, str) or not token:
            return ()
        _prepare(enricher, state)
        payload = await enricher.request(
            "/3/find/" + imdb,
            {"external_source": "imdb_id"},
            origin=TMDB_ORIGIN,
            bearer=token,
        )
        require(isinstance(payload, dict), "invalid movie find response")
        raw = payload.get("movie_results")
        candidates = movie_titles(raw)
        if len(candidates) != 1:
            return ()
        item = raw[0]
        if "imdb_id" in item and item["imdb_id"] != imdb:
            return ()
        return _names(candidates[0].titles)
    if source == "radarr":
        _prepare(enricher, state)
        payload = await enricher.request("/v1/movie/imdb/" + imdb, origin=RADARR_ORIGIN)
        matched = [
            item
            for item in radarr_movie_canonical._candidates(payload)
            if item[1] == imdb
        ]
        if len(matched) != 1:
            return ()
        candidate = matched[0][0]
        if candidate.namespace != "tmdb-movie" or candidate.kind != "movie":
            return ()
        return _names(candidate.titles)
    return ()


async def _resolve(enricher: Enricher, state: State, job: Job) -> tuple[str, ...]:
    ids = getattr(job, "ids", None)
    if not isinstance(ids, Mapping):
        return ()
    mode = getattr(job, "mode", None)
    if mode == "tvsearch":
        if "tvdb" in ids:
            tvdb = ids["tvdb"]
            if not isinstance(tvdb, str):
                return ()
            validate_external_id("tvdb", tvdb)
            return await _tvdb_hints(enricher, state, tvdb)
        if "imdb" in ids:
            imdb = ids["imdb"]
            if not isinstance(imdb, str):
                return ()
            validate_external_id("imdb", imdb)
            return await _skyhook_identifier_hints(
                enricher, state, "imdb:" + imdb, "imdbId", imdb
            )
        if "tmdb-tv" in ids:
            tmdb = ids["tmdb-tv"]
            if not isinstance(tmdb, str):
                return ()
            validate_external_id("tmdb-tv", tmdb)
            return await _skyhook_identifier_hints(
                enricher, state, "tmdb:" + tmdb, "tmdbId", tmdb
            )
        return ()
    if mode == "movie":
        if "tmdb-movie" in ids:
            tmdb = ids["tmdb-movie"]
            if not isinstance(tmdb, str):
                return ()
            validate_external_id("tmdb-movie", tmdb)
            source = enricher.sources.get("movie", "off")
            if source == "tmdb":
                return await _tmdb_movie_hints(enricher, state, tmdb)
            if source == "radarr":
                return await _radarr_movie_hints(enricher, state, tmdb)
            return ()
        if "imdb" in ids:
            imdb = ids["imdb"]
            if not isinstance(imdb, str):
                return ()
            validate_external_id("imdb", imdb)
            return await _movie_imdb_hints(enricher, state, imdb)
        return ()
    return ()


async def hints(enricher: Enricher, state: State, job: Job) -> tuple[str, ...]:
    """Return title hints for an unknown ID, or defer on transient failures."""
    async with enricher.lock:
        try:
            return await _resolve(enricher, state, job)
        except CanonicalUnavailable as exc:
            if exc.reason == "not_found":
                return ()
            raise AdmissionDeferred(
                exc.retry_after if exc.retry_after is not None else DEFERRED_SECONDS
            ) from None
        except TimeoutError, OSError:
            raise AdmissionDeferred(DEFERRED_SECONDS) from None
        except ValueError:
            return ()
