"""Bounded indexed snapshot queries. This module has no HTTP client."""

import re
import sqlite3
import time
from dataclasses import dataclass

from catalog_core import identity
from catalog_core.json_codec import ContractError, require

LANGUAGES = {
    "de-dub": "German Dub",
    "en-dub": "English Dub",
    "de-sub": "German Sub",
    "en-sub": "English Sub",
}
TORZNAB = "http://torznab.com/schemas/2015/feed"
NEWZNAB = "http://www.newznab.com/DTD/2010/feeds/attributes/"


MAX_CATEGORIES = 64
MAX_QUERY_BYTES = 4096


def _bounded_digits(value: str, maximum: int) -> int:
    """Convert without first feeding an unbounded digit string to int()."""
    require(re.fullmatch(r"[0-9]+", value) is not None, "invalid_request")
    normalized = value.lstrip("0") or "0"
    require(len(normalized) <= len(str(maximum)), "invalid_request")
    result = int(normalized)
    require(result <= maximum, "invalid_request")
    return result


def number(
    params: dict[str, str], key: str, default: int | None, low: int, high: int
) -> int | None:
    value = params.get(key)
    if value is None:
        return default
    result = _bounded_digits(value, high)
    require(low <= result <= high, "invalid_request")
    return result


@dataclass(frozen=True)
class Query:
    mode: str
    text: str
    ids: dict[str, str]
    season: int | None
    episode: int | None
    year: int | None
    limit: int
    offset: int
    maxage: int
    categories: frozenset[int] | None

    @property
    def recent(self) -> bool:
        return (
            not self.text
            and not self.ids
            and self.season is None
            and self.episode is None
        )


def parse(params: dict[str, str]) -> Query:
    mode = params.get("t", "")
    if mode == "movie-search":
        mode = "movie"
    require(mode in ("search", "tvsearch", "movie"), "unsupported_function")
    require(not any(key in params for key in ("rid", "tvmazeid")), "unsupported_id")
    ids = {}
    for key, namespace in (
        ("tvdbid", "tvdb"),
        ("tmdbid", "tmdb-movie" if mode == "movie" else "tmdb-tv"),
        ("imdbid", "imdb"),
    ):
        if key in params:
            value = params[key]
            # Torznab clients such as Radarr strip IMDb's "tt" prefix on the
            # wire. Keep the shared identities/magnet contract canonical.
            if namespace == "imdb" and re.fullmatch(r"[0-9]{7,12}", value):
                value = "tt" + value
            identity.validate_external_id(namespace, value)
            require(mode != "movie" or namespace != "tvdb", "unsupported_id")
            ids[namespace] = value
    raw_text = params.get("q", "")
    # Normalize only after a raw cap: search_key itself walks every character.
    require(len(raw_text.encode()) <= MAX_QUERY_BYTES, "invalid_request")
    text = identity.search_key(raw_text)
    require(len(text.encode()) <= 512, "invalid_request")
    season = number(params, "season", None, 0, 2**31 - 1)
    episode = number(params, "ep", None, 0, 2**31 - 1)
    require(
        (season is None and episode is None) or bool(text or ids), "invalid_request"
    )
    require(episode in (None, 0) or season is not None, "invalid_request")
    require(mode != "movie" or season is None and episode is None, "invalid_request")
    categories = None
    if "cat" in params:
        raw_categories = params["cat"].split(",")
        require(
            len(raw_categories) <= MAX_CATEGORIES
            and len(params["cat"].encode()) <= 512
            and re.fullmatch(r"[0-9]+(?:,[0-9]+)*", params["cat"]) is not None,
            "invalid_request",
        )
        categories = frozenset(
            _bounded_digits(value, 2**31 - 1) for value in raw_categories
        )
    return Query(
        mode,
        text,
        ids,
        season,
        episode or None,
        number(params, "year", None, 1800, 2200),
        number(params, "limit", 100, 1, 100),
        number(params, "offset", 0, 0, 10000),
        number(params, "maxage", 30, 1, 30),
        categories,
    )


def candidates(db: sqlite3.Connection, text: str) -> list[str]:
    # Search keys contain alphanumerics and spaces only, so SQL wildcards from
    # user input cannot survive normalization.
    rows = db.execute(
        "SELECT title_id FROM title WHERE search_key LIKE ? UNION SELECT title_id FROM alias WHERE search_key LIKE ? LIMIT 201",
        (text + "%", text + "%"),
    ).fetchall()
    require(len(rows) <= 200, "query_too_broad")
    return [r[0] for r in rows]


def _is_interrupt(exc: sqlite3.OperationalError) -> bool:
    return getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_INTERRUPT


def query(
    store,
    request: Query,
    *,
    now: int,
    modes: tuple[str, ...] = ("download",),
    languages: dict[str, set[str]] | None = None,
    offer_hosts: set[str] | frozenset[str] | None = None,
    anime_category: int = 5070,
    movie_category: int = 2000,
    mapping_view=None,
    title_ids: set[str] | None = None,
    entity_ids: set[str] | None = None,
    max_releases: int | None = None,
) -> tuple[list[dict], int, dict[str, str]]:
    """Translate SQLite's cooperative progress abort into the deadline contract."""
    try:
        return _query(
            store,
            request,
            now=now,
            modes=modes,
            languages=languages,
            offer_hosts=offer_hosts,
            anime_category=anime_category,
            movie_category=movie_category,
            mapping_view=mapping_view,
            title_ids=title_ids,
            entity_ids=entity_ids,
            max_releases=max_releases,
        )
    except sqlite3.OperationalError as exc:
        if _is_interrupt(exc):
            raise ContractError("query_deadline") from None
        raise


def _query(
    store,
    request: Query,
    *,
    now: int,
    modes: tuple[str, ...] = ("download",),
    languages: dict[str, set[str]] | None = None,
    offer_hosts: set[str] | frozenset[str] | None = None,
    anime_category: int = 5070,
    movie_category: int = 2000,
    mapping_view=None,
    title_ids: set[str] | None = None,
    entity_ids: set[str] | None = None,
    max_releases: int | None = None,
) -> tuple[list[dict], int, dict[str, str]]:
    deadline = time.monotonic() + 2
    total, results = 0, []
    headers = {}
    with store.acquire() as (catalogs, private):
        require(bool(catalogs), "catalog_unavailable")
        missing = set(store.providers) - catalogs.keys()
        if missing:
            headers.update(
                {
                    "X-AniBridge-Catalog-Partial": "true",
                    "X-AniBridge-Catalog-Unavailable": ",".join(sorted(missing)),
                }
            )
        from catalog_core.compact import oldest_release, release_from

        for index, (provider, (db, metadata)) in enumerate(catalogs.items()):
            if mapping_view is not None:
                db = mapping_view(private, db, provider, index, now=now)
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            where, args = [], []
            if request.mode == "movie":
                where.append("e.kind='movie'")
            elif request.mode == "tvsearch":
                where.append("e.kind='episode'")
                if not request.recent:
                    where.append("ce.entity_id IS NOT NULL")
            selected_titles = (
                set(candidates(db, request.text)) if request.text else None
            )
            if title_ids is not None:
                selected_titles = (
                    title_ids
                    if selected_titles is None
                    else selected_titles & title_ids
                )
            for namespace, value in request.ids.items():
                matches = {
                    row[0]
                    for row in db.execute(
                        "SELECT title_id FROM canonical_title WHERE namespace=? AND external_id=? LIMIT 2",
                        (namespace, value),
                    )
                }
                # More than one provider title for the same ID is unresolved.
                if len(matches) != 1:
                    selected_titles = set()
                    break
                selected_titles = (
                    matches if selected_titles is None else selected_titles & matches
                )
            if selected_titles is not None:
                if not selected_titles:
                    continue
                where.append(
                    f"t.title_id IN ({','.join('?' for _ in selected_titles)})"
                )
                args.extend(sorted(selected_titles))
            if entity_ids is not None:
                if not entity_ids:
                    continue
                where.append(f"e.entity_id IN ({','.join('?' for _ in entity_ids)})")
                args.extend(sorted(entity_ids))
            if request.season is not None:
                where.append("ce.season=?")
                args.append(request.season)
            if request.episode is not None:
                where.append("ce.episode=?")
                args.append(request.episode)
            if request.year is not None:
                where.append("t.year=?")
                args.append(request.year)
            if request.recent and title_ids is None:
                where.append("r.first_seen_at>=?")
                args.append(now - request.maxage * 86400)
            allowed = (languages or {}).get(
                provider, set() if provider == "filmo.to" else set(LANGUAGES)
            )
            if not allowed and provider != "filmo.to":
                continue
            if allowed and (provider == "filmo.to" or allowed != set(LANGUAGES)):
                placeholders = ",".join("?" for _ in allowed)
                if provider == "filmo.to" and "mul" not in allowed:
                    # Multi-audio offers use one compact release.language value.
                    # Keep them selectable by any declared track language.
                    where.append(
                        f"(r.language IN ({placeholders}) OR (r.language='mul' AND EXISTS ("
                        f"SELECT 1 FROM json_each(r.metadata,'$.audio_languages') audio "
                        f"WHERE audio.value IN ({placeholders}))))"
                    )
                    args.extend(sorted(allowed))
                    args.extend(sorted(allowed))
                else:
                    where.append(f"r.language IN ({placeholders})")
                    args.extend(sorted(allowed))
            selected_hosts = offer_hosts or set()
            if selected_hosts:
                require(
                    provider == "filmo.to", "offer host filter only applies to Filmo"
                )
                where.append(
                    f"json_extract(r.metadata,'$.host') IN ({','.join('?' for _ in selected_hosts)})"
                )
                args.extend(sorted(selected_hosts))
            # Only the validated provider name selects the episode category; the
            # closed PROVIDERS enum is compared here rather than interpolated
            # into SQL, so no provider text ever reaches a statement template.
            episode_category = anime_category if provider == "aniworld.to" else 5000
            category_expr = (
                f"CASE WHEN e.kind='movie' THEN {int(movie_category)} "
                f"ELSE {int(episode_category)} END"
            )
            if request.categories is not None:
                where.append(
                    f"({category_expr}) IN ({','.join('?' for _ in request.categories)})"
                )
                args.extend(sorted(request.categories))
            join = """FROM release r JOIN entity e USING(entity_id) JOIN title t USING(title_id)
                LEFT JOIN canonical_title ct ON ct.mapping_id=(SELECT c.mapping_id FROM canonical_title c
                    WHERE c.title_id=t.title_id ORDER BY CASE c.namespace WHEN 'tvdb' THEN 0 WHEN 'tmdb-tv' THEN 1 ELSE 2 END,c.namespace LIMIT 1)
                LEFT JOIN canonical_episode ce ON ce.mapping_id=ct.mapping_id AND ce.entity_id=e.entity_id"""
            # TMDB episode coordinates can differ from TVDB. A TMDB-only
            # request must use its explicit episode map, including local fixes.
            if "tmdb-tv" in request.ids and "tvdb" not in request.ids:
                join = join.replace(
                    "WHEN 'tvdb' THEN 0 WHEN 'tmdb-tv' THEN 1",
                    "WHEN 'tmdb-tv' THEN 0 WHEN 'tvdb' THEN 1",
                )
            compact = metadata["catalog_schema_version"] >= 2 and not hasattr(
                db, "alias"
            )
            if compact:
                from catalog_core.compact import physical_joins

                join = physical_joins(join)
                where = [
                    term.replace("ce.entity_id", "ce.entity_key") for term in where
                ]
            condition = " WHERE " + " AND ".join(where) if where else ""
            needs_episode_map = (
                (request.mode == "tvsearch" and not request.recent)
                or request.season is not None
                or request.episode is not None
            )
            if needs_episode_map:
                count_join = join
            else:
                count_join = "FROM release r"
                if any("e." in term or "t." in term for term in where):
                    count_join += " JOIN entity e USING(entity_id)"
                if any("t." in term for term in where):
                    count_join += " JOIN title t USING(title_id)"
                if compact:
                    count_join = physical_joins(count_join)
            # Bootstrap RSS often contains every release. The minimum lookup is
            # indexed, and the signed row count was verified on activation; do
            # not scan millions of identical recent timestamps for each poll.
            oldest = None
            if where == ["r.first_seen_at>=?"]:
                oldest = (
                    db.oldest_release()
                    if hasattr(db, "oldest_release")
                    else oldest_release(db, metadata["catalog_schema_version"])
                )
            # release_summary groups by the scalar release language. It cannot
            # count multilingual rows for a single-track language request.
            multiaudio_filter = (
                provider == "filmo.to" and bool(allowed) and "mul" not in allowed
            )
            summary = (
                metadata.get("release_summary")
                if compact and not multiaudio_filter and not selected_hosts
                else None
            )
            summary_count = None
            if (
                summary is not None
                and request.recent
                and request.year is None
                and title_ids is None
                and entity_ids is None
            ):
                selected_groups = [
                    group
                    for group in summary
                    if (
                        not allowed
                        and provider == "filmo.to"
                        or group["language"] in allowed
                    )
                    and (
                        request.mode == "search"
                        or group["kind"]
                        == ("movie" if request.mode == "movie" else "episode")
                    )
                    and (
                        request.categories is None
                        or (
                            movie_category
                            if group["kind"] == "movie"
                            else anime_category
                            if provider == "aniworld.to"
                            else 5000
                        )
                        in request.categories
                    )
                ]
                if all(
                    group["oldest"] >= now - request.maxage * 86400
                    for group in selected_groups
                ):
                    summary_count = sum(group["count"] for group in selected_groups)
            if summary_count is not None:
                count = summary_count
            elif oldest is not None and oldest >= args[0]:
                count = (
                    db.recent_count(metadata["counts"]["release"], args[0])
                    if getattr(db, "observations", False)
                    else metadata["counts"]["release"]
                )
            else:
                count = db.execute(
                    "SELECT count(*) " + count_join + condition, args
                ).fetchone()[0]
            if max_releases is not None:
                require(count <= max_releases, "query_too_broad")
            total += count * len(modes)
            if request.recent and title_ids is None and entity_ids is None:
                # Force the release-order index so SQLite does not sort/join the
                # entire recent catalog before returning its first 100 rows.
                # `release` is a base table only in schema 1. A compact artifact
                # exposes it as a view, and an attached reader (MappingView)
                # exposes whatever relation it owns; naming an index there raises
                # "no such index" instead of falling back to a scan. Readers that
                # attach their own catalog apply their own physical hint.
                if compact:
                    join = join.replace(
                        "FROM release_data r",
                        "FROM release_data r INDEXED BY release_recent",
                    )
                elif not hasattr(db, "alias"):
                    join = join.replace(
                        "FROM release r",
                        release_from(metadata["catalog_schema_version"], ordered=True),
                    )
            select = """SELECT r.*, e.title_id,e.kind,e.native_season,e.native_episode,e.path,
                e.identity_anchor AS entity_anchor,t.identity_anchor AS title_anchor,t.slug,t.display_title,t.year,
                ct.namespace,ct.external_id,ce.season,ce.episode """
            if compact:
                select = """SELECT r.release_id,e.entity_id,r.language,r.first_seen_at,r.observed_at,
                    t.title_id,e.kind,e.native_season,e.native_episode,coalesce(e.path,e.identity_anchor) AS path,
                    e.identity_anchor AS entity_anchor,t.identity_anchor AS title_anchor,t.slug,t.display_title,t.year,
                    ct.namespace,ct.external_id,ce.season,ce.episode """
                if metadata["catalog_schema_version"] == 3:
                    select = select.replace(
                        "SELECT r.release_id,",
                        "SELECT r.variant_anchor,r.metadata,r.release_id,",
                    )
            rows = db.execute(
                select
                + join
                + condition
                + " ORDER BY r.first_seen_at DESC,r.release_id ASC LIMIT ?",
                [*args, request.offset + request.limit],
            )
            for row in rows:
                record = dict(row)
                if "metadata" in record:
                    from .release_metadata import decode

                    raw_metadata = record.pop("metadata")
                    if raw_metadata is not None:
                        record["release_metadata"] = decode(raw_metadata)
                record.update(
                    provider=provider,
                    snapshot_digest=metadata["artifact"]["sqlite_sha256"],
                    category=movie_category
                    if record["kind"] == "movie"
                    else anime_category
                    if provider == "aniworld.to"
                    else 5000,
                )
                for mode in modes:
                    results.append(dict(record, mode=mode))
            require(time.monotonic() <= deadline, "query_deadline")
    results.sort(key=lambda r: (-r["first_seen_at"], r["release_id"], r["mode"]))
    selected = results[request.offset : request.offset + request.limit]
    if request.ids and not total:
        headers["X-AniBridge-Mapping"] = "unresolved"
    elif any(
        r["kind"] == "episode"
        and r["season"] is None
        or r["kind"] == "movie"
        and r["external_id"] is None
        for r in selected
    ):
        headers["X-AniBridge-Mapping"] = "partial"
    return selected, total, headers
