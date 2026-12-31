"""Pick one due ledger path. Only the canonical matcher can assign coordinates."""

import sqlite3

from catalog_core.demand import PENDING_TTL, Job
from catalog_core.providers.adapters import adapter
from catalog_core.providers.transport import AdmissionDeferred

from .state import State

FRESH_SECONDS = 14400


def deferred_descendant(work: sqlite3.Row, now: int) -> bool:
    # RSS discovery parks unrelated children until reconciliation. As in
    # Signals.deferred_new, these are safe to visit before the backlog drains.
    # Leave short admission delays, targeted work and retries alone.
    return (
        work["kind"] in ("season", "episode")
        and work["checked_at"] is None
        and not work["failures"]
        and work["signal_generation"] is None
        and work["due"] > now + PENDING_TTL
    )


def _target(state: State, tid: str, job: Job) -> tuple[int, str | None] | None:
    """Prefer a mapped episode, then a unique season, then native search hints."""
    namespace = "tmdb-tv" if "tmdb-tv" in job.ids and "tvdb" not in job.ids else "tvdb"
    mapping = state.db.execute(
        "SELECT * FROM canonical_title WHERE title_id=? AND namespace=?",
        (tid, namespace),
    ).fetchone()
    if not mapping:
        return job.season, None
    if job.episode:
        matched = state.db.execute(
            """SELECT e.native_season, e.path FROM canonical_episode ce
               JOIN entity e USING(entity_id)
               WHERE ce.mapping_id=? AND ce.season=? AND ce.episode=? AND e.title_id=?""",
            (mapping["mapping_id"], job.season, job.episode, tid),
        ).fetchone()
        if matched:
            return matched["native_season"], matched["path"]

    seasons = state.db.execute(
        """SELECT native_season FROM season_correspondence
           WHERE title_id=? AND namespace=? AND external_id=? AND canonical_season=?
           LIMIT 2""",
        (tid, namespace, mapping["external_id"], job.season),
    ).fetchall()
    if not seasons:
        seasons = state.db.execute(
            """SELECT DISTINCT e.native_season FROM canonical_episode ce
               JOIN entity e USING(entity_id)
               WHERE ce.mapping_id=? AND ce.season=? AND e.title_id=?
               AND e.native_season IS NOT NULL LIMIT 2""",
            (mapping["mapping_id"], job.season, tid),
        ).fetchall()
    if len(seasons) > 1:
        return None
    return (seasons[0][0] if seasons else job.season), None


def next_path(
    state: State, title_id: str, job: Job, now: int, *, fresh_s: int = FRESH_SECONDS
) -> str | None:
    """Return leased paths too, so another producer's in-flight work is awaited."""
    kind = "movie" if job.mode == "movie" else "series"
    title = state.db.execute(
        """SELECT path FROM title t WHERE title_id=? AND media_type=?
           AND NOT EXISTS (SELECT 1 FROM omissions o WHERE o.kind='title'
                           AND o.id=t.title_id AND o.tombstoned=1)""",
        (title_id, kind),
    ).fetchone()
    if not title:
        return None
    base = title["path"]
    if state.provider == "megakino" and not base.startswith("/films/"):
        return None

    cutoff = now - fresh_s
    expires = job.created_at + PENDING_TTL

    def due(path: str, expected: str) -> bool:
        work = state.db.execute(
            """SELECT w.*, g.unknown_languages, p.generation AS signal_generation,
                      EXISTS(SELECT 1 FROM batch_observation b WHERE b.path=w.path) AS batch FROM work w
               LEFT JOIN observation_gap g USING(path)
               LEFT JOIN signal_pending p USING(path)
               WHERE w.title_id=? AND w.path=? AND w.kind=?""",
            (title_id, path, expected),
        ).fetchone()
        if work is None:
            return False
        if work["due"] > now:
            if deferred_descendant(work, now):
                return True
            # Work deferred by admission or a short retry is still unknown.
            if work["due"] < expires and _needs_refresh(work, cutoff):
                raise AdmissionDeferred(work["due"] - now)
            return False
        # Changed or incomplete batch rows explicitly leave detail due, even
        # when a recent successful observation predates the contradiction.
        return bool(work["batch"]) or _needs_refresh(work, cutoff)

    if due(base, "title"):
        return base
    if kind == "movie":
        return None
    if job.season is None:
        # A series search can use any season. Seed one regular season only
        # when this title has no releases at all.
        if state.db.execute(
            "SELECT 1 FROM entity JOIN release USING(entity_id) WHERE title_id=? LIMIT 1",
            (title_id,),
        ).fetchone():
            return None
        target = (1, None)
    else:
        target = _target(state, title_id, job)
    if target is None:
        return None
    season, mapped = target
    roots = [f"{base}/staffel-{season}"]
    if season == 0 and state.provider == "aniworld.to":
        roots.insert(0, f"{base}/filme")
    if mapped:
        roots = [root for root in roots if mapped.startswith(root + "/")]
    elif (
        season
        and not state.db.execute(
            "SELECT 1 FROM work WHERE title_id=? AND path=?",
            (title_id, roots[0]),
        ).fetchone()
    ):
        # A series split across provider titles may have a single season
        # with a different number. Inspect it only when the identity is
        # known. The matcher must still prove each episode independently.
        native = state.db.execute(
            """SELECT path FROM work WHERE title_id=? AND kind='season'
               AND path>=? AND path<? ORDER BY path LIMIT 2""",
            (title_id, base + "/staffel-", base + "/staffel."),
        ).fetchall()
        if len(native) == 1 and (
            job.season is None
            or state.db.execute(
                "SELECT 1 FROM canonical_title WHERE title_id=? AND namespace IN ('tvdb','tmdb-tv')",
                (title_id,),
            ).fetchone()
        ):
            roots = [native[0][0]]
    if job.episode:
        for root in roots:
            label = "film" if root.endswith("/filme") else "episode"
            episode = mapped or f"{root}/{label}-{job.episode}"
            # Positive embedded rows are admitted by the same batch verifier
            # as a season. A changed, failed or incomplete row stays due.
            if state.db.execute(
                """SELECT 1 FROM work w JOIN batch_observation b USING(path)
                   JOIN entity e ON e.path=w.path AND e.title_id=w.title_id
                   JOIN release r USING(entity_id)
                   LEFT JOIN observation_gap g ON g.path=w.path
                   WHERE w.title_id=? AND w.path=? AND w.checked_at>?
                     AND w.failures=0 AND w.due>? AND coalesce(g.unknown_languages,0)=0
                     AND w.fingerprint NOT LIKE 'unavailable:%' LIMIT 1""",
                (title_id, episode, cutoff, now),
            ).fetchone():
                return None
    for root in roots:
        if due(root, "season"):
            return root
    retry_at = expires
    for root in roots:
        if job.episode:
            label = "film" if root.endswith("/filme") else "episode"
            path = mapped or f"{root}/{label}-{job.episode}"
            if adapter(state.provider).EPISODE.fullmatch(path) and due(path, "episode"):
                return path
        else:
            # Restrict the primary-key range to this season. Never materialize
            # all episodes of a long series for a single search.
            for work in state.db.execute(
                """SELECT w.*, g.unknown_languages, p.generation AS signal_generation,
                      EXISTS(SELECT 1 FROM batch_observation b WHERE b.path=w.path) AS batch FROM work w
                   LEFT JOIN observation_gap g USING(path)
                   LEFT JOIN signal_pending p USING(path)
                   WHERE w.title_id=? AND w.kind='episode'
                     AND w.path>=? AND w.path<? ORDER BY w.path""",
                (title_id, root + "/", root + "0"),
            ):
                if (
                    (work["due"] > now or not work["batch"])
                    and not _needs_refresh(work, cutoff)
                ) or not adapter(state.provider).EPISODE.fullmatch(work["path"]):
                    continue
                if work["due"] <= now or deferred_descendant(work, now):
                    return work["path"]
                # Let another ready episode run before waiting on a retry.
                retry_at = min(retry_at, work["due"])
    if retry_at < expires:
        raise AdmissionDeferred(retry_at - now)
    return None


def _needs_refresh(row: sqlite3.Row, cutoff: int) -> bool:
    return bool(
        row["checked_at"] is None
        or row["checked_at"] <= cutoff
        or row["failures"]
        or row["unknown_languages"]
        or (row["fingerprint"] or "").startswith("unavailable:")
    )
