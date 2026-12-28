"""Demand resolution uses read-only, title-level ledger evidence."""

from dataclasses import dataclass, field

import pytest
from catalog_core.identity import mapping_id, search_key, title_id

from catalog_worker.demand_identity import resolve
from catalog_worker.state import State

NOW = 1800000000
PROVIDER = "aniworld.to"


@dataclass(frozen=True)
class Job:
    provider: str = PROVIDER
    mode: str = "tvsearch"
    text: str = ""
    ids: dict[str, str] = field(default_factory=dict)
    season: int | None = None
    episode: int | None = None
    year: int | None = None
    created_at: int = NOW
    key: str = "search"


@pytest.fixture
def state(tmp_path):
    value = State(tmp_path / "worker.sqlite", PROVIDER)
    try:
        yield value
    finally:
        value.close()


def add_title(
    state,
    path,
    name,
    *,
    media_type="series",
    year=2020,
    aliases=(),
    explicit_imdb=None,
):
    tid = title_id(state.provider, path)
    with state.db:
        state.db.execute(
            "INSERT INTO title VALUES(?,?,?,?,?,?,?,?,?,'complete')",
            (
                tid,
                path,
                path.rstrip("/").rsplit("/", 1)[1],
                name,
                search_key(name),
                media_type,
                year,
                path,
                NOW,
            ),
        )
        for alias in aliases:
            state.db.execute(
                "INSERT INTO alias VALUES(?,?,?)",
                (tid, search_key(alias), alias),
            )
        if explicit_imdb is not None:
            state.db.execute(
                "INSERT INTO mapping_input(title_id,explicit_imdb) VALUES(?,?)",
                (tid, explicit_imdb),
            )
    return tid


def add_id(
    state,
    tid,
    namespace,
    external_id,
    *,
    evidence="reviewed",
):
    with state.db:
        state.db.execute(
            "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
            (
                mapping_id(state.provider, tid, namespace, external_id),
                tid,
                namespace,
                external_id,
                "fixture",
                evidence,
                NOW,
            ),
        )


def count(state, table):
    return state.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_unique_external_id_wins_over_text_year_and_names(state):
    tid = add_title(state, "/stream/example", "Example", year=2020)
    add_id(state, tid, "tvdb", "123")
    job = Job(
        text="unrelated",
        ids={"tvdb": "123"},
        year=1999,
    )
    assert resolve(state, job, names=("Other",)) == tid


def test_explicit_imdb_is_trustworthy_and_not_persisted(state):
    tid = add_title(state, "/stream/example", "Example", explicit_imdb="tt1234567")
    before = count(state, "canonical_title")
    assert (
        resolve(
            state,
            Job(text="", ids={"imdb": "tt1234567"}, year=2020),
        )
        == tid
    )
    assert count(state, "canonical_title") == before
    assert count(state, "work") == 0


def test_ambiguous_external_id_stays_unresolved(state):
    first = add_title(state, "/stream/one", "One")
    second = add_title(state, "/stream/two", "Two")
    add_id(state, first, "tvdb", "123")
    add_id(state, second, "tvdb", "123")
    assert (
        resolve(
            state,
            Job(ids={"tvdb": "123"}, text="One", year=2020),
            names=("One",),
        )
        is None
    )


def test_conflicting_provided_identifier_excludes_candidate(state):
    conflicting = add_title(state, "/stream/conflict", "Conflict")
    add_id(state, conflicting, "tvdb", "123")
    add_id(state, conflicting, "imdb", "tt1111111")
    matching = add_title(state, "/stream/matching", "Matching")
    add_id(state, matching, "imdb", "tt2222222")
    assert (
        resolve(
            state,
            Job(ids={"tvdb": "123", "imdb": "tt2222222"}, year=2020),
        )
        == matching
    )


def test_only_conflicting_candidate_returns_none(state):
    tid = add_title(state, "/stream/example", "Example")
    add_id(state, tid, "tvdb", "123")
    add_id(state, tid, "imdb", "tt1111111")
    assert (
        resolve(
            state,
            Job(text="Example", ids={"tvdb": "123", "imdb": "tt9999999"}, year=2020),
        )
        is None
    )


def test_exact_normalized_title_and_alias_match_with_year_and_kind(state):
    series = add_title(
        state,
        "/stream/example",
        "Example: Show",
        aliases=("Example Alt",),
        year=2020,
    )
    movie = add_title(
        state,
        "/stream/example-movie",
        "Example: Show",
        media_type="movie",
        year=2020,
    )
    assert (
        resolve(state, Job(mode="tvsearch", text=" example show ", year=2020)) == series
    )
    assert resolve(state, Job(mode="tvsearch", text="EXAMPLE ALT", year=2020)) == series
    assert resolve(state, Job(mode="movie", text="example show", year=2020)) == movie


def test_fallback_matches_without_year_and_rejects_only_conflicting_year(state):
    tid = add_title(state, "/stream/example", "Example Show", year=2020)
    assert resolve(state, Job(text="example show")) == tid
    assert resolve(state, Job(text="example show", year=2020)) == tid
    assert resolve(state, Job(text="example show", year=2021)) is None
    assert resolve(state, Job(mode="movie", text="example show")) is None
    assert resolve(state, Job(text="example", year=2020)) is None
    assert resolve(state, Job(text="example show extra", year=2020)) is None


def test_discovered_title_without_year_matches_explicit_job_year(state):
    tid = add_title(state, "/stream/example", "Example Show", year=None)
    assert resolve(state, Job(text="example show", year=2020)) == tid
    assert resolve(state, Job(text="example show")) == tid


def test_ambiguous_exact_title_or_alias_stays_unresolved(state):
    first = add_title(state, "/stream/one", "Same", aliases=("Shared",))
    second = add_title(state, "/stream/two", "Same", aliases=("Shared",))
    assert first != second
    assert resolve(state, Job(text="same")) is None
    assert resolve(state, Job(text="same", year=2020)) is None
    assert resolve(state, Job(text="shared")) is None
    assert resolve(state, Job(text="shared", year=2020)) is None


def test_names_hint_for_bare_id_requires_exact_unconflicted_candidate(state):
    candidate = add_title(state, "/stream/example", "Example Show", year=2020)
    job = Job(mode="tvsearch", ids={"tvdb": "123"}, year=2020)
    assert resolve(state, job, names=("Example Show",)) == candidate
    add_id(state, candidate, "tvdb", "999")
    assert resolve(state, job, names=("Example Show",)) is None


def test_provider_mode_and_malformed_ids_do_not_resolve(state):
    tid = add_title(state, "/stream/example", "Example")
    add_id(state, tid, "tvdb", "123")
    assert resolve(state, Job(provider="s.to", ids={"tvdb": "123"})) is None
    assert resolve(state, Job(mode="search", ids={"tvdb": "123"})) is None
    assert resolve(state, Job(mode="movie", ids={"tvdb": "123"}, year=2020)) is None
    assert resolve(state, Job(mode="tvsearch", ids={"tvdb": "bad"}, year=2020)) is None


def test_resolution_queries_only_title_level_evidence(state):
    tid = add_title(state, "/stream/example", "Example", year=2020)
    add_id(state, tid, "tvdb", "123")
    statements = []
    state.db.set_trace_callback(statements.append)
    try:
        assert resolve(state, Job(ids={"tvdb": "123"}, year=2020)) == tid
        assert resolve(state, Job(text="example", year=2020)) == tid
    finally:
        state.db.set_trace_callback(None)
    forbidden = ("entity", "canonical_episode", "canonical_hint", "release")
    for statement in statements:
        if not statement.lstrip().upper().startswith("SELECT"):
            continue
        lowered = statement.lower()
        assert not any(f" {table}" in lowered for table in forbidden)
