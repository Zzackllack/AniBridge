from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence
import re
import threading
import time
import unicodedata
from urllib.parse import urlencode

from bs4 import BeautifulSoup  # type: ignore
from loguru import logger

from app.config import (
    ANIWORLD_BASE_URL,
    SPECIALS_MATCH_CONFIDENCE_THRESHOLD,
    SPECIALS_METADATA_CACHE_TTL_MINUTES,
    SPECIALS_METADATA_ENABLED,
    SPECIALS_METADATA_TIMEOUT_SECONDS,
)
from app.utils.http_client import get as http_get

# Films are /anime/<slug>/staffel-0/episode-<n> since AniWorld's redesign
# (December 2026), and were /anime/stream/<slug>/filme/film-<n> before it.
_FILM_PATH_RE = re.compile(r"/(?:filme/film|staffel-0/episode)-(\d+)")
# Redesigned episode rows link through an onclick handler, not an anchor.
_ROW_ONCLICK_URL_RE = re.compile(r"""window\.location\s*=\s*['"]([^'"]+)['"]""")
_PART_NUMBER_RE = re.compile(r"\b(?:part|teil)\s*(\d+)\b", re.IGNORECASE)

_DEFAULT_TIMEOUT_SECONDS = max(1.0, float(SPECIALS_METADATA_TIMEOUT_SECONDS))
_CACHE_TTL_SECONDS = max(0, int(SPECIALS_METADATA_CACHE_TTL_MINUTES)) * 60
_CACHE_MAX_ENTRIES = 512

# Keep title overlap as the primary signal, with Jaccard/containment as stabilizers.
_TITLE_SCORE_WEIGHT_OVERLAP = 0.55
_TITLE_SCORE_WEIGHT_JACCARD = 0.25
_TITLE_SCORE_WEIGHT_CONTAINMENT = 0.20
# Matching part numbers strongly increases confidence for multi-part specials.
_TITLE_SCORE_PART_MATCH_BONUS = 0.30
_TITLE_SCORE_PART_MISMATCH_PENALTY = 0.30

_TVDB_RESOLVE_MIN_CONFIDENCE = 0.45
_QUERY_EPISODE_THRESHOLD_OFFSET = 0.10
_ENTRY_PICK_THRESHOLD_OFFSET = 0.15

_CACHE_LOCK = threading.Lock()
_SKYHOOK_SEARCH_CACHE: Dict[str, tuple[float, List[Dict[str, Any]]]] = {}
_SKYHOOK_SHOW_CACHE: Dict[int, tuple[float, Dict[str, Any]]] = {}
_ANIWORLD_SPECIALS_CACHE: Dict[str, tuple[float, List["AniworldSpecialEntry"]]] = {}

_SKYHOOK_SEARCH_URL = "https://skyhook.sonarr.tv/v1/tvdb/search/en/"
_SKYHOOK_SHOW_URL = "https://skyhook.sonarr.tv/v1/tvdb/shows/en/{tvdb_id}"


def _prune_ttl_cache_unlocked(cache: Dict[Any, tuple[float, Any]]) -> None:
    """Prune expired entries and enforce max cache size for a TTL cache."""
    if not cache:
        return
    now = time.time()
    if _CACHE_TTL_SECONDS > 0:
        expired = [
            key
            for key, (stored_at, _payload) in cache.items()
            if now - stored_at > _CACHE_TTL_SECONDS
        ]
        for key in expired:
            cache.pop(key, None)
    if len(cache) <= _CACHE_MAX_ENTRIES:
        return
    overflow = len(cache) - _CACHE_MAX_ENTRIES
    for key, _record in sorted(cache.items(), key=lambda item: item[1][0])[:overflow]:
        cache.pop(key, None)


@dataclass(frozen=True)
class SpecialIds:
    """Optional external identifiers used to resolve show metadata."""

    tvdbid: Optional[int] = None
    tmdbid: Optional[int] = None
    imdbid: Optional[str] = None
    rid: Optional[int] = None
    tvmazeid: Optional[int] = None


@dataclass(frozen=True)
class AniworldSpecialEntry:
    film_index: int
    episode_id: Optional[int]
    episode_season_id: Optional[int]
    href: str
    title_de: str
    title_alt: str
    tags: tuple[str, ...]

    @property
    def combined_title(self) -> str:
        """
        Combine the German and alternate titles into a single title string.

        Joins `title_de` and `title_alt` with a single space, omitting any empty parts and trimming surrounding whitespace.

        Returns:
            str: The concatenated title formed from `title_de` and `title_alt`, or the non-empty title if only one is present.
        """
        return " ".join(p for p in [self.title_de, self.title_alt] if p).strip()


@dataclass(frozen=True)
class SkyHookEpisode:
    season_number: int
    episode_number: int
    title: str


@dataclass(frozen=True)
class SpecialEpisodeMapping:
    """Mapping between AniWorld source episode coordinates and Sonarr alias coordinates."""

    source_season: int
    source_episode: int
    alias_season: int
    alias_episode: int
    metadata_title: str
    metadata_tvdb_id: int


def _as_int(raw: object) -> Optional[int]:
    """
    Convert an arbitrary value to an integer when possible.

    Returns:
        The integer parsed from `raw`, or `None` if `raw` is `None`, an empty string after stripping, or cannot be parsed as an integer.
    """
    try:
        if raw is None:
            return None
        value = str(raw).strip()
        if not value:
            return None
        return int(value)
    except TypeError, ValueError:
        return None


def _normalize_text(value: str) -> str:
    """
    Normalize a text string for comparison by removing diacritics, normalizing quotes/brackets, and collapsing non-alphanumeric characters to spaces.

    Parameters:
        value (str): Input text to normalize; None or empty string is treated as empty.

    Returns:
        str: Lowercased, trimmed string with combining diacritics removed, straightened single quotes, brackets replaced with spaces, and any runs of non-alphanumeric characters replaced by single spaces.
    """
    normalized = unicodedata.normalize("NFKD", value or "")
    normalized = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    normalized = normalized.replace("’", "'").replace("`", "'")
    normalized = normalized.replace("[", " ").replace("]", " ")
    normalized = re.sub(r"[^a-zA-Z0-9]+", " ", normalized)
    return normalized.lower().strip()


def _tokenize(value: str) -> List[str]:
    """
    Normalize the input text and return non-empty space-separated tokens.

    Returns:
        List[str]: A list of normalized, lowercase tokens extracted from the input; returns an empty list if the input is empty or produces no tokens.
    """
    normalized = _normalize_text(value)
    if not normalized:
        return []
    return [token for token in normalized.split(" ") if token]


def _part_numbers(value: str) -> set[int]:
    """
    Extracts integer part numbers from a text string.

    Parameters:
        value (str): Text to scan for part indicators (e.g., "Part 2", "Teil 3").

    Returns:
        set[int]: A set of integers found in the text; empty if no part numbers are present.
    """
    return {int(match) for match in _PART_NUMBER_RE.findall(value or "")}


def _title_score(left: str, right: str) -> float:
    """
    Compute a similarity score between two title strings.

    The score (clamped to the range 0.0–1.0) combines token overlap, Jaccard similarity,
    a containment measure, and alignment of numeric "part" indicators (adds bonus
    when part numbers match, subtracts when disjoint).

    Parameters:
        left (str): First title to compare.
        right (str): Second title to compare.

    Returns:
        float: Similarity score in the range 0.0 to 1.0, where higher values indicate
        greater similarity.
    """
    left_tokens = set(_tokenize(left))
    right_tokens = set(_tokenize(right))
    if not left_tokens or not right_tokens:
        return 0.0

    left_n = _normalize_text(left)
    right_n = _normalize_text(right)
    if not left_n or not right_n:
        return 0.0

    intersection = left_tokens & right_tokens
    # Asymmetric on purpose: we score how much of `left` is covered by `right`.
    overlap = len(intersection) / max(1, len(left_tokens))
    jaccard = len(intersection) / max(1, len(left_tokens | right_tokens))
    containment = 1.0 if (left_n in right_n or right_n in left_n) else 0.0

    score = (
        (_TITLE_SCORE_WEIGHT_OVERLAP * overlap)
        + (_TITLE_SCORE_WEIGHT_JACCARD * jaccard)
        + (_TITLE_SCORE_WEIGHT_CONTAINMENT * containment)
    )

    left_parts = _part_numbers(left_n)
    right_parts = _part_numbers(right_n)
    if left_parts and right_parts:
        if left_parts == right_parts:
            score += _TITLE_SCORE_PART_MATCH_BONUS
        elif left_parts.isdisjoint(right_parts):
            score -= _TITLE_SCORE_PART_MISMATCH_PENALTY

    return max(0.0, min(1.0, score))


def _film_rows(soup: BeautifulSoup) -> List[Any]:
    """Return the season 0 table rows of either page layout."""
    season_zero = soup.find("tbody", id="season0")
    if season_zero is not None:
        return season_zero.find_all("tr")
    return soup.find_all("tr", class_="episode-row")


def _film_href(row: Any) -> str:
    """Return a row's film link, from its anchor or its onclick handler."""
    link_tag = row.find("a", href=_FILM_PATH_RE)
    if link_tag is not None:
        return str(link_tag.get("href") or "").strip()
    match = _ROW_ONCLICK_URL_RE.search(str(row.get("onclick") or ""))
    return match.group(1).strip() if match else ""


def parse_filme_entries(html_text: str) -> List[AniworldSpecialEntry]:
    """
    Parse AniWorld's season 0 ("Filme") HTML and extract its special entries.

    Supports the redesigned page (``tr.episode-row`` rows linking to
    ``/staffel-0/episode-<n>``) and the earlier one (``tbody#season0`` rows
    linking to ``/filme/film-<n>``).

    Parameters:
        html_text (str): HTML content of an AniWorld season 0 page.

    Returns:
        list[AniworldSpecialEntry]: The season 0 entries, sorted by film_index. Empty if the page has no season 0 table.
    """
    soup = BeautifulSoup(html_text, "html.parser")

    entries: List[AniworldSpecialEntry] = []
    for row in _film_rows(soup):
        href = _film_href(row)
        film_match = _FILM_PATH_RE.search(href)
        if film_match is None:
            continue
        film_index = int(film_match.group(1))

        title_td = row.find("td", class_="seasonEpisodeTitle") or row.find(
            "td", class_="episode-title-cell"
        )
        title_de = ""
        title_alt = ""
        if title_td is not None:
            strong = title_td.find("strong")
            span = title_td.find("span")
            title_de = (strong.get_text(" ", strip=True) if strong else "").strip()
            title_alt = (span.get_text(" ", strip=True) if span else "").strip()

        tag_source = " ".join(part for part in [title_de, title_alt] if part)
        tags = tuple(
            sorted(
                {
                    match.strip()
                    for match in re.findall(r"\[([^\]]+)\]", tag_source)
                    if match.strip()
                }
            )
        )

        entries.append(
            AniworldSpecialEntry(
                film_index=film_index,
                episode_id=_as_int(row.get("data-episode-id")),
                episode_season_id=_as_int(row.get("data-episode-season-id")),
                href=href,
                title_de=title_de,
                title_alt=title_alt,
                tags=tags,
            )
        )

    entries.sort(key=lambda entry: entry.film_index)
    return entries


def _get_cached_entries(slug: str) -> Optional[List[AniworldSpecialEntry]]:
    """
    Return the cached list of AniworldSpecialEntry objects for the given slug if a fresh cache entry exists.

    If caching is disabled (TTL <= 0), no entry exists, or the stored entry has expired, this function returns None. Expired entries are removed from the cache. Access and mutation of the cache are performed in a thread-safe manner.

    Returns:
        The cached List[AniworldSpecialEntry] for `slug` if present and not expired, `None` otherwise.
    """
    if _CACHE_TTL_SECONDS <= 0:
        return None
    with _CACHE_LOCK:
        _prune_ttl_cache_unlocked(_ANIWORLD_SPECIALS_CACHE)
        record = _ANIWORLD_SPECIALS_CACHE.get(slug)
        if record is None:
            return None
        _stored_at, payload = record
        return payload


def _set_cached_entries(slug: str, entries: List[AniworldSpecialEntry]) -> None:
    """
    Cache the provided AniWorld special entries for a given series slug using the module TTL.

    If the cache TTL is disabled (<= 0) this is a no-op. Otherwise stores a tuple of (timestamp, entries) in the internal AniWorld specials cache under the given slug.

    Parameters:
        slug (str): AniWorld series slug used as cache key.
        entries (List[AniworldSpecialEntry]): List of parsed special entries to cache.
    """
    if _CACHE_TTL_SECONDS <= 0:
        return
    with _CACHE_LOCK:
        _ANIWORLD_SPECIALS_CACHE[slug] = (time.time(), entries)
        _prune_ttl_cache_unlocked(_ANIWORLD_SPECIALS_CACHE)


def fetch_filme_entries(
    slug: str,
    *,
    base_url: str = ANIWORLD_BASE_URL,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> List[AniworldSpecialEntry]:
    """
    Fetch and parse AniWorld "Filme" (specials) entries for a show slug, using an in-memory cache.

    Parameters:
        slug (str): AniWorld show slug used to build the film list URL.
        base_url (str): Base AniWorld URL; used to construct the request endpoint.
        timeout_seconds (float): Request timeout in seconds.

    Returns:
        List[AniworldSpecialEntry]: Parsed list of specials for the given slug; may be empty.

    Raises:
        HTTPError: If the HTTP request completes with a non-success status.
        Exception: Propagates other network or parsing-related exceptions.
    """
    cached = _get_cached_entries(slug)
    if cached is not None:
        return cached

    url = f"{base_url.rstrip('/')}/anime/{slug}/staffel-0"
    response = http_get(url, timeout=timeout_seconds)
    if response.status_code == 404:
        _set_cached_entries(slug, [])
        return []
    response.raise_for_status()
    entries = parse_filme_entries(response.text)
    _set_cached_entries(slug, entries)
    return entries


def _get_skyhook_cached_search(term: str) -> Optional[List[Dict[str, Any]]]:
    """
    Retrieve cached SkyHook search results for the given search term if a valid cache entry exists.

    Parameters:
        term (str): SkyHook search term used as the cache key.

    Returns:
        list[dict]: Cached list of SkyHook result payloads for the term if present and not expired.
        `None` if caching is disabled, no entry exists, or the entry has expired.
    """
    if _CACHE_TTL_SECONDS <= 0:
        return None
    with _CACHE_LOCK:
        _prune_ttl_cache_unlocked(_SKYHOOK_SEARCH_CACHE)
        record = _SKYHOOK_SEARCH_CACHE.get(term)
        if record is None:
            return None
        _stored_at, payload = record
        return payload


def _set_skyhook_cached_search(term: str, payload: List[Dict[str, Any]]) -> None:
    """
    Cache the SkyHook search results for a given search term if caching is enabled.

    Parameters:
        term (str): Normalized search term used as the cache key.
        payload (List[Dict[str, Any]]): The search result payload to store.
    """
    if _CACHE_TTL_SECONDS <= 0:
        return
    with _CACHE_LOCK:
        _SKYHOOK_SEARCH_CACHE[term] = (time.time(), payload)
        _prune_ttl_cache_unlocked(_SKYHOOK_SEARCH_CACHE)


def _get_skyhook_cached_show(tvdb_id: int) -> Optional[Dict[str, Any]]:
    """
    Retrieve a cached SkyHook show payload for the given TVDB ID if present and within the cache TTL.

    Checks the in-memory SkyHook show cache and returns the stored payload when it exists and has not expired; expired entries are removed.

    Returns:
        The cached show payload as a dict if present and not expired, `None` otherwise.
    """
    if _CACHE_TTL_SECONDS <= 0:
        return None
    with _CACHE_LOCK:
        _prune_ttl_cache_unlocked(_SKYHOOK_SHOW_CACHE)
        record = _SKYHOOK_SHOW_CACHE.get(tvdb_id)
        if record is None:
            return None
        _stored_at, payload = record
        return payload


def _set_skyhook_cached_show(tvdb_id: int, payload: Dict[str, Any]) -> None:
    """
    Store a SkyHook show payload in the in-memory cache for a given TVDB ID.

    Parameters:
        tvdb_id (int): TVDB identifier used as the cache key.
        payload (dict): SkyHook show payload to cache.

    Notes:
        If caching is disabled via configuration (cache TTL <= 0), this function does nothing.
    """
    if _CACHE_TTL_SECONDS <= 0:
        return
    with _CACHE_LOCK:
        _SKYHOOK_SHOW_CACHE[tvdb_id] = (time.time(), payload)
        _prune_ttl_cache_unlocked(_SKYHOOK_SHOW_CACHE)


def _skyhook_search(term: str, timeout_seconds: float) -> List[Dict[str, Any]]:
    """
    Search SkyHook for a given term and return the raw result objects.

    Performs a case-insensitive, trimmed search for `term`, uses a short-lived in-memory cache keyed by the normalized term, and returns the parsed list of result objects.

    Parameters:
        term (str): Search term to query SkyHook. Empty or whitespace-only terms yield an empty list.
        timeout_seconds (float): Request timeout in seconds.

    Returns:
        List[Dict[str, Any]]: A list of result payload dictionaries returned by SkyHook (non-dict items are discarded).
    """
    normalized_term = term.strip().lower()
    if not normalized_term:
        return []
    cached = _get_skyhook_cached_search(normalized_term)
    if cached is not None:
        return cached

    query = urlencode({"term": normalized_term})
    url = f"{_SKYHOOK_SEARCH_URL}?{query}"
    response = http_get(url, timeout=timeout_seconds)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, list):
        return []
    results: List[Dict[str, Any]] = [item for item in payload if isinstance(item, dict)]
    _set_skyhook_cached_search(normalized_term, results)
    return results


def _skyhook_show(tvdb_id: int, timeout_seconds: float) -> Optional[Dict[str, Any]]:
    """
    Fetch the SkyHook show payload for a TVDB show ID, using an in-memory cache to avoid repeated requests.

    Parameters:
        tvdb_id (int): TVDB identifier of the show to fetch.
        timeout_seconds (float): HTTP request timeout in seconds.

    Returns:
        dict: The SkyHook show payload when available.
        None: If the response is not a valid mapping or no payload could be obtained.
    """
    cached = _get_skyhook_cached_show(tvdb_id)
    if cached is not None:
        return cached

    url = _SKYHOOK_SHOW_URL.format(tvdb_id=tvdb_id)
    response = http_get(url, timeout=timeout_seconds)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        return None
    _set_skyhook_cached_show(tvdb_id, payload)
    return payload


def _resolve_tvdb_id(
    *,
    ids: SpecialIds,
    series_title: str,
    query: str,
    timeout_seconds: float,
) -> Optional[int]:
    """
    Resolve a TVDB ID for a series using provided identifiers or SkyHook searches.

    Attempts resolution in this order: 1) return `ids.tvdbid` if present; 2) query SkyHook by TMDB/IMDB identifiers; 3) search SkyHook by title (prefers the best title match). Title-based matches require a confidence score of at least 0.45.

    Parameters:
        ids (SpecialIds): Optional identifier inputs (tvdbid, tmdbid, imdbid, ...).
        series_title (str): Canonical series title used for title-based matching.
        query (str): Alternate query string (e.g., user-provided or episode query) used if title matching is needed.
        timeout_seconds (float): HTTP timeout to use for SkyHook requests.

    Returns:
        int | None: The resolved TVDB ID if found, `None` otherwise.
    """
    if ids.tvdbid and ids.tvdbid > 0:
        return ids.tvdbid

    id_terms: List[str] = []
    if ids.tmdbid and ids.tmdbid > 0:
        id_terms.append(f"tmdb:{ids.tmdbid}")
    imdb = (ids.imdbid or "").strip()
    if imdb:
        id_terms.append(f"imdb:{imdb}")
    # rid/tvmazeid are accepted by Torznab clients, but SkyHook lookup uses
    # tvdb/tmdb/imdb prefixes. Keep these as no-op inputs for now.
    for term in id_terms:
        try:
            candidates = _skyhook_search(term, timeout_seconds)
        except Exception as exc:  # pragma: no cover - network resilience
            logger.debug("SkyHook ID lookup failed for {}: {}", term, exc)
            continue
        if not candidates:
            continue
        candidate_id = _as_int(candidates[0].get("tvdbId"))
        if candidate_id and candidate_id > 0:
            return candidate_id

    title_candidates = [series_title, query]
    best_id: Optional[int] = None
    best_score = 0.0
    for candidate_query in title_candidates:
        query_clean = (candidate_query or "").strip()
        if not query_clean:
            continue
        try:
            candidates = _skyhook_search(query_clean, timeout_seconds)
        except Exception as exc:  # pragma: no cover - network resilience
            logger.debug("SkyHook title search failed for {}: {}", query_clean, exc)
            continue
        for show in candidates:
            tvdb_id = _as_int(show.get("tvdbId"))
            title = str(show.get("title") or "")
            if not tvdb_id or not title:
                continue
            score = _title_score(series_title, title)
            if score > best_score:
                best_score = score
                best_id = tvdb_id
    if best_id and best_score >= _TVDB_RESOLVE_MIN_CONFIDENCE:
        return best_id
    return None


def _extract_episodes(show_payload: Dict[str, Any]) -> List[SkyHookEpisode]:
    """
    Extracts valid episode records from a SkyHook show payload.

    Parameters:
        show_payload (dict): SkyHook show JSON payload expected to contain an "episodes" list of objects.

    Returns:
        List[SkyHookEpisode]: A list of episodes where each item has an integer `season_number`, an integer `episode_number`, and a non-empty `title`. Entries missing these fields or with invalid types are omitted.
    """
    episodes: List[SkyHookEpisode] = []
    for item in show_payload.get("episodes", []):
        if not isinstance(item, dict):
            continue
        season_number = _as_int(item.get("seasonNumber"))
        episode_number = _as_int(item.get("episodeNumber"))
        title = str(item.get("title") or "").strip()
        if season_number is None or episode_number is None or not title:
            continue
        episodes.append(
            SkyHookEpisode(
                season_number=season_number,
                episode_number=episode_number,
                title=title,
            )
        )
    return episodes


def _pick_episode_by_query(
    query: str,
    episodes: Sequence[SkyHookEpisode],
) -> Optional[SkyHookEpisode]:
    """
    Selects the SkyHookEpisode whose title best matches the provided query using the module's title similarity metric.

    Uses the internal title similarity score and requires the best score to be at least max(0.25, SPECIALS_MATCH_CONFIDENCE_THRESHOLD - 0.10) to be considered a match.

    Parameters:
        query (str): The search/query string to match against episode titles.
        episodes (Sequence[SkyHookEpisode]): Candidate episodes to evaluate.

    Returns:
        SkyHookEpisode | None: The episode with the highest title similarity if its score meets the threshold, `None` otherwise.
    """
    best: Optional[SkyHookEpisode] = None
    best_score = 0.0
    for episode in episodes:
        score = _title_score(query, episode.title)
        if score > best_score:
            best_score = score
            best = episode
    if best is None:
        return None
    threshold = max(
        0.25,
        float(SPECIALS_MATCH_CONFIDENCE_THRESHOLD) - _QUERY_EPISODE_THRESHOLD_OFFSET,
    )
    if best_score < threshold:
        return None
    return best


def _pick_entry_for_episode(
    *,
    metadata_episode: SkyHookEpisode,
    entries: Sequence[AniworldSpecialEntry],
) -> Optional[AniworldSpecialEntry]:
    """
    Selects the AniWorld special entry that best corresponds to a SkyHook episode.

    Compares the episode's title against each entry's German, alternate, and combined titles, applies a small bonus when an entry's film_index equals the episode number, and returns the entry only if its match score meets the configured confidence threshold.

    Parameters:
        metadata_episode (SkyHookEpisode): The SkyHook episode metadata to match against.
        entries (Sequence[AniworldSpecialEntry]): Candidate AniWorld special entries.

    Returns:
        AniworldSpecialEntry or `None`: The best-matching entry if its score meets the threshold, `None` otherwise.
    """
    best: Optional[AniworldSpecialEntry] = None
    best_score = 0.0
    for entry in entries:
        candidate_titles = [
            entry.title_de,
            entry.title_alt,
            entry.combined_title,
        ]
        score = max(
            _title_score(metadata_episode.title, title) for title in candidate_titles
        )
        # `score` is clamped in _title_score, but the index bonus may exceed 1.0.
        if entry.film_index == metadata_episode.episode_number:
            score += 0.10
        if score > best_score:
            best_score = score
            best = entry
    if best is None:
        return None
    threshold = max(
        0.25,
        float(SPECIALS_MATCH_CONFIDENCE_THRESHOLD) - _ENTRY_PICK_THRESHOLD_OFFSET,
    )
    if best_score < threshold:
        return None
    return best


def _resolve_show_payload(
    *,
    ids: SpecialIds,
    query: str,
    series_title: str,
    timeout_seconds: float,
) -> Optional[Dict[str, Any]]:
    """
    Resolve and fetch the SkyHook show payload for a series.

    Parameters:
        ids (SpecialIds): Known identifiers for the series (may include tvdbid, tmdbid, imdbid).
        query (str): User-facing query or title variant used to help resolve the correct show.
        series_title (str): Canonical series title to bias resolution and matching.
        timeout_seconds (float): HTTP request timeout in seconds for SkyHook calls.

    Returns:
        dict: The SkyHook show payload when a tvdb id is resolved and the lookup succeeds.
        None: If no tvdb id could be resolved or the SkyHook lookup fails.
    """
    tvdb_id = _resolve_tvdb_id(
        ids=ids,
        series_title=series_title,
        query=query,
        timeout_seconds=timeout_seconds,
    )
    if not tvdb_id:
        return None

    try:
        return _skyhook_show(tvdb_id, timeout_seconds)
    except Exception as exc:  # pragma: no cover - network resilience
        logger.debug("SkyHook show lookup failed for tvdb {}: {}", tvdb_id, exc)
        return None


def _resolve_special_context(
    *,
    slug: str,
    query: str,
    series_title: str,
    ids: SpecialIds,
    timeout_seconds: float,
) -> Optional[
    tuple[List[AniworldSpecialEntry], Dict[str, Any], int, List[SkyHookEpisode]]
]:
    """Resolve shared AniWorld + metadata context required for specials mapping."""
    if not SPECIALS_METADATA_ENABLED or not slug:
        return None

    try:
        entries = fetch_filme_entries(slug, timeout_seconds=timeout_seconds)
    except Exception as exc:  # pragma: no cover - network resilience
        logger.debug("AniWorld specials fetch failed for slug {}: {}", slug, exc)
        return None
    if not entries:
        return None

    payload = _resolve_show_payload(
        ids=ids,
        query=query,
        series_title=series_title,
        timeout_seconds=timeout_seconds,
    )
    if not payload:
        return None

    tvdb_id = _as_int(payload.get("tvdbId"))
    if tvdb_id is None:
        return None

    return entries, payload, tvdb_id, _extract_episodes(payload)


def resolve_special_mapping_from_query(
    *,
    slug: str,
    query: str,
    series_title: str,
    ids: SpecialIds,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> Optional[SpecialEpisodeMapping]:
    """
    Map an AniWorld special (identified by slug and query) to a SkyHook/TVDB episode and return the resulting episode mapping.

    Performs lookup of AniWorld film entries and resolves show/episode metadata via SkyHook; if a confident match between an AniWorld special and a SkyHook special episode is found, returns a SpecialEpisodeMapping describing the source (AniWorld) coordinates, the alias (metadata) coordinates, the metadata title, and the resolved TVDB id.

    Parameters:
        slug (str): AniWorld series slug used to fetch the specials page.
        query (str): Query string describing the special (e.g., user search or title fragment).
        series_title (str): Known series title to aid SkyHook resolution.
        ids (SpecialIds): Optional identifier hints (tvdbid, tmdbid, imdbid, etc.) used to resolve the TVDB id.
        timeout_seconds (float): Network request timeout in seconds.

    Returns:
        SpecialEpisodeMapping | None: A mapping object with source and alias episode coordinates and metadata when a confident match is found, `None` otherwise.
    """
    if not query:
        return None

    resolved = _resolve_special_context(
        slug=slug,
        query=query,
        series_title=series_title,
        ids=ids,
        timeout_seconds=timeout_seconds,
    )
    if resolved is None:
        return None
    entries, _payload, tvdb_id, episodes = resolved
    specials = [episode for episode in episodes if episode.season_number == 0]
    if not specials:
        return None

    metadata_episode = _pick_episode_by_query(query, specials)
    if metadata_episode is None:
        return None

    matched_entry = _pick_entry_for_episode(
        metadata_episode=metadata_episode,
        entries=entries,
    )
    if matched_entry is None:
        return None

    return SpecialEpisodeMapping(
        source_season=0,
        source_episode=matched_entry.film_index,
        alias_season=metadata_episode.season_number,
        alias_episode=metadata_episode.episode_number,
        metadata_title=metadata_episode.title,
        metadata_tvdb_id=tvdb_id,
    )


def resolve_special_mapping_from_episode_request(
    *,
    slug: str,
    request_season: int,
    request_episode: int,
    query: str,
    series_title: str,
    ids: SpecialIds,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
) -> Optional[SpecialEpisodeMapping]:
    """
    Map an AniWorld special (identified by a requested season and episode) to SkyHook/TVDB metadata and the corresponding AniWorld film index.

    Parameters:
        slug (str): AniWorld series slug used to fetch the specials page.
        request_season (int): Season number from the incoming episode request (used to locate the metadata episode).
        request_episode (int): Episode number from the incoming episode request.
        query (str): User or request query string used to help resolve the show on SkyHook.
        series_title (str): Canonical or known series title to improve title-based resolution.
        ids (SpecialIds): Optional identifiers (tvdbid, tmdbid, imdbid, etc.) to assist tvdb id resolution.
        timeout_seconds (float): HTTP timeout for external requests; overrides the module default.

    Returns:
        SpecialEpisodeMapping or None: A mapping that links the AniWorld special (source season 0 and film index)
        to the resolved SkyHook/TVDB episode (alias season/episode and metadata) if a confident match is found;
        `None` when resolution or confident matching fails.
    """
    resolved = _resolve_special_context(
        slug=slug,
        query=query,
        series_title=series_title,
        ids=ids,
        timeout_seconds=timeout_seconds,
    )
    if resolved is None:
        return None
    entries, _payload, tvdb_id, episodes = resolved

    metadata_episode: Optional[SkyHookEpisode] = None
    for episode in episodes:
        if (
            episode.season_number == request_season
            and episode.episode_number == request_episode
        ):
            metadata_episode = episode
            break

    if metadata_episode is None:
        return None

    matched_entry = _pick_entry_for_episode(
        metadata_episode=metadata_episode,
        entries=entries,
    )
    if matched_entry is None:
        return None

    return SpecialEpisodeMapping(
        source_season=0,
        source_episode=matched_entry.film_index,
        alias_season=request_season,
        alias_episode=request_episode,
        metadata_title=metadata_episode.title,
        metadata_tvdb_id=tvdb_id,
    )
