"""Resolve queued demand to one already-observed provider title.

Resolution is read-only: it may identify a candidate for scheduling, never
persist a canonical mapping. Only title-level evidence is consulted so a search
cannot turn into a scan of episode or release history.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from catalog_core.identity import search_key, validate_external_id

from .state import State

if TYPE_CHECKING:
    from catalog_core.demand import Job

MODE_KINDS = {"tvsearch": "series", "movie": "movie"}
MODE_NAMESPACES = {
    "tvsearch": frozenset({"tvdb", "tmdb-tv", "imdb"}),
    "movie": frozenset({"tmdb-movie", "imdb"}),
}
TRUSTED_EVIDENCE = frozenset({"explicit_id", "exact_title_year", "reviewed"})


def resolve(state: State, job: Job, *, names: tuple[str, ...] = ()) -> str | None:
    """Return a unique local title_id candidate, or None when unresolved."""
    candidates = resolve_candidates(state, job, names=names)
    return next(iter(candidates)) if len(candidates) == 1 else None


def resolve_candidates(
    state: State, job: Job, *, names: tuple[str, ...] = ()
) -> set[str]:
    if getattr(job, "provider", None) != state.provider:
        return set()
    mode = getattr(job, "mode", None)
    kind = MODE_KINDS.get(mode) if isinstance(mode, str) else None
    if kind is None:
        return set()
    requested = _requested_ids(job, MODE_NAMESPACES[mode])
    matched = _id_candidates(state, requested, kind)
    if matched:
        return matched
    year = _valid_year(getattr(job, "year", None))
    keys = _title_keys(getattr(job, "text", ""), names)
    if not keys:
        return set()
    return _name_candidates(state, keys, kind, year, requested)


def _requested_ids(job: Job, namespaces: frozenset[str]) -> dict[str, str]:
    raw = getattr(job, "ids", None)
    if not isinstance(raw, dict):
        return {}
    requested: dict[str, str] = {}
    for namespace, value in raw.items():
        if namespace not in namespaces or not isinstance(value, str):
            continue
        try:
            validate_external_id(namespace, value)
        except ValueError:
            continue
        requested[namespace] = value
    return requested


def _valid_year(value: object) -> int | None:
    if type(value) is int and 1800 <= value <= 2200:
        return value
    return None


def _title_keys(text: object, names: tuple[str, ...]) -> set[str]:
    keys: set[str] = set()
    if isinstance(text, str):
        key = search_key(text)
        if key:
            keys.add(key)
    # Names are canonical title hints fetched for a bare ID (no query text).
    if not keys and isinstance(names, (tuple, list)):
        for name in names:
            if isinstance(name, str):
                key = search_key(name)
                if key:
                    keys.add(key)
    return keys


def _id_candidates(state: State, requested: dict[str, str], kind: str) -> set[str]:
    if not requested:
        return set()
    db = state.db
    matched: set[str] = set()
    for namespace, external_id in requested.items():
        marks = ",".join("?" for _ in TRUSTED_EVIDENCE)
        for (title_id,) in db.execute(
            "SELECT ct.title_id FROM canonical_title ct JOIN title t USING(title_id) "
            f"WHERE ct.namespace=? AND ct.external_id=? AND t.media_type=? "
            f"AND ct.evidence IN ({marks})",
            (namespace, external_id, kind, *sorted(TRUSTED_EVIDENCE)),
        ):
            matched.add(title_id)
        if namespace == "imdb":
            for (title_id,) in db.execute(
                "SELECT m.title_id FROM mapping_input m JOIN title t USING(title_id) "
                "WHERE m.explicit_imdb=? AND t.media_type=?",
                (external_id, kind),
            ):
                matched.add(title_id)
    if not matched:
        return set()
    identifiers, conflicts = _stored_identifiers(state, matched)
    return {
        title_id
        for title_id in matched
        if title_id not in conflicts
        and not _conflicts(requested, identifiers.get(title_id, {}))
    }


def _name_candidates(
    state: State,
    keys: set[str],
    kind: str,
    year: int | None,
    requested: dict[str, str],
) -> set[str]:
    ordered = sorted(keys)
    marks = ",".join("?" for _ in ordered)
    rows = state.db.execute(
        f"SELECT title_id FROM title WHERE search_key IN ({marks}) "
        "AND media_type=? AND (year IS NULL OR ? IS NULL OR year=?) "
        "UNION "
        "SELECT a.title_id FROM alias a JOIN title t ON t.title_id=a.title_id "
        f"WHERE a.search_key IN ({marks}) AND t.media_type=? "
        "AND (t.year IS NULL OR ? IS NULL OR t.year=?)",
        (*ordered, kind, year, year, *ordered, kind, year, year),
    )
    candidates = {row[0] for row in rows}
    if not candidates:
        return set()
    identifiers, conflicts = _stored_identifiers(state, candidates)
    candidates = {
        title_id
        for title_id in candidates
        if title_id not in conflicts
        and not _conflicts(requested, identifiers.get(title_id, {}))
    }
    return candidates


def _stored_identifiers(
    state: State, title_ids: set[str]
) -> tuple[dict[str, dict[str, str]], set[str]]:
    values = sorted(title_ids)
    marks = ",".join("?" for _ in values)
    identifiers: dict[str, dict[str, str]] = {title_id: {} for title_id in values}
    conflicts: set[str] = set()

    def record(title_id: str, namespace: str, external_id: str) -> None:
        stored = identifiers[title_id]
        previous = stored.get(namespace)
        if previous is not None and previous != external_id:
            conflicts.add(title_id)
            return
        stored[namespace] = external_id

    for title_id, namespace, external_id in state.db.execute(
        "SELECT title_id,namespace,external_id FROM canonical_title "
        f"WHERE title_id IN ({marks})",
        values,
    ):
        record(title_id, namespace, external_id)
    for title_id, external_id in state.db.execute(
        "SELECT title_id,explicit_imdb FROM mapping_input "
        f"WHERE title_id IN ({marks}) AND explicit_imdb IS NOT NULL "
        "AND explicit_imdb<>''",
        values,
    ):
        record(title_id, "imdb", external_id)
    return identifiers, conflicts


def _conflicts(requested: dict[str, str], stored: dict[str, str]) -> bool:
    return any(
        namespace in stored and stored[namespace] != external_id
        for namespace, external_id in requested.items()
    )
