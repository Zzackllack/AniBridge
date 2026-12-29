"""Origin pauses are shared, restart-safe, bounded and fail closed."""

import asyncio
import json

import pytest
from catalog_core.providers.transport import AdmissionDeferred, Fetch
from test_canonical import NOW

from catalog_worker.canonical import Enricher
from catalog_worker.canonical_failures import CanonicalUnavailable


@pytest.mark.parametrize(
    "status,outcome", [(429, "rate_limited"), (503, "transport_failure")]
)
def test_origin_pause_survives_new_enricher_and_leaves_other_origin_available(
    tmp_path, status, outcome
):
    path = tmp_path / "canonical-cooldowns.json"
    calls = []
    clock = [NOW + 0.25]

    async def fetch(origin, route, **kwargs):
        calls.append(origin)
        return (
            Fetch(outcome, status=status, retry_after=600)
            if len(calls) == 1
            else Fetch("ok", b"{}")
        )

    async def scenario():
        first = Enricher({}, fetcher=fetch, clock=lambda: clock[0], cooldown_file=path)
        with pytest.raises(CanonicalUnavailable):
            await first.request("/v2/tvdb/search")
        restarted = Enricher(
            {}, fetcher=fetch, clock=lambda: clock[0], cooldown_file=path
        )
        with pytest.raises(AdmissionDeferred) as pause:
            await restarted.request("/v2/tvdb/search")
        assert pause.value.seconds == 601 and len(calls) == 1
        await restarted.request("/v1/movie/1", origin="https://api.radarr.video")
        clock[0] = NOW + 601
        await restarted.request("/v2/tvdb/search")
        assert len(calls) == 3

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "payload",
    [
        b"broken",
        b"x" * 4097,
        b'{"version":1,"until":{"https://unexpected.invalid":100}}',
        b'{"version":1,"until":{"https://skyhook.sonarr.tv":true}}',
    ],
)
def test_corrupt_pause_file_refuses_startup(tmp_path, payload):
    path = tmp_path / "canonical-cooldowns.json"
    path.write_bytes(payload)
    with pytest.raises(ValueError):
        Enricher({}, cooldown_file=path)


def test_failed_pause_write_is_fatal_and_keeps_last_complete_file(
    tmp_path, monkeypatch
):
    from catalog_worker.source_cooldowns import CooldownWriteError, SourceCooldowns

    path = tmp_path / "canonical-cooldowns.json"
    pause = SourceCooldowns(path)
    pause.pause("https://skyhook.sonarr.tv", 60, NOW)
    before = path.read_bytes()

    def failed(*args):
        raise OSError("injected storage failure")

    monkeypatch.setattr("catalog_worker.source_cooldowns.atomic_write", failed)
    with pytest.raises(CooldownWriteError):
        pause.pause("https://skyhook.sonarr.tv", 600, NOW)
    assert path.read_bytes() == before
    assert json.loads(before)["until"]["https://skyhook.sonarr.tv"] == NOW + 60


def test_clear_cooldown_deduplicates_repeated_origin_arguments(tmp_path):
    from catalog_worker.source_cooldowns import SourceCooldowns, clear

    path = tmp_path / "canonical-cooldowns.json"
    SourceCooldowns(path).pause("https://skyhook.sonarr.tv", 60, NOW)
    assert (
        clear(
            path,
            [
                "https://skyhook.sonarr.tv",
                "https://skyhook.sonarr.tv",
            ],
        )
        == 1
    )
    assert SourceCooldowns(path).until == {}


def test_worker_backup_retains_origin_pause_and_fractional_admission(tmp_path):
    from test_pipeline import collectors

    from catalog_worker.backup import backup
    from catalog_worker.source_cooldowns import FILENAME, SourceCooldowns
    from catalog_worker.state import State

    group = collectors(tmp_path)
    try:
        config = group[0].config
        SourceCooldowns(tmp_path / FILENAME).pause(
            "https://skyhook.sonarr.tv", 600, NOW
        )
        assert group[0].state.allow_request(NOW + 0.125, 0.2, 18000)
        root = backup(config)
        assert (
            SourceCooldowns(root / FILENAME).delay("https://skyhook.sonarr.tv", NOW)
            == 600
        )
        copied = State(root / "aniworld.to.sqlite", "aniworld.to")
        try:
            assert (
                copied.db.execute("SELECT min(at) FROM request_start").fetchone()[0]
                == NOW + 0.125
            )
        finally:
            copied.close()
    finally:
        for collector in group:
            collector.state.close()


@pytest.mark.parametrize("movie_source", ["radarr", "tmdb"])
@pytest.mark.parametrize("paused_kind", ["series", "movie"])
def test_mixed_queue_skips_paused_source_without_deferring_its_titles(
    tmp_path, movie_source, paused_kind
):
    from catalog_core.identity import title_id
    from test_movie_canonical import MOVIE as TMDB_MOVIE
    from test_radarr_movie_canonical import MOVIE as RADARR_MOVIE
    from test_radarr_movie_canonical import ready

    state, _ = ready(tmp_path)
    series_path = "/series/example"
    series_id = title_id(state.provider, series_path)
    with state.db:
        state.db.execute(
            "INSERT INTO title VALUES(?,?,?,'Example Series','example-series','series',2020,?,?,'complete')",
            (series_id, series_path, "example-series", series_path, NOW),
        )
        state.db.execute(
            "INSERT INTO title_schedule VALUES(?,?,?,?)", (series_id, NOW, NOW, NOW)
        )
        state.db.execute("INSERT INTO mapping_input(title_id) VALUES(?)", (series_id,))
        state.db.execute(
            "UPDATE mapping_input SET next_due=-1 WHERE title_id IN (SELECT title_id FROM title WHERE media_type=?)",
            (paused_kind,),
        )
    paused_before = tuple(
        state.db.execute(
            "SELECT m.* FROM mapping_input m JOIN title t USING(title_id) WHERE t.media_type=?",
            (paused_kind,),
        ).fetchone()
    )
    sources = {"movie": movie_source}
    if movie_source == "tmdb":
        token = tmp_path / "fixture-token"
        token.write_text("fixture-token")
        sources["tmdb_token_file"] = str(token)
    calls = []

    async def fetch(origin, path, **kwargs):
        calls.append(origin)
        if origin == "https://api.radarr.video":
            payload = [RADARR_MOVIE] if "/imdb/" in path else RADARR_MOVIE
        elif origin == "https://api.themoviedb.org":
            payload = (
                {"movie_results": [TMDB_MOVIE]} if "/find/" in path else TMDB_MOVIE
            )
        else:
            series = {
                "tvdbId": 456,
                "title": "Example Series",
                "year": 2020,
                "episodes": [],
            }
            payload = [series] if "/search" in path else series
        return Fetch("ok", json.dumps(payload).encode())

    e = Enricher(sources, fetcher=fetch, clock=lambda: NOW)
    movie_origin = (
        "https://api.radarr.video"
        if movie_source == "radarr"
        else "https://api.themoviedb.org"
    )
    paused_origin = (
        "https://skyhook.sonarr.tv" if paused_kind == "series" else movie_origin
    )
    e.cooldowns.pause(paused_origin, 600, NOW)
    try:
        assert asyncio.run(e.tick(state, NOW))
        assert calls and paused_origin not in calls
        assert (
            tuple(
                state.db.execute(
                    "SELECT m.* FROM mapping_input m JOIN title t USING(title_id) WHERE t.media_type=?",
                    (paused_kind,),
                ).fetchone()
            )
            == paused_before
        )
        assert (
            state.db.execute("SELECT count(*) FROM canonical_title").fetchone()[0] > 0
        )
    finally:
        state.close()


def test_operator_override_clears_a_persisted_origin_cooldown(tmp_path):
    from catalog_worker.source_cooldowns import FILENAME, SourceCooldowns, clear

    path = tmp_path / FILENAME
    origin = "https://skyhook.sonarr.tv"
    SourceCooldowns(path).pause(origin, 86400, NOW)
    assert SourceCooldowns(path).delay(origin, NOW) == 86400
    assert clear(path, [origin]) == 1
    assert SourceCooldowns(path).delay(origin, NOW) == 0
    assert clear(path, [origin]) == 0
    with pytest.raises(ValueError, match="unexpected canonical cooldown origin"):
        clear(path, ["https://unexpected.invalid"])


def test_cross_process_cooldown_writes_merge_and_readers_refresh(tmp_path):
    """Two private snapshots must not erase each other's Retry-After."""
    from catalog_worker.source_cooldowns import FILENAME, SourceCooldowns, clear

    path = tmp_path / FILENAME
    skyhook, radarr = "https://skyhook.sonarr.tv", "https://api.radarr.video"
    collector = SourceCooldowns(path)
    one_off = SourceCooldowns(path)
    # Each process loaded the receipt before the other wrote anything.
    collector.pause(skyhook, 600, NOW)
    one_off.pause(radarr, 900, NOW)
    surviving = SourceCooldowns(path)
    assert surviving.delay(skyhook, NOW) == 600
    assert surviving.delay(radarr, NOW) == 900
    # A long-lived instance observes a later clear from the other process.
    assert collector.delay(skyhook, NOW) == 600
    assert clear(path, [skyhook]) == 1
    assert collector.delay(skyhook, NOW) == 0
    assert one_off.delay(radarr, NOW) == 900


def test_busy_cooldown_writer_fails_closed_without_an_unbounded_wait(
    tmp_path, monkeypatch
):
    import fcntl

    from catalog_worker import source_cooldowns

    path = tmp_path / source_cooldowns.FILENAME
    origin = "https://skyhook.sonarr.tv"
    receipt = source_cooldowns.SourceCooldowns(path)
    receipt.pause(origin, 600, NOW)
    before = path.read_bytes()
    monkeypatch.setattr(source_cooldowns, "LOCK_TIMEOUT_S", 0.01)
    with path.with_name(path.name + ".lock").open("a+b") as other:
        fcntl.flock(other.fileno(), fcntl.LOCK_EX)
        with pytest.raises(source_cooldowns.CooldownWriteError):
            receipt.pause(origin, 1200, NOW)
    assert path.read_bytes() == before
    assert receipt.delay(origin, NOW) == 600
