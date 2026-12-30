"""Shared local demand queue: strict payloads, dedupe, expiry and bounds."""

import sqlite3
from contextlib import closing
from dataclasses import FrozenInstanceError, fields, replace

import pytest

from catalog_core import demand
from catalog_core.json_codec import ContractError
from catalog_core.query import parse

PROVIDER = "aniworld.to"
NOW = 1_800_000_000


def tv(**params):
    return parse({"t": "tvsearch", "q": "Example Show", **params})


def movie(**params):
    return parse({"t": "movie", "q": "Example Movie", **params})


def test_job_fields_are_frozen_and_lifecycle_round_trips(tmp_path):
    query = tv(season="2", ep="3")
    key = demand.submit(tmp_path, PROVIDER, query, NOW)
    assert isinstance(key, str) and key
    assert [field.name for field in fields(demand.Job)] == [
        "key",
        "provider",
        "mode",
        "text",
        "ids",
        "season",
        "episode",
        "year",
        "created_at",
    ]
    assert demand.status(tmp_path, key, NOW) == "pending"
    assert demand.pending(tmp_path, PROVIDER, NOW) == [
        demand.Job(
            key=key,
            provider=PROVIDER,
            mode="tvsearch",
            text="example show",
            ids={},
            season=2,
            episode=3,
            year=None,
            created_at=NOW,
        )
    ]
    job = demand.pending(tmp_path, PROVIDER, NOW)[0]
    with pytest.raises(FrozenInstanceError):
        job.mode = "movie"

    demand.finish(tmp_path, key, NOW + 5, published=True)
    assert demand.status(tmp_path, key, NOW + 5) == "published"
    assert demand.pending(tmp_path, PROVIDER, NOW + 5) == []


def test_pending_is_oldest_first_and_provider_scoped(tmp_path):
    first = demand.submit(tmp_path, PROVIDER, tv(q="First Show"), NOW)
    second = demand.submit(tmp_path, PROVIDER, tv(q="Second Show"), NOW + 5)
    other = demand.submit(tmp_path, "s.to", tv(q="First Show"), NOW)
    assert first and second and other
    assert [job.key for job in demand.pending(tmp_path, PROVIDER, NOW + 10)] == [
        first,
        second,
    ]
    assert [job.key for job in demand.pending(tmp_path, "s.to", NOW + 10)] == [other]
    assert demand.pending(tmp_path, "filmo.to", NOW + 10) == []


def test_duplicate_submit_joins_pending_job_across_request_variants(tmp_path):
    first = parse(
        {
            "t": "tvsearch",
            "q": "  EXAMPLE---SHOW ",
            "season": "2",
            "ep": "3",
            "limit": "20",
            "maxage": "10",
            "cat": "5070",
        }
    )
    second = parse(
        {
            "t": "tvsearch",
            "q": "example show",
            "season": "2",
            "ep": "3",
            "limit": "100",
            "maxage": "30",
            "cat": "5000,5070",
        }
    )
    key = demand.submit(tmp_path, PROVIDER, first, NOW)
    assert key
    assert demand.submit(tmp_path, PROVIDER, second, NOW + 10) == key
    assert len(demand.pending(tmp_path, PROVIDER, NOW + 10)) == 1

    by_ids = parse({"t": "tvsearch", "tvdbid": "123", "tmdbid": "456"})
    reversed_ids = replace(by_ids, ids=dict(reversed(list(by_ids.ids.items()))))
    id_key = demand.submit(tmp_path, PROVIDER, by_ids, NOW)
    assert id_key
    assert demand.submit(tmp_path, PROVIDER, reversed_ids, NOW) == id_key


def test_duplicate_key_distinguishes_coordinates_provider_and_mode(tmp_path):
    base = demand.submit(tmp_path, PROVIDER, tv(q="Example Show", season="2"), NOW)
    episode = demand.submit(
        tmp_path, PROVIDER, tv(q="Example Show", season="2", ep="4"), NOW
    )
    other_provider = demand.submit(
        tmp_path, "s.to", tv(q="Example Show", season="2"), NOW
    )
    movie_2020 = demand.submit(
        tmp_path, PROVIDER, movie(q="Example Movie", year="2020"), NOW
    )
    movie_2021 = demand.submit(
        tmp_path, PROVIDER, movie(q="Example Movie", year="2021"), NOW
    )
    assert all(base and episode and other_provider and movie_2020 and movie_2021)
    assert len({base, episode, other_provider, movie_2020, movie_2021}) == 5


def test_movie_and_id_only_queries_validate_and_store_canonical_ids(tmp_path):
    query = parse(
        {
            "t": "movie",
            "tmdbid": "123",
            "imdbid": "1234567",
            "year": "2020",
        }
    )
    key = demand.submit(tmp_path, "filmo.to", query, NOW)
    assert key
    job = demand.pending(tmp_path, "filmo.to", NOW)[0]
    assert job.mode == "movie"
    assert job.text == ""
    assert job.ids == {"imdb": "tt1234567", "tmdb-movie": "123"}
    assert job.year == 2020


def test_expired_pending_job_is_not_returned_or_joined(tmp_path):
    key = demand.submit(tmp_path, PROVIDER, tv(), NOW)
    assert key
    assert demand.status(tmp_path, key, NOW + demand.PENDING_TTL - 1) == "pending"
    assert len(demand.pending(tmp_path, PROVIDER, NOW + demand.PENDING_TTL - 1)) == 1
    assert demand.status(tmp_path, key, NOW + demand.PENDING_TTL) == "expired"
    assert demand.pending(tmp_path, PROVIDER, NOW + demand.PENDING_TTL) == []
    replacement = demand.submit(tmp_path, PROVIDER, tv(), NOW + demand.PENDING_TTL)
    assert replacement and replacement != key


def test_completed_result_cools_down_for_three_hundred_seconds(tmp_path):
    key = demand.submit(tmp_path, PROVIDER, tv(), NOW)
    assert key
    finished = NOW + 10
    demand.finish(tmp_path, key, finished, published=True)
    assert demand.status(tmp_path, key, finished) == "published"
    assert demand.status(tmp_path, key, finished + demand.COOLDOWN - 1) == "published"
    assert (
        demand.submit(tmp_path, PROVIDER, tv(), finished + demand.COOLDOWN - 1) is None
    )
    replacement = demand.submit(tmp_path, PROVIDER, tv(), finished + demand.COOLDOWN)
    assert replacement and replacement != key
    # Completed rows stay readable while retained; only the cooldown suppresses
    # duplicate submissions.
    assert demand.status(tmp_path, key, finished + demand.COOLDOWN) == "published"

    missed = demand.submit(tmp_path, PROVIDER, tv(q="Different Show"), NOW)
    assert missed
    demand.finish(tmp_path, missed, NOW, published=False)
    assert demand.status(tmp_path, missed, NOW) == "miss"
    assert demand.submit(tmp_path, PROVIDER, tv(q="Different Show"), NOW + 1) is None


def test_stale_completion_cannot_finish_expired_or_replacement_job(tmp_path):
    old = demand.submit(tmp_path, PROVIDER, tv(), NOW)
    assert old
    expiry = NOW + demand.PENDING_TTL
    # A completion at or after expiry is stale and leaves the job expired.
    demand.finish(tmp_path, old, expiry, published=True)
    assert demand.status(tmp_path, old, expiry) == "expired"

    new = demand.submit(tmp_path, PROVIDER, tv(), expiry + 1)
    assert new and new != old
    demand.finish(tmp_path, old, expiry + 2, published=True)
    assert demand.status(tmp_path, new, expiry + 2) == "pending"
    assert [job.key for job in demand.pending(tmp_path, PROVIDER, expiry + 2)] == [new]

    demand.finish(tmp_path, new, expiry + 2, published=True)
    replacement = demand.submit(tmp_path, PROVIDER, tv(), expiry + demand.COOLDOWN + 2)
    assert replacement and replacement != new
    demand.finish(tmp_path, new, expiry + demand.COOLDOWN + 3, published=False)
    assert (
        demand.status(tmp_path, replacement, expiry + demand.COOLDOWN + 3) == "pending"
    )


def test_pending_capacity_is_bounded_and_duplicates_do_not_consume_slots(tmp_path):
    keys = []
    for index in range(demand.MAX_PENDING):
        query = tv(q=f"Show {index}")
        key = demand.submit(tmp_path, PROVIDER, query, NOW)
        assert key
        keys.append(key)
        # Duplicate joins never consume another capacity slot.
        assert demand.submit(tmp_path, PROVIDER, query, NOW) == key
    assert demand.submit(tmp_path, PROVIDER, tv(q="Overflow Show"), NOW) is None
    jobs = demand.pending(tmp_path, PROVIDER, NOW)
    assert [job.key for job in jobs] == keys
    assert [job.text for job in jobs] == [f"show {index}" for index in range(len(keys))]

    demand.finish(tmp_path, keys[0], NOW, published=True)
    replacement = demand.submit(tmp_path, PROVIDER, tv(q="Replacement Show"), NOW)
    assert replacement
    assert len(demand.pending(tmp_path, PROVIDER, NOW)) == demand.MAX_PENDING


def test_retained_rows_are_bounded_and_oldest_are_evicted(tmp_path):
    keys = []
    for index in range(demand.MAX_RETAINED + 20):
        key = demand.submit(tmp_path, PROVIDER, tv(q=f"Retained {index}"), NOW)
        assert key
        keys.append(key)
        demand.finish(tmp_path, key, NOW, published=index % 2 == 0)
    path = tmp_path / demand.FILENAME
    with closing(sqlite3.connect(path)) as db:
        count = db.execute(
            "SELECT count(*) FROM demand_job WHERE status<>'pending'"
        ).fetchone()[0]
    assert count == demand.MAX_RETAINED
    assert demand.status(tmp_path, keys[0], NOW) == "expired"
    assert demand.status(tmp_path, keys[-1], NOW) == "miss"


def test_unknown_job_is_expired_and_finish_is_a_noop(tmp_path):
    assert demand.pending(tmp_path, PROVIDER, NOW) == []
    assert demand.status(tmp_path, "unknown-key", NOW) == "expired"
    demand.finish(tmp_path, "unknown-key", NOW, published=True)
    assert demand.status(tmp_path, "unknown-key", NOW) == "expired"


@pytest.mark.parametrize(
    "query",
    [
        parse({"t": "search", "q": "Example Show"}),
        parse({"t": "tvsearch"}),
        parse({"t": "tvsearch", "q": "ab", "offset": "1"}),
        replace(tv(), text="Example Show"),
        replace(tv(), text="example  show"),
        replace(tv(), text="example-show"),
        replace(tv(), text="a"),
        replace(tv(), text="!!!", ids={}),
        parse({"t": "tvsearch", "q": "https://example.com/show"}),
        replace(tv(), text="https://example.com/show"),
        replace(tv(), ids={"imdb": "https://example.com/tt1234567"}),
        replace(tv(), ids={"tmdb-movie": "123"}),
        replace(movie(), ids={"tvdb": "123"}),
        replace(movie(), ids={"tmdb-tv": "123"}),
        replace(movie(), season=1),
        replace(tv(), season=None, episode=2),
        replace(tv(), year=1700),
    ],
)
def test_invalid_or_broad_demand_is_rejected(tmp_path, query):
    with pytest.raises(ContractError):
        demand.submit(tmp_path, PROVIDER, query, NOW)
    assert demand.pending(tmp_path, PROVIDER, NOW) == []


@pytest.mark.parametrize(
    "provider",
    ["unknown", "", None, "aniworld.to.evil"],
)
def test_unknown_provider_is_rejected(tmp_path, provider):
    with pytest.raises(ContractError):
        demand.submit(tmp_path, provider, tv(), NOW)
    with pytest.raises(ContractError):
        demand.pending(tmp_path, provider, NOW)


def test_invalid_keys_times_and_finish_result_are_rejected(tmp_path):
    with pytest.raises(ContractError):
        demand.submit(tmp_path, PROVIDER, tv(), -1)
    with pytest.raises(ContractError):
        demand.pending(tmp_path, PROVIDER, True)
    with pytest.raises(ContractError):
        demand.status(tmp_path, "", NOW)
    with pytest.raises(ContractError):
        demand.finish(tmp_path, "key", NOW, published=1)
    with pytest.raises(ContractError):
        demand.submit(tmp_path, PROVIDER, {"t": "tvsearch"}, NOW)


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("provider", "evil.example"),
        ("mode", "search"),
        ("text", "https://example.com/show"),
        ("text", "Example Show"),
        ("text", ""),
        ("ids", "not-json"),
        ("ids", '{"tvdb":"bad"}'),
        ("ids", '{"unknown":"123"}'),
        ("season", -1),
        ("episode", 99),
        ("year", 9999),
        ("created_at", -1),
    ],
)
def test_stored_payload_is_validated_on_read(tmp_path, column, value):
    key = demand.submit(tmp_path, PROVIDER, tv(), NOW)
    assert key
    path = tmp_path / demand.FILENAME
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(f"UPDATE demand_job SET {column}=? WHERE key=?", (value, key))
    with pytest.raises(ContractError):
        demand.status(tmp_path, key, NOW)
    if column == "provider":
        # The row no longer belongs to the provider-scoped pending query.
        assert demand.pending(tmp_path, PROVIDER, NOW) == []
    elif column == "created_at":
        # A negative timestamp is expired before payload deserialization.
        assert demand.pending(tmp_path, PROVIDER, NOW) == []
    else:
        with pytest.raises(ContractError):
            demand.pending(tmp_path, PROVIDER, NOW)


def test_sqlite_connection_uses_a_brief_timeout(tmp_path, monkeypatch):
    seen = []
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        seen.append(kwargs.get("timeout"))
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(demand.sqlite3, "connect", connect)
    assert demand.pending(tmp_path, PROVIDER, NOW) == []
    assert seen and all(timeout == demand.SQLITE_TIMEOUT for timeout in seen)
    assert 0 < demand.SQLITE_TIMEOUT <= 0.5


def test_concurrent_first_submissions_join_one_job(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    start = Barrier(6, timeout=5)

    def submit_once(_):
        start.wait()
        return demand.submit(tmp_path, PROVIDER, tv(season="1", ep="2"), NOW)

    with ThreadPoolExecutor(max_workers=6) as pool:
        keys = set(pool.map(submit_once, range(6)))
    assert len(keys) == 1
    assert [job.key for job in demand.pending(tmp_path, PROVIDER, NOW)] == list(keys)


def test_expiring_unretryable_attempt_preserves_replacement_and_completed_jobs(
    tmp_path,
):
    key = demand.submit(tmp_path, PROVIDER, tv(), NOW)
    demand.expire(tmp_path, key)
    assert demand.status(tmp_path, key, NOW) == "expired"
    replacement = demand.submit(tmp_path, PROVIDER, tv(), NOW)
    assert replacement and replacement != key
    demand.expire(tmp_path, key)
    assert demand.status(tmp_path, replacement, NOW) == "pending"
    demand.finish(tmp_path, replacement, NOW, published=True)
    demand.expire(tmp_path, replacement)
    assert demand.status(tmp_path, replacement, NOW) == "published"


def test_local_diagnostics_expire_with_job_and_do_not_create_database(tmp_path):
    assert demand.diagnostics(tmp_path, NOW) == []
    assert not (tmp_path / demand.FILENAME).exists()
    query = tv(season="0", ep="2")
    key = demand.submit(tmp_path, PROVIDER, query, NOW)
    demand.record(tmp_path, key, "discovery")
    demand.record(tmp_path, key, "cooldown", NOW + 80)
    assert demand.diagnostics(tmp_path, NOW + 10, query) == [
        demand.Diagnostic(PROVIDER, "pending", "cooldown", 10, NOW + 80)
    ]
    assert demand.diagnostics(tmp_path, NOW + 10, tv(season="1", ep="2")) == []
    demand.finish(tmp_path, key, NOW + 12, published=False)
    assert (
        demand.diagnostics(tmp_path, NOW + 15)[0].retry_at == NOW + 12 + demand.COOLDOWN
    )
    demand.prune(tmp_path, NOW + 12 + demand.COOLDOWN)
    demand.record(tmp_path, key, "publication")
    with closing(sqlite3.connect(tmp_path / demand.FILENAME)) as db:
        for table in ("demand_job", "demand_phase"):
            assert not db.execute(f"SELECT * FROM {table}").fetchall()
