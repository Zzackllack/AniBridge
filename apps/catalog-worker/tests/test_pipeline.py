"""Pipeline independence, bounded admission, publication independence and recovery."""

import asyncio
import sqlite3
import sys

import pytest

from catalog_worker.aniworld import Link, Page
from catalog_worker.collector import Collector, Plan, Ready
from catalog_worker.config import LIMITS, Config
from catalog_worker.pipeline import Pipeline
from catalog_worker.state import State

NOW = 1800000000


def collectors(tmp_path, **limits):
    defaults = {key: bounds[0] for key, bounds in LIMITS.items()}
    defaults.update(limits)
    origins = {
        p: "https://fixture.invalid" for p in ("aniworld.to", "s.to", "megakino")
    }
    config = Config(
        origins,
        {"tv": "off"},
        tmp_path,
        tmp_path / "output",
        tmp_path / "key",
        "fixture",
        "127.0.0.1",
        1,
        defaults,
    )
    result = []
    for provider in origins:
        state = State(tmp_path / f"{provider}.sqlite", provider)
        prefix = {
            "aniworld.to": "/anime/stream/",
            "s.to": "/serie/",
            "megakino": "/films/",
        }[provider]
        paths = [
            prefix + name if provider != "megakino" else prefix + f"{n + 1}-{name}.html"
            for n, name in enumerate(("first", "second"))
        ]
        state.listing(Page(tuple(Link(p, "Example") for p in paths), (), 0, None), NOW)
        # These tests isolate writer/circuit behavior; recent-route integration
        # is exercised by test_signal_collector with the default enabled.
        with state.db:
            state.db.execute(
                "UPDATE signal_meta SET next_due=?,origin=?",
                (NOW + 86400, "https://fixture.invalid"),
            )
        result.append(Collector(config, state, clock=lambda: NOW))
    return result


def test_slow_provider_and_writer_error_do_not_stop_others(tmp_path):
    group = collectors(tmp_path)
    events = []

    async def scenario():
        stalled = asyncio.Event()

        async def collect(collector, plan):
            if collector.state.provider == "aniworld.to":
                await stalled.wait()
            await asyncio.sleep(0.005)
            return Ready(plan, Page((), (), 0, "Observed"))

        for c in group:
            c.collect = lambda plan, c=c: collect(c, plan)
        original = group[1].apply
        failures = 0

        def failing(ready):
            nonlocal failures
            if failures == 0:
                failures += 1
                raise sqlite3.OperationalError("injected writer failure")
            original(ready)

        group[1].apply = failing
        pipeline = Pipeline(group, lambda *args: events.append(args))
        task = asyncio.create_task(pipeline.run())
        try:
            async with asyncio.timeout(2):
                while (
                    not group[2]
                    .state.db.execute("SELECT 1 FROM work WHERE checked_at IS NOT NULL")
                    .fetchone()
                ):
                    await asyncio.sleep(0.01)
            assert not task.done()
            assert failures == 1
            assert (
                group[0]
                .state.db.execute(
                    "SELECT count(*) FROM work WHERE checked_at IS NOT NULL"
                )
                .fetchone()[0]
                == 0
            )
            assert pipeline.max_fetching <= 4
            assert pipeline.max_ready <= 32
            assert all(n <= 2 for n in pipeline.busy.values())
            stalled.set()
            async with asyncio.timeout(2):
                while (
                    not group[0]
                    .state.db.execute("SELECT 1 FROM work WHERE checked_at IS NOT NULL")
                    .fetchone()
                ):
                    await asyncio.sleep(0.01)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert not any(pipeline.busy.values())
        # Failed transactions leave the durable lease, not an admitted checkpoint.
        row = (
            group[1]
            .state.db.execute("SELECT * FROM work WHERE checked_at IS NULL")
            .fetchone()
        )
        assert row and row["lease_until"] == NOW + 120
        assert group[1].state.claim(NOW + 121)

    try:
        asyncio.run(scenario())
    finally:
        for c in group:
            c.state.close()


@pytest.mark.parametrize("queue_size", [1, 32])
def test_acknowledgement_and_queue_bound_stop_reservation(tmp_path, queue_size):
    group = collectors(tmp_path, ready_queue_size=queue_size)
    # Reservation is bounded by retained-result capacity, fetch concurrency and
    # the number of producers, independently of event-loop scheduling.
    expected = min(len(group) * 2, LIMITS["fetch_concurrency"][0], queue_size)

    async def scenario():
        parsed = []
        admitted = asyncio.Event()

        async def collect(c, plan):
            parsed.append((c.state.provider, plan.path))
            if len(parsed) == expected:
                admitted.set()
            # Park every admitted producer inside its page until the test has
            # observed the bound; no wall-clock sleep decides the assertion.
            await admitted.wait()
            return Ready(plan, Page((), (), 0, "Observed"))

        for c in group:
            c.collect = lambda plan, c=c: collect(c, plan)
        pipeline = Pipeline(group, lambda *args: None)
        # No writer yet: all admitted producers must await acknowledgement.
        tasks = [
            asyncio.create_task(pipeline.producer(c, True))
            for c in group
            for _ in range(2)
        ]
        try:
            async with asyncio.timeout(2):
                await admitted.wait()
            assert len(parsed) == expected
            assert pipeline.ready.qsize() <= queue_size
            assert all(not t.done() for t in tasks)
            writer = asyncio.create_task(pipeline.writer())
            try:
                async with asyncio.timeout(2):
                    await asyncio.gather(*tasks)
                await pipeline.ready.join()
            finally:
                writer.cancel()
                await asyncio.gather(writer, return_exceptions=True)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        asyncio.run(scenario())
    finally:
        for c in group:
            c.state.close()


def test_providers_can_keep_collecting_with_an_independent_publisher(tmp_path):
    group = collectors(tmp_path)

    async def scenario():
        pipeline = Pipeline(group, lambda *args: None)
        for collector in group:
            collector.collect = lambda plan: asyncio.sleep(
                0, result=Ready(plan, Page((), (), 0, "Observed"))
            )
        writer = asyncio.create_task(pipeline.writer())
        try:
            assert all(await asyncio.gather(*(pipeline.page(c) for c in group)))
        finally:
            writer.cancel()
            await asyncio.gather(writer, return_exceptions=True)

    try:
        asyncio.run(scenario())
    finally:
        for c in group:
            c.state.close()


def test_deterministic_payload_rejection_records_backoff_not_a_refetch_loop(tmp_path):
    """A poison page must leave a durable failure receipt, not expire and retry."""
    from catalog_core import release_metadata

    limits = {key: bounds[0] for key, bounds in LIMITS.items()}
    config = Config(
        {"filmo.to": "https://fixture.invalid"},
        {"tv": "off"},
        tmp_path,
        tmp_path / "output",
        tmp_path / "key",
        "fixture",
        "127.0.0.1",
        1,
        limits,
    )
    state = State(tmp_path / "filmo.to.sqlite", "filmo.to")
    state.listing(Page((Link("/movies/example", "Poster Name"),), (), 0, None), NOW)
    collector = Collector(config, state, clock=lambda: NOW)
    try:
        work = state.claim(NOW)
        plan = Plan(NOW, False, work, work["path"])
        offer = release_metadata.validate(
            {
                "variant_anchor": "817:provider-row",
                "native_id": "817",
                "host": "VOE",
                "language_label": "Deutsch Dub",
                "audio_languages": ["deu"],
                "subtitle_languages": None,
                "audio_role": "dubbed",
                "subtitle_mode": "unknown",
                "quality": {"labels": ["1080p"], "source": "web", "resolution": 1080},
            }
        )
        ready = Ready(plan, Page((), (), 0, "Title", offers=(offer, offer)))
        with pytest.raises(ValueError, match="duplicate source variant"):
            collector.apply(ready)
        row = state.db.execute(
            "SELECT * FROM work WHERE path=?", (plan.path,)
        ).fetchone()
        assert row["failures"] == 1 and row["lease_until"] == 0
        assert row["due"] == NOW + 3600
        receipt = state.db.execute("SELECT * FROM work_failure").fetchone()
        assert (receipt["outcome"], receipt["parser_reason"]) == (
            "unexpected_structure",
            "structure_changed",
        )
        assert state.meta()["state"] == "parser_error"
        # Until the durable deadline the same page is not re-claimed at all.
        assert state.claim(NOW + 1) is None or state.claim(NOW + 1)["path"] != plan.path
        retry = state.claim(NOW + 3600)
        assert retry["path"] == plan.path and retry["failures"] == 1
        again = Ready(
            Plan(NOW + 3600, False, retry, retry["path"]),
            Page((), (), 0, "Title", offers=(offer, offer)),
        )
        with pytest.raises(ValueError, match="duplicate source variant"):
            collector.apply(again)
        escalated = state.db.execute(
            "SELECT failures,due FROM work WHERE path=?", (plan.path,)
        ).fetchone()
        assert escalated["failures"] == 2
        assert escalated["due"] > retry["due"]
    finally:
        state.close()


def test_rejected_page_clears_its_sql_deadline_before_failure_checkpoint(
    tmp_path, monkeypatch
):
    group = collectors(tmp_path)
    collector = group[0]
    state = collector.state
    work = state.claim(NOW)
    plan = Plan(NOW, False, work, work["path"])

    def reject(_ready):
        # A rejected page can consume its remaining SQL budget. Its durable
        # recovery checkpoint must still run after the observation rolls back.
        state.db.set_progress_handler(lambda: 1, 1)
        raise ValueError("invalid provider payload")

    monkeypatch.setattr(collector, "_apply", reject)
    try:
        with pytest.raises(ValueError, match="invalid provider payload"):
            collector.apply(Ready(plan, Page((), (), 0, "Title")))
        row = state.db.execute(
            "SELECT failures,lease_until FROM work WHERE path=?", (work["path"],)
        ).fetchone()
        assert (row["failures"], row["lease_until"]) == (1, 0)
        assert state.db.execute("SELECT 1 FROM work_failure").fetchone()
    finally:
        for item in group:
            item.state.close()


def test_sql_progress_interrupt_releases_page_lease(tmp_path, monkeypatch):
    import time

    group = collectors(tmp_path, title_deadline_s=0.02)
    collector = group[0]
    state = collector.state
    work = state.claim(NOW)
    plan = Plan(NOW, False, work, work["path"])

    def run_past_deadline(_ready):
        time.sleep(0.03)
        state.db.execute(
            "WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<50000) SELECT sum(x) FROM n"
        ).fetchone()

    monkeypatch.setattr(collector, "_apply", run_past_deadline)
    try:
        collector.apply(Ready(plan, Page((), (), 0, "Title")))
        row = state.db.execute(
            "SELECT lease_until,due FROM work WHERE path=?", (work["path"],)
        ).fetchone()
        assert row["lease_until"] == 0
        assert row["due"] >= NOW
    finally:
        for item in group:
            item.state.close()


def test_page_slice_deadline_and_redirect_request_budget(tmp_path):
    group = collectors(tmp_path, title_deadline_s=0.02, title_requests_per_slice=2)
    c = group[0]
    calls = []

    async def start(**kwargs):
        calls.append(True)

    c.before_request = start

    async def redirects(origin, path, **kwargs):
        for _ in range(3):
            await kwargs["before_request"]()

    c.fetcher = redirects
    plan = Plan(NOW, False, c.state.claim(NOW), "/anime/stream/first")
    try:
        with pytest.raises(ValueError, match="title_request_limit"):
            asyncio.run(c.collect(plan))
        assert len(calls) == 2
        c.fetcher = lambda *args, **kwargs: asyncio.sleep(1)
        with pytest.raises(TimeoutError):
            asyncio.run(c.collect(plan))
    finally:
        for c in group:
            c.state.close()


@pytest.mark.skipif(sys.platform != "linux", reason="supervised parser enforcement")
def test_concurrent_real_parser_children(tmp_path):
    from catalog_worker.transport import Fetch

    group = collectors(tmp_path)

    async def fetcher(origin, path, **kwargs):
        await kwargs["before_request"]()
        if path.startswith("/films/"):
            body = '<h1>Example</h1><iframe src="https://host.invalid/private" data-language-label="Deutsch"></iframe>'
        else:
            body = f'<h1>Example</h1><a href="{path}/staffel-1">Season</a>'
        await asyncio.sleep(0.02)
        return Fetch("ok", ("<html><body>" + body + "</body></html>").encode())

    for c in group:
        c.fetcher = fetcher
    pipeline = Pipeline(group, lambda *args: None)
    try:
        asyncio.run(pipeline.run(once=True))
        for c in group:
            assert (
                c.state.db.execute(
                    "SELECT count(*) FROM work WHERE checked_at IS NOT NULL"
                ).fetchone()[0]
                == 1
            )
        assert pipeline.max_fetching == 3
    finally:
        for c in group:
            c.state.close()
