"""Private queue recovery, cold collection and publication acknowledgement."""

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import pytest
from catalog_core import demand, demand_channel, identity, query
from catalog_core.providers.transport import Fetch

from catalog_worker import cli
from catalog_worker.aniworld import Link, Page
from catalog_worker.canonical import Enricher
from catalog_worker.collector import Collector, Ready
from catalog_worker.config import load
from catalog_worker.demand_runner import DemandRunner, Progress
from catalog_worker.read_catalog import publish, read_pointer
from catalog_worker.state import State

SITE = "aniworld.to"
TITLE = "/anime/stream/example"
SEASON = TITLE + "/staffel-1"
EPISODE = SEASON + "/episode-1"


def prepare(root):
    path = root / "worker.json"
    path.write_text(
        json.dumps(
            {
                "providers": {SITE: "https://fixture.invalid"},
                "canonical_sources": {"tv": "off", "movie": "off"},
                "state_dir": str(root / "state"),
                "output_dir": str(root / "read"),
                "source_id": "test-demand",
            }
        )
    )
    config = load(path)
    config.state_dir.mkdir()
    config.output_dir.mkdir()
    now = int(time.time())
    state = State(config.state_dir / f"{SITE}.sqlite", SITE)
    state.listing(Page((Link(TITLE, "Example"),), (), 0, None), now)
    with state.db:
        state.db.execute(
            "UPDATE signal_meta SET next_due=?,origin=?",
            (now + 3600, config.providers[SITE]),
        )
    publish(config, state, now)
    key = demand.submit(
        root,
        SITE,
        query.parse({"t": "tvsearch", "q": "Example", "season": "1", "ep": "1"}),
        now,
    )
    assert key
    return config, state, key


def test_restart_requeues_unpublished_evidence_and_respects_generation(tmp_path):
    config, state, key = prepare(tmp_path)
    collector = Collector(config, state, fetcher=object())
    enricher = Enricher(config.canonical_sources)
    wakeup = asyncio.Event()
    now = int(time.time())

    async def scenario():
        runner = DemandRunner(tmp_path, collector, enricher, wakeup)
        for path, page in (
            (TITLE, Page((Link(SEASON, "Season"),), (), 0, "Example")),
            (SEASON, Page((Link(EPISODE, "One"),), (), 0, None)),
            (EPISODE, Page((), ("de-dub",), 0, None, episode_title="One")),
        ):
            await runner.step()
            assert collector.priority_path == path
            plan = collector.prepare()
            assert plan.path == path and plan.work["interactive"]
            assert collector._priority_claim(now) is None
            collector.apply(Ready(plan, page))

        await runner.step()
        await runner.step()
        assert wakeup.is_set()
        # A failed export left the old pointer in place. The pending job must
        # reconstruct its target from the journal after losing all process state.
        wakeup.clear()
        assert read_pointer(config.output_dir)["revision"] == 1
        assert demand.status(tmp_path, key, now) == "pending"
        assert not demand_channel.hint(tmp_path, SITE)
        runner = DemandRunner(tmp_path, collector, enricher, wakeup)
        await runner.step()
        await runner.step()
        assert wakeup.is_set()
        assert collector.priority_path is None
        new = publish(config, state, now + 1)
        await runner.step()
        assert demand.status(tmp_path, key, now + 2) == "published"
        assert demand_channel.hint(tmp_path, SITE) == new["revision"] == 2

    try:
        asyncio.run(scenario())
    finally:
        state.close()


@pytest.mark.skipif(
    sys.platform != "linux", reason="real parser and publication subprocesses"
)
def test_daemon_serves_priority_before_normal_publication(tmp_path, monkeypatch):
    config, state, key = prepare(tmp_path)
    state.close()
    monkeypatch.setenv("CATALOG_DEMAND_DIR", str(tmp_path))
    pages = {
        "/anime/example": f'<h1>Example</h1><a href="{SEASON}">Season 1</a>',
        "/anime/example/staffel-1": f'<a href="{EPISODE}">One</a>',
        "/anime/example/staffel-1/episode-1": '<h1>Episode</h1><div class="hosterSiteVideo"><li data-lang-key="1" data-link-target="/redirect/unused"></li></div>',
    }
    starts = []

    async def fetch(origin, path, **options):
        await options["before_request"]()
        starts.append((path, time.monotonic()))
        return Fetch("ok", ("<html><body>" + pages[path] + "</body></html>").encode())

    monkeypatch.setattr(
        cli, "Collector", lambda cfg, ledger: Collector(cfg, ledger, fetcher=fetch)
    )

    async def scenario():
        worker = asyncio.create_task(cli.collect(tmp_path / "worker.json", False))
        try:
            async with asyncio.timeout(25):
                while demand.status(tmp_path, key, int(time.time())) == "pending":
                    if worker.done():
                        await worker
                    await asyncio.sleep(0.1)
            assert demand.status(tmp_path, key, int(time.time())) == "published"
            assert read_pointer(config.output_dir)["counts"]["release"] == 1
            assert demand_channel.hint(tmp_path, SITE) == 2
            assert [p for p, _ in starts] == list(pages)
            assert starts[-1][1] - starts[0][1] >= 3.95
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())


def test_deferred_page_does_not_block_a_second_search(tmp_path):
    config, state, first = prepare(tmp_path)
    now = int(time.time())
    second = demand.submit(
        tmp_path, SITE, query.parse({"t": "tvsearch", "q": "Another"}), now
    )
    other = "/anime/stream/another"
    with state.db:
        state.db.execute(
            "UPDATE work SET failures=1,due=? WHERE path=?", (now + 60, TITLE)
        )
        state.discover(Link(other, "Another"), now)
    collector = Collector(config, state, fetcher=object())
    runner = DemandRunner(
        tmp_path, collector, Enricher(config.canonical_sources), asyncio.Event()
    )

    async def scenario():
        await runner.step()
        assert runner.progress[first].resume_at >= now + 60
        assert demand.status(tmp_path, first, now) == "pending"
        await runner.step()
        assert collector.priority_path == other
        assert demand.status(tmp_path, second, now) == "pending"

    try:
        asyncio.run(scenario())
    finally:
        state.close()


def test_stale_listing_refresh_does_not_shortcut_retry(tmp_path):
    config, state, _ = prepare(tmp_path)
    runner = DemandRunner(
        tmp_path,
        Collector(config, state, fetcher=object()),
        Enricher(config.canonical_sources),
        asyncio.Event(),
    )
    try:
        now = state.meta()["listing_checked_at"]
        assert not runner.discovery_pending(now + 100)
        assert runner.discovery_pending(now + 1000)
        assert state.meta()["next_listing"] == now + 1000
        with state.db:
            state.db.execute("UPDATE worker_meta SET next_listing=?", (now + 2000,))
        assert not runner.discovery_pending(now + 1100)
        with state.db:
            state.db.execute("INSERT INTO listing_page(path) VALUES('/page-2')")
        assert runner.discovery_pending(now + 1100)
        assert state.meta()["next_listing"] == now + 2000
    finally:
        state.close()


def test_staged_listing_rechecks_local_candidates_before_expiry(tmp_path, monkeypatch):
    from catalog_worker import demand_runner
    from catalog_worker.demand_identity import resolve_candidates

    config, state, first = prepare(tmp_path)
    now = int(time.time())
    demand.expire(tmp_path, first)
    with state.db:
        state.db.execute("INSERT INTO listing_page(path) VALUES('/page-2')")
        state.db.execute(
            "UPDATE worker_meta SET next_listing=?, blocked_until=0", (now + 300,)
        )
    other = "/anime/stream/another"
    key = demand.submit(
        tmp_path,
        SITE,
        query.parse({"t": "tvsearch", "q": "Another", "season": "1", "ep": "1"}),
        now,
    )
    assert key
    clock = [now]
    monkeypatch.setattr(
        demand_runner,
        "time",
        SimpleNamespace(time=lambda: clock[0], monotonic=time.monotonic),
    )
    collector = Collector(config, state, fetcher=object())
    runner = DemandRunner(
        tmp_path, collector, Enricher(config.canonical_sources), asyncio.Event()
    )
    try:
        asyncio.run(runner.step())
        assert runner.progress[key].resume_at == now + 1
        assert state.meta()["next_listing"] == now + 300
        assert state.meta()["blocked_until"] == 0

        clock[0] = now + 2
        with state.db:
            state.discover(Link(other, "Another"), clock[0])
        job = demand.pending(tmp_path, SITE, clock[0])[0]
        assert resolve_candidates(state, job) == {identity.title_id(SITE, other)}

        clock[0] = now + 3
        asyncio.run(runner.step())
        assert collector.priority_path == other
        assert state.meta()["next_listing"] == now + 300
        assert state.meta()["blocked_until"] == 0
        assert not state.db.execute("SELECT 1 FROM request_start").fetchone()
        assert demand.status(tmp_path, key, clock[0]) == "pending"
    finally:
        state.close()


def test_remapped_episode_waits_for_provider_cooldown(tmp_path, monkeypatch):
    from catalog_worker import demand_runner

    config, state, key = prepare(tmp_path)
    now = int(time.time())
    calls = iter((None, EPISODE))
    monkeypatch.setattr(demand_runner, "next_path", lambda *args, **kwargs: next(calls))
    collector = Collector(config, state, fetcher=object())
    enricher = Enricher(config.canonical_sources)

    async def fake_tick(state, now, *, title_id=None):
        enricher.last_work = "unchanged"
        enricher.retry_after = 0
        return True

    monkeypatch.setattr(enricher, "tick", fake_tick)
    runner = DemandRunner(tmp_path, collector, enricher, asyncio.Event())
    tid = identity.title_id(SITE, TITLE)
    progress = Progress(title_id=tid)
    runner.progress[key] = progress
    with state.db:
        state.db.execute("UPDATE worker_meta SET blocked_until=?", (now + 60,))
    try:
        asyncio.run(runner.step())
        assert collector.priority_path is None
        assert progress.paths == set()
        assert progress.resume_at >= now + 60
    finally:
        state.close()


def test_same_second_unrelated_publication_cannot_acknowledge_miss(tmp_path):
    config, state, key = prepare(tmp_path)
    runner = DemandRunner(
        tmp_path,
        Collector(config, state, fetcher=object()),
        Enricher(config.canonical_sources),
        asyncio.Event(),
    )
    now = int(time.time())
    try:
        with state.db:
            state.db.execute(
                "UPDATE work SET due=?, checked_at=? WHERE path=?",
                (now + 14400, now, TITLE),
            )
            state.db.execute("UPDATE worker_meta SET published_at=?", (now,))
        asyncio.run(runner.step())
        assert demand.status(tmp_path, key, now) == "miss"
        assert not runner.wakeup.is_set()
    finally:
        state.close()


def test_requested_episode_can_advance_past_rss_backlog_but_not_targeted_retry(
    tmp_path,
):
    from catalog_worker.demand_paths import next_path

    config, state, _ = prepare(tmp_path)
    now = int(time.time())
    collector = Collector(config, state, fetcher=object())
    try:
        job = demand.pending(tmp_path, SITE, now)[0]
        title = state.claim(now)
        tid = title["title_id"]
        state.detail(title, Page((Link(SEASON, "Season"),), (), 0, "Example"), now)
        season = state.claim(now)
        state.detail(
            {**season, "targeted": True},
            Page((Link(EPISODE, "One"),), (), 0, None),
            now,
        )
        assert (
            state.db.execute(
                "SELECT due FROM work WHERE path=?", (EPISODE,)
            ).fetchone()[0]
            > now + 86400
        )
        assert next_path(state, tid, job, now) == EPISODE
        collector.priority_path = EPISODE
        with state.db:
            state.db.execute(
                "INSERT INTO signal_pending(path,due,first_observed,expected) VALUES(?,?,?,?)",
                (EPISODE, now + 600, now, "[]"),
            )
        assert next_path(state, tid, job, now) is None
        assert collector._priority_claim(now) is None
        with state.db:
            state.db.execute("DELETE FROM signal_pending WHERE path=?", (EPISODE,))
        assert collector._priority_claim(now)["path"] == EPISODE
    finally:
        state.close()


def test_restart_after_publication_before_first_journal_read(tmp_path):
    config, state, key = prepare(tmp_path)
    now = int(time.time())
    try:
        for page in (
            Page((Link(SEASON, "Season"),), (), 0, "Example"),
            Page((Link(EPISODE, "One"),), (), 0, None),
            Page((), ("de-dub",), 0, None, episode_title="One"),
        ):
            state.detail(state.claim(now), page, now)
        old_receipt = state.db.execute(
            "SELECT receipt FROM publication_meta"
        ).fetchone()[0]
        new = publish(config, state, now)
        new_receipt = state.db.execute(
            "SELECT receipt FROM publication_meta"
        ).fetchone()[0]
        assert not state.db.execute("SELECT 1 FROM publication_change").fetchone()
        runner = DemandRunner(
            tmp_path,
            Collector(config, state, fetcher=object()),
            Enricher(config.canonical_sources),
            asyncio.Event(),
        )
        # A pointer alone cannot prove the publisher acknowledged this revision.
        with state.db:
            state.db.execute("UPDATE publication_meta SET receipt=?", (old_receipt,))
        asyncio.run(runner.step())
        assert demand.status(tmp_path, key, now + 5) == "pending"
        assert not demand_channel.hint(tmp_path, SITE)
        assert runner.progress[key].resume_at > now
        runner.progress[key].resume_at = 0
        with state.db:
            state.db.execute("UPDATE publication_meta SET receipt=?", (new_receipt,))
        asyncio.run(runner.step())
        assert demand.status(tmp_path, key, now + 5) == "published"
        assert demand_channel.hint(tmp_path, SITE) == new["revision"] == 2
        assert not runner.wakeup.is_set()
    finally:
        state.close()


def test_title_batch_skips_duplicate_requests_and_reader_must_open(tmp_path):
    from catalog_core.providers.aniworld import EpisodeRow
    from catalog_worker.read_catalog import database_file

    config, state, key = prepare(tmp_path)
    collector = Collector(config, state, fetcher=object())
    runner = DemandRunner(
        tmp_path, collector, Enricher(config.canonical_sources), asyncio.Event()
    )
    now = int(time.time())

    async def scenario():
        await runner.step()
        plan = collector.prepare()
        assert plan.path == TITLE
        page = Page(
            (Link(SEASON, "Season"), Link(EPISODE, "One")),
            (),
            0,
            "Example",
            episodes=(EpisodeRow(EPISODE, "One", languages=("de-dub",)),),
        )
        collector.apply(Ready(plan, page))
        await runner.step()
        assert collector.priority_path is None
        assert state.db.execute("SELECT count(*) FROM release").fetchone()[0] == 1
        assert not state.db.execute("SELECT 1 FROM season_batch_checkpoint").fetchone()
        pointer = publish(config, state, now)
        database_file(config.output_dir, pointer).unlink()
        second = demand.submit(
            tmp_path,
            SITE,
            query.parse(
                {"t": "tvsearch", "q": "Unknown Show", "season": "1", "ep": "2"}
            ),
            now,
        )
        await runner.step()
        assert demand.status(tmp_path, second, now) == "miss"
        assert any(
            row.phase == "publication_failed"
            for row in demand.diagnostics(tmp_path, now)
        )
        assert demand.status(tmp_path, key, now) == "pending"
        assert not demand_channel.hint(tmp_path, SITE)
        runner.progress[key].resume_at = 0
        repaired = publish(config, state, now + 1)
        await runner.step()
        assert demand.status(tmp_path, key, now) == "published"
        assert demand_channel.hint(tmp_path, SITE) == repaired["revision"]

    try:
        asyncio.run(scenario())
    finally:
        state.close()


def test_resolved_demand_honors_full_canonical_cooldown(tmp_path):
    from catalog_worker.canonical import ORIGIN, RADARR_ORIGIN

    config, state, key = prepare(tmp_path)
    now = int(time.time())
    try:
        enricher = Enricher({"tv": "skyhook", "movie": "radarr"}, clock=lambda: now)
        enricher.cooldowns.pause(ORIGIN, 3600, now)
        enricher.cooldowns.pause(RADARR_ORIGIN, 3600, now)
        runner = DemandRunner(
            tmp_path,
            Collector(config, state, fetcher=object()),
            enricher,
            asyncio.Event(),
        )
        with state.db:
            state.db.execute("UPDATE work SET checked_at=?,due=?", (now, now + 14400))
        asyncio.run(runner.step())
        assert runner.progress[key].resume_at >= now + 3600
        (diagnostic,) = demand.diagnostics(tmp_path, now)
        assert diagnostic.phase == "cooldown" and diagnostic.retry_at >= now + 3600
    finally:
        state.close()
