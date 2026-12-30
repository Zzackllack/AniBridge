"""Demand paths select only existing, due, relevant provider evidence."""

from dataclasses import dataclass, field

import pytest
from catalog_core import identity

from catalog_worker.aniworld import Link
from catalog_worker.demand_paths import FRESH_SECONDS, next_path
from catalog_worker.state import State

NOW = 1_800_000_000


@dataclass(frozen=True)
class Job:
    mode: str
    ids: dict[str, str] = field(default_factory=dict)
    text: str = ""
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    created_at: int = NOW


def series(tmp_path, provider="aniworld.to", title="/anime/stream/example"):
    state = State(tmp_path / f"{provider}.sqlite", provider)
    tid = state.discover(Link(title, "Example"), NOW)
    state.db.commit()
    return state, tid, title


def seed_work(
    state,
    tid,
    path,
    kind,
    *,
    due=NOW,
    checked_at=None,
    failures=0,
    fingerprint=None,
    lease_until=0,
):
    with state.db:
        state.db.execute(
            "INSERT INTO work(path,title_id,kind,due,lease_until,failures,checked_at,fingerprint) "
            "VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
            "title_id=excluded.title_id,kind=excluded.kind,due=excluded.due,"
            "lease_until=excluded.lease_until,failures=excluded.failures,"
            "checked_at=excluded.checked_at,fingerprint=excluded.fingerprint",
            (
                path,
                tid,
                kind,
                due,
                lease_until,
                failures,
                checked_at,
                fingerprint,
            ),
        )


def complete(state, tid, path, kind, *, due=NOW - 1, checked_at=NOW - 60):
    seed_work(
        state,
        tid,
        path,
        kind,
        due=due,
        checked_at=checked_at,
        fingerprint="observed-evidence",
    )


def add_mapping(
    state, tid, provider, namespace, external_id, native, path, season, episode
):
    mid = identity.mapping_id(provider, tid, namespace, external_id)
    eid = identity.entity_id(provider, path)
    with state.db:
        state.db.execute(
            "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
            (mid, tid, namespace, external_id, "test", "reviewed", NOW),
        )
        state.db.execute(
            "INSERT INTO entity(entity_id,title_id,identity_anchor,kind,"
            "native_season,native_episode,display_title,path,observed_at) "
            "VALUES(?,?,?,'episode',?,?,?,?,?)",
            (
                eid,
                tid,
                path,
                native[0],
                native[1],
                "Episode",
                path,
                NOW,
            ),
        )
        state.db.execute(
            "INSERT INTO canonical_episode VALUES(?,?,?,?,?,?,?)",
            (mid, eid, season, episode, None, "reviewed", NOW),
        )
    return mid, eid


@pytest.mark.parametrize(
    "provider,title",
    [("aniworld.to", "/anime/stream/example"), ("s.to", "/serie/example")],
)
def test_series_priority_and_fresh_complete_evidence(tmp_path, provider, title):
    state, tid, base = series(tmp_path, provider, title)
    season = base + "/staffel-1"
    episode = season + "/episode-1"
    try:
        seed_work(state, tid, season, "season")
        seed_work(state, tid, episode, "episode")
        job = Job("tvsearch", season=1, episode=1)

        assert next_path(state, tid, job, NOW) == base

        complete(state, tid, base, "title")
        assert next_path(state, tid, job, NOW) == season

        complete(state, tid, season, "season")
        assert next_path(state, tid, job, NOW) == episode

        complete(state, tid, episode, "episode")
        assert next_path(state, tid, job, NOW) is None
        # A fresh prior check does not settle a subsequently changed batch row.
        with state.db:
            state.db.execute(
                "INSERT INTO batch_observation VALUES(?,?)", (episode, "changed")
            )
        assert next_path(state, tid, job, NOW) == episode
    finally:
        state.close()


@pytest.mark.parametrize(
    "provider,path",
    [
        ("filmo.to", "/movies/the-example-film"),
        ("megakino", "/films/123-example.html"),
    ],
)
def test_movie_job_targets_title_detail_only(tmp_path, provider, path):
    state = State(tmp_path / f"{provider}.sqlite", provider)
    tid = state.discover(Link(path, "Example Film"), NOW)
    state.db.commit()
    try:
        job = Job("movie", ids={"imdb": "tt1234567"}, year=2020)
        assert next_path(state, tid, job, NOW) == path

        complete(state, tid, path, "title")
        assert next_path(state, tid, job, NOW) is None
        assert next_path(state, tid, Job("tvsearch", season=1, episode=1), NOW) is None
    finally:
        state.close()


def test_megakino_serial_title_is_unsupported_for_episode_demand(tmp_path):
    state = State(tmp_path / "megakino.sqlite", "megakino")
    path = "/serials/124-example-series.html"
    tid = state.discover(Link(path, "Series"), NOW)
    state.db.commit()
    try:
        assert next_path(state, tid, Job("tvsearch", season=1, episode=1), NOW) is None
        assert next_path(state, tid, Job("movie"), NOW) is None
    finally:
        state.close()


def test_leased_due_work_is_returned_without_mutating_state(tmp_path):
    state, tid, base = series(tmp_path)
    season = base + "/staffel-1"
    episode = season + "/episode-1"
    try:
        complete(state, tid, base, "title")
        seed_work(
            state,
            tid,
            season,
            "season",
            due=NOW - 1,
            lease_until=NOW + 120,
        )
        seed_work(state, tid, episode, "episode", due=NOW - 1)
        job = Job("tvsearch", season=1, episode=1)

        assert next_path(state, tid, job, NOW) == season
        assert (
            state.db.execute(
                "SELECT lease_until FROM work WHERE path=?", (season,)
            ).fetchone()[0]
            == NOW + 120
        )

        complete(state, tid, season, "season")
        seed_work(
            state,
            tid,
            episode,
            "episode",
            due=NOW - 1,
            lease_until=NOW + 120,
        )
        before = state.db.total_changes
        tables = {
            "work": [
                tuple(r) for r in state.db.execute("SELECT * FROM work ORDER BY path")
            ],
            "canonical_title": [
                tuple(r)
                for r in state.db.execute(
                    "SELECT * FROM canonical_title ORDER BY mapping_id"
                )
            ],
            "canonical_episode": [
                tuple(r)
                for r in state.db.execute(
                    "SELECT * FROM canonical_episode ORDER BY mapping_id,season,episode"
                )
            ],
            "season_correspondence": [
                tuple(r)
                for r in state.db.execute(
                    "SELECT * FROM season_correspondence ORDER BY title_id,native_season"
                )
            ],
        }
        assert next_path(state, tid, job, NOW) == episode
        assert state.db.total_changes == before
        assert {
            "work": [
                tuple(r) for r in state.db.execute("SELECT * FROM work ORDER BY path")
            ],
            "canonical_title": [
                tuple(r)
                for r in state.db.execute(
                    "SELECT * FROM canonical_title ORDER BY mapping_id"
                )
            ],
            "canonical_episode": [
                tuple(r)
                for r in state.db.execute(
                    "SELECT * FROM canonical_episode ORDER BY mapping_id,season,episode"
                )
            ],
            "season_correspondence": [
                tuple(r)
                for r in state.db.execute(
                    "SELECT * FROM season_correspondence ORDER BY title_id,native_season"
                )
            ],
        } == tables
    finally:
        state.close()


def test_failure_backoff_and_incomplete_evidence(tmp_path):
    state, tid, base = series(tmp_path)
    season = base + "/staffel-1"
    episode = season + "/episode-1"
    try:
        complete(state, tid, base, "title")
        complete(state, tid, season, "season")
        job = Job("tvsearch", season=1, episode=1)

        seed_work(
            state,
            tid,
            episode,
            "episode",
            due=NOW + 300,
            failures=2,
        )
        assert next_path(state, tid, job, NOW) is None
        assert next_path(state, tid, job, NOW + 300) == episode

        seed_work(
            state,
            tid,
            episode,
            "episode",
            due=NOW - 1,
            checked_at=NOW - 60,
            fingerprint="observed-evidence",
        )
        with state.db:
            state.db.execute("INSERT INTO observation_gap VALUES(?,?)", (episode, 1))
        assert next_path(state, tid, job, NOW) == episode

        with state.db:
            state.db.execute("UPDATE observation_gap SET unknown_languages=0")
            state.db.execute(
                "UPDATE work SET fingerprint=? WHERE path=?",
                ("unavailable:abc", episode),
            )
        assert next_path(state, tid, job, NOW) == episode

        complete(
            state,
            tid,
            episode,
            "episode",
            due=NOW - 1,
            checked_at=NOW - FRESH_SECONDS - 1,
        )
        assert next_path(state, tid, job, NOW) == episode
    finally:
        state.close()


def test_swapped_episode_mapping_wins_over_provider_coordinate_hint(tmp_path):
    state, tid, base = series(tmp_path)
    season1 = base + "/staffel-1"
    season2 = base + "/staffel-2"
    wrong_episode = season1 + "/episode-3"
    mapped_episode = season2 + "/episode-5"
    try:
        complete(state, tid, base, "title")
        seed_work(state, tid, season1, "season")
        seed_work(state, tid, season2, "season")
        seed_work(state, tid, wrong_episode, "episode")
        seed_work(state, tid, mapped_episode, "episode")
        add_mapping(
            state,
            tid,
            "aniworld.to",
            "tvdb",
            "123",
            (2, 5),
            mapped_episode,
            1,
            3,
        )
        job = Job("tvsearch", ids={"tvdb": "123"}, season=1, episode=3)

        assert next_path(state, tid, job, NOW) == season2

        complete(state, tid, season2, "season")
        assert next_path(state, tid, job, NOW) == mapped_episode
    finally:
        state.close()


def test_aniworld_film_special_mapping_returns_existing_film_path(tmp_path):
    state, tid, base = series(tmp_path)
    films = base + "/filme"
    film = films + "/film-2"
    try:
        complete(state, tid, base, "title")
        complete(state, tid, films, "season")
        seed_work(state, tid, film, "episode")
        add_mapping(
            state,
            tid,
            "aniworld.to",
            "tvdb",
            "123",
            (0, 2),
            film,
            0,
            2,
        )
        job = Job("tvsearch", ids={"tvdb": "123"}, season=0, episode=2)
        assert next_path(state, tid, job, NOW) == film
    finally:
        state.close()


def test_season_only_mapping_uses_reviewed_and_episode_derived_correspondence(tmp_path):
    state, tid, base = series(tmp_path)
    season1 = base + "/staffel-1"
    season2 = base + "/staffel-2"
    episode = season2 + "/episode-5"
    try:
        complete(state, tid, base, "title")
        seed_work(state, tid, season1, "season")
        seed_work(state, tid, season2, "season")
        mid, _ = add_mapping(
            state,
            tid,
            "aniworld.to",
            "tvdb",
            "123",
            (2, 5),
            episode,
            1,
            5,
        )
        job = Job("tvsearch", ids={"tvdb": "123"}, season=1)
        assert next_path(state, tid, job, NOW) == season2

        # Even without an explicit season row, an accepted episode map proves
        # the one native season.
        with state.db:
            state.db.execute(
                "INSERT INTO season_correspondence VALUES(?,?,?,?,?,'reviewed')",
                (tid, "tvdb", "123", 2, 1),
            )
        assert next_path(state, tid, job, NOW) == season2
        with state.db:
            state.db.execute("DELETE FROM season_correspondence")
        assert next_path(state, tid, job, NOW) == season2
        assert mid
    finally:
        state.close()


def test_season_only_checks_incomplete_details_inside_only_that_season(tmp_path):
    state, tid, base = series(tmp_path)
    season1 = base + "/staffel-1"
    season2 = base + "/staffel-2"
    episode1 = season1 + "/episode-1"
    episode2 = season1 + "/episode-2"
    other = season2 + "/episode-1"
    try:
        complete(state, tid, base, "title")
        complete(state, tid, season1, "season")
        complete(state, tid, episode1, "episode")
        seed_work(state, tid, episode2, "episode")
        seed_work(state, tid, other, "episode")
        job = Job("tvsearch", season=1)

        assert next_path(state, tid, job, NOW) == episode2
        complete(state, tid, episode2, "episode")
        assert next_path(state, tid, job, NOW) is None

        # A title-only search never fans out into arbitrary seasons.
        seed_work(state, tid, season2, "season")
        assert next_path(state, tid, Job("tvsearch"), NOW) is None
    finally:
        state.close()


def test_provider_coordinates_are_hints_and_foreign_paths_are_ignored(tmp_path):
    state, tid, base = series(tmp_path)
    season2 = base + "/staffel-2"
    episode = season2 + "/episode-4"
    foreign = "https://evil.invalid/episode-4"
    other_title = "/anime/stream/other/staffel-2/episode-4"
    try:
        complete(state, tid, base, "title")
        complete(state, tid, season2, "season")
        seed_work(state, tid, episode, "episode")
        seed_work(state, tid, foreign, "episode")
        seed_work(state, tid, other_title, "episode")

        job = Job("tvsearch", season=2, episode=4)
        assert next_path(state, tid, job, NOW) == episode
        assert next_path(state, tid, Job("tvsearch", season=2, episode=9), NOW) is None
        assert next_path(state, tid, Job("tvsearch", season=9, episode=1), NOW) is None
        assert next_path(state, tid, Job("tvsearch", season=2), NOW) is not None
    finally:
        state.close()


def test_known_series_can_inspect_single_differently_numbered_season(tmp_path):
    state, tid, base = series(tmp_path)
    try:
        complete(state, tid, base, "title")
        native = base + "/staffel-2"
        seed_work(state, tid, native, "season")
        mid = identity.mapping_id("aniworld.to", tid, "tvdb", "123")
        with state.db:
            state.db.execute(
                "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
                (mid, tid, "tvdb", "123", "test", "reviewed", NOW),
            )
        cold = Job("tvsearch", ids={"tvdb": "123"}, season=1, episode=1)
        assert next_path(state, tid, cold, NOW) == native
        assert next_path(state, tid, Job("tvsearch"), NOW) == native
        seed_work(state, tid, base + "/staffel-3", "season")
        assert next_path(state, tid, cold, NOW) is None
        assert not state.db.execute("SELECT 1 FROM canonical_episode").fetchone()
    finally:
        state.close()


def test_configured_refresh_cadence_applies_to_priority_work(tmp_path):
    state, tid, base = series(tmp_path)
    try:
        complete(state, tid, base, "title", checked_at=NOW - 3700)
        assert next_path(state, tid, Job("tvsearch"), NOW, fresh_s=3600) == base
    finally:
        state.close()


def test_stale_page_and_season_retry_keep_priority_without_hiding_ready_siblings(
    tmp_path,
):
    from catalog_core.providers.transport import AdmissionDeferred

    state, tid, base = series(tmp_path)
    season = base + "/staffel-1"
    first, second = season + "/episode-1", season + "/episode-2"
    try:
        job = Job("tvsearch", season=1)
        complete(state, tid, base, "title", due=NOW + 5, checked_at=NOW - FRESH_SECONDS)
        with pytest.raises(AdmissionDeferred) as deferred:
            next_path(state, tid, job, NOW)
        assert deferred.value.seconds == 5
        assert next_path(state, tid, job, NOW + 5) == base

        complete(state, tid, base, "title")
        complete(state, tid, season, "season")
        seed_work(state, tid, first, "episode", failures=1, due=NOW + 10)
        seed_work(state, tid, second, "episode")
        assert next_path(state, tid, job, NOW) == second
        seed_work(state, tid, second, "episode", failures=1, due=NOW + 7)
        with pytest.raises(AdmissionDeferred) as deferred:
            next_path(state, tid, job, NOW)
        assert deferred.value.seconds == 7
        assert next_path(state, tid, job, NOW + 7) == second
    finally:
        state.close()
