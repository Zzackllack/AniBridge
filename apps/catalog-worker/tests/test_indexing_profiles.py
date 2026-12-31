"""Deterministic scheduling/profile contracts over real ledger state."""

import asyncio
import json

import pytest
from catalog_core import identity

from catalog_worker.aniworld import Link, Page
from catalog_worker.canonical import Enricher
from catalog_worker.collector import Collector, Ready
from catalog_worker.config import load
from catalog_worker.policy import (
    BALANCED,
    COMPLETE,
    LEGACY,
    LIGHTWEIGHT,
    policy_for,
)
from catalog_worker.signals import Signals
from catalog_worker.state import State
from catalog_worker.transport import Fetch

NOW = 1800000000
TITLE = "/anime/stream/example"
_MISSING = object()


def make_config(directory, profile=_MISSING):
    directory.mkdir(parents=True, exist_ok=True)
    data = {
        "providers": {"aniworld.to": "https://fixture.invalid"},
        "canonical_sources": {"tv": "off", "movie": "off"},
        "state_dir": str(directory / "state"),
        "output_dir": str(directory / "read"),
        "source_id": "profile-test",
    }
    if profile is not _MISSING:
        data["indexing_profile"] = profile
    path = directory / "worker.json"
    path.write_text(json.dumps(data))
    return load(path)


def test_worker_config_profile_compatibility_and_validation(tmp_path):
    legacy = make_config(tmp_path / "legacy")
    assert legacy.indexing_profile == "legacy"
    assert policy_for(legacy.indexing_profile) is LEGACY
    assert policy_for(None) is LEGACY
    for name, policy in (
        ("lightweight", LIGHTWEIGHT),
        ("balanced", BALANCED),
        ("complete", COMPLETE),
    ):
        loaded = make_config(tmp_path / name, name)
        assert loaded.indexing_profile == name
        assert policy_for(name) is policy
    for invalid in ("Balanced", "LIGHTWEIGHT", "legacy", "full", "", 1, None):
        directory = tmp_path / f"bad-{invalid!r}"
        with pytest.raises(ValueError, match="invalid indexing profile"):
            make_config(directory, invalid)
    # Missing key keeps old behavior; legacy and balanced share one policy.
    assert LEGACY.name == "legacy" and BALANCED.name == "balanced"
    assert (
        LEGACY.signal_plan,
        LEGACY.canonical_priorities,
        LEGACY.reconciliation_divisor,
    ) == (
        BALANCED.signal_plan,
        BALANCED.canonical_priorities,
        BALANCED.reconciliation_divisor,
    )


def never_fetch(*args, **kwargs):
    raise AssertionError("scheduler test should not perform provider I/O")


def test_lightweight_discovers_inventory_but_waits_for_demand(tmp_path):
    config = make_config(tmp_path, "lightweight")
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    clock = [NOW]
    collector = Collector(config, state, fetcher=never_fetch, clock=lambda: clock[0])
    try:
        first = collector.prepare()
        assert first and first.listing and not first.signal
        collector.apply(Ready(first, Page((Link(TITLE, "Example"),), (), 0, None)))
        assert state.db.execute("SELECT count(*) FROM title").fetchone()[0] == 1
        assert (
            state.db.execute(
                "SELECT checked_at FROM work WHERE path=?", (TITLE,)
            ).fetchone()[0]
            is None
        )
        # Idle background must not deep-crawl newly discovered titles, even
        # when the recent feed is due.
        with state.db:
            state.db.execute("UPDATE signal_meta SET next_due=?", (NOW,))
            state.db.execute("UPDATE worker_meta SET next_listing=?", (NOW + 100000,))
        clock[0] += 3
        assert collector.prepare() is None

        # An explicit demand target still claims and fetches immediately.
        collector.priority_path = TITLE
        target = collector.prepare()
        assert target and target.path == TITLE and not target.listing
        collector.apply(
            Ready(
                target,
                Page(
                    (Link(TITLE + "/staffel-1", "Season"),),
                    (),
                    0,
                    "Example",
                    year=2020,
                ),
            )
        )
        season = TITLE + "/staffel-1"
        assert (
            state.db.execute(
                "SELECT checked_at FROM work WHERE path=?", (season,)
            ).fetchone()[0]
            is None
        )
        collector.priority_path = None
        clock[0] += 3
        assert collector.prepare() is None

        # Retries for never-completed work are retained.
        with state.db:
            state.db.execute(
                "UPDATE work SET failures=1,due=?,lease_until=0 WHERE path=?",
                (clock[0], season),
            )
        retry = collector.prepare()
        assert retry and retry.path == season
        collector.apply(Ready(retry, Page((), (), 0, None)))
    finally:
        state.close()


def test_lightweight_resumes_prior_feed_retries_only(tmp_path):
    config = make_config(tmp_path, "lightweight")
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    try:
        state.listing(Page((Link(TITLE, "Example"),), (), 0, None), NOW)
        with state.db:
            state.db.execute("UPDATE worker_meta SET next_listing=?", (NOW + 1000,))
            state.db.execute(
                "INSERT INTO signal_pending(path,due,first_observed,expected) VALUES(?,?,?,?)",
                (TITLE, NOW, NOW, "[]"),
            )
        collector = Collector(config, state, fetcher=never_fetch, clock=lambda: NOW)
        assert collector.prepare() is None
        with state.db:
            state.db.execute("UPDATE signal_pending SET failures=1")
        plan = collector.prepare()
        assert plan and plan.path == TITLE and plan.work["targeted"]
    finally:
        state.close()


def test_lightweight_keeps_bounded_maintenance_of_prepared_content(tmp_path):
    config = make_config(tmp_path, "lightweight")
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    try:
        state.listing(Page((Link(TITLE, "Example"),), (), 0, None), NOW)
        tid = identity.title_id("aniworld.to", TITLE)
        episode = TITLE + "/staffel-1/episode-1"
        with state.db:
            state.db.execute(
                "UPDATE worker_meta SET listing_checked_at=?,next_listing=?",
                (NOW, NOW + 100000),
            )
            state.db.execute(
                "UPDATE work SET checked_at=?,due=? WHERE path=?",
                (NOW, NOW + 604800, TITLE),
            )
            state.db.execute(
                "INSERT INTO work(path,title_id,kind,due,checked_at) VALUES(?,?,'episode',?,?)",
                (episode, tid, NOW, NOW - 700000),
            )
        clock = [NOW]
        collector = Collector(
            config, state, fetcher=never_fetch, clock=lambda: clock[0]
        )
        plan = collector.prepare()
        assert plan and plan.path == episode
        collector.apply(
            Ready(
                plan,
                Page((), ("de-dub",), 0, None, episode_title="One"),
            )
        )
        assert (
            state.db.execute(
                "SELECT checked_at FROM work WHERE path=?", (episode,)
            ).fetchone()[0]
            == NOW
        )
    finally:
        state.close()


def _canonical_workload(directory, profile, names):
    config = make_config(directory, profile)
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    links = tuple(Link("/anime/stream/" + slug, name) for slug, name in names)
    state.listing(Page(links, (), 0, None), NOW)
    for _ in names:
        work = state.claim(NOW)
        assert work and work["kind"] == "title"
        title = dict(
            state.db.execute(
                "SELECT display_title FROM title WHERE title_id=?",
                (work["title_id"],),
            ).fetchone()
        )["display_title"]
        state.detail(
            work,
            Page((), (), 0, title, year=2020),
            NOW,
        )
    return state


def _fake_canonical_fetch():
    titles = {}

    async def fetch(origin, path, query=None, **kwargs):
        if "search" in path:
            term = query["term"]
            value = 1000 + sum(ord(char) for char in term)
            titles[str(value)] = term
            return Fetch(
                "ok",
                json.dumps([{"tvdbId": value, "title": term, "year": 2020}]).encode(),
            )
        if path.endswith("/official"):
            external_id = path.split("/")[-2]
        else:
            external_id = path.rstrip("/").split("/")[-1]
        return Fetch(
            "ok",
            json.dumps(
                {
                    "tvdbId": int(external_id),
                    "title": titles.get(external_id, "Example"),
                    "year": 2020,
                    "episodes": [],
                }
            ).encode(),
        )

    return fetch


def test_lightweight_canonical_mapping_is_on_demand_and_retains_retries(tmp_path):
    names = (
        ("example-a", "Example A"),
        ("example-b", "Example B"),
        ("example-c", "Example C"),
    )
    state = _canonical_workload(tmp_path / "state", "lightweight", names)
    try:
        on_demand, retry, untouched = sorted(
            row["title_id"]
            for row in state.db.execute("SELECT title_id FROM mapping_input")
        )
        with state.db:
            state.db.execute(
                "UPDATE mapping_input SET checked_at=?,failures=1,next_due=? WHERE title_id=?",
                (NOW - 300, NOW, retry),
            )
        calls = []
        fetch = _fake_canonical_fetch()

        async def recording(*args, **kwargs):
            calls.append(args[1])
            return await fetch(*args, **kwargs)

        enricher = Enricher({}, fetcher=recording, policy=LIGHTWEIGHT)
        # The due retry (previous attempt) still runs in the background, while
        # never-checked titles stay untouched.
        assert asyncio.run(enricher.tick(state, NOW))
        mapped = {
            row[0] for row in state.db.execute("SELECT title_id FROM canonical_title")
        }
        assert mapped == {retry}
        assert len(calls) == 2
        assert not asyncio.run(enricher.tick(state, NOW + 1))
        # An explicit title tick can still map an untouched title on demand.
        assert asyncio.run(enricher.tick(state, NOW + 2, title_id=on_demand))
        mapped = {
            row[0] for row in state.db.execute("SELECT title_id FROM canonical_title")
        }
        assert mapped == {on_demand, retry}
        assert untouched not in mapped
        assert len(calls) == 4
    finally:
        state.close()


def _seed_scheduler_mix(state):
    state.listing(Page((Link(TITLE, "Example"),), (), 0, None), NOW)
    tid = identity.title_id("aniworld.to", TITLE)
    due = [f"{TITLE}/staffel-1/episode-{n}" for n in range(1, 6)]
    deferred = [f"{TITLE}/staffel-2/episode-{n}" for n in range(1, 5)]
    history = [f"{TITLE}/staffel-3/episode-{n}" for n in range(1, 13)]
    with state.db:
        state.db.execute(
            "UPDATE worker_meta SET listing_checked_at=?,next_listing=?",
            (NOW, NOW + 100000),
        )
        state.db.execute(
            "UPDATE signal_meta SET origin=?,next_due=?",
            ("https://fixture.invalid", NOW + 100000),
        )
        state.db.execute(
            "UPDATE work SET checked_at=?,due=? WHERE path=?",
            (NOW, NOW + 604800, TITLE),
        )
        state.db.executemany(
            "INSERT INTO work(path,title_id,kind,due,checked_at) VALUES(?,?,'episode',?,NULL)",
            [(path, tid, NOW) for path in due],
        )
        state.db.executemany(
            "INSERT INTO work(path,title_id,kind,due,checked_at) VALUES(?,?,'episode',?,NULL)",
            [(path, tid, NOW + 604800) for path in deferred],
        )
        state.db.executemany(
            "INSERT INTO work(path,title_id,kind,due,checked_at) VALUES(?,?,'episode',?,?)",
            [(path, tid, NOW, NOW - 700000) for path in history],
        )
    return due, deferred, history


def _page_for(plan):
    if plan.listing:
        return Page((), (), 0, None)
    if plan.work and plan.work["kind"] == "episode":
        return Page((), ("de-dub",), 0, None, episode_title="One")
    return Page((), (), 0, "Example")


def _run_collector(config, state, ticks):
    clock = [NOW]
    collector = Collector(config, state, fetcher=never_fetch, clock=lambda: clock[0])
    selected = []
    for _ in range(ticks):
        plan = collector.prepare()
        if plan is None:
            break
        selected.append(plan.work["path"] if plan.work else "listing")
        collector.apply(Ready(plan, _page_for(plan)))
        clock[0] += 3
    return selected


def test_profiles_progress_differently_on_identical_collector_workload(tmp_path):
    results = {}
    for name in ("lightweight", "balanced", "complete"):
        config = make_config(tmp_path / name, name)
        state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
        try:
            due, deferred, history = _seed_scheduler_mix(state)
            selected = _run_collector(config, state, 12)
            results[name] = {
                "due": len(set(selected) & set(due)),
                "deferred": len(set(selected) & set(deferred)),
                "history": len(set(selected) & set(history)),
                "total": len(selected),
            }
        finally:
            state.close()
    assert results["lightweight"]["due"] == 0
    assert results["lightweight"]["deferred"] == 0
    assert results["lightweight"]["history"] > 0
    assert results["balanced"]["due"] == 5
    assert results["balanced"]["deferred"] == 0
    assert results["balanced"]["history"] > 0
    assert results["complete"]["due"] == 5
    assert results["complete"]["deferred"] > 0
    assert results["complete"]["history"] > 0
    # Balanced and legacy select the same work on the same ledger.
    config = make_config(tmp_path / "legacy")
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    try:
        _seed_scheduler_mix(state)
        legacy = _run_collector(config, state, 12)
    finally:
        state.close()
    config = make_config(tmp_path / "balanced-again", "balanced")
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    try:
        _seed_scheduler_mix(state)
        balanced = _run_collector(config, state, 12)
    finally:
        state.close()
    assert legacy == balanced


def test_canonical_profile_progress_on_identical_workload(tmp_path):
    names = (
        *((f"never-{n}", f"Never {n}") for n in range(10)),
        *((f"newdue-{n}", f"Newdue {n}") for n in range(10)),
        *((f"maint-{n}", f"Maint {n}") for n in range(10)),
    )
    outcomes = {}
    for profile in ("balanced", "complete"):
        state = _canonical_workload(tmp_path / profile, profile, names)
        try:
            with state.db:
                state.db.execute(
                    "UPDATE mapping_input SET checked_at=?,next_due=0,failures=0 "
                    "WHERE title_id IN (SELECT title_id FROM title WHERE path LIKE '%/newdue-%')",
                    (NOW - 100,),
                )
                state.db.execute(
                    "UPDATE mapping_input SET checked_at=?,next_due=?,failures=0 "
                    "WHERE title_id IN (SELECT title_id FROM title WHERE path LIKE '%/maint-%')",
                    (NOW - 100, NOW - 10),
                )
            enricher = Enricher(
                {},
                fetcher=_fake_canonical_fetch(),
                policy=policy_for(profile),
            )
            for tick in range(10):
                assert asyncio.run(enricher.tick(state, NOW + tick))
            mapped = {
                row[0]
                for row in state.db.execute(
                    "SELECT t.path FROM canonical_title c JOIN title t USING(title_id)"
                )
            }
            outcomes[profile] = {
                "never": sum("/never-" in path for path in mapped),
                "newdue": sum("/newdue-" in path for path in mapped),
                "maint": sum("/maint-" in path for path in mapped),
                "total": len(mapped),
            }
        finally:
            state.close()
    assert outcomes["balanced"]["total"] == 10
    assert outcomes["complete"]["total"] == 10
    assert outcomes["complete"]["never"] > outcomes["balanced"]["never"]
    assert outcomes["balanced"]["maint"] > outcomes["complete"]["maint"]


def test_complete_uses_larger_bounded_reconciliation_slice(tmp_path):
    state = State(tmp_path / "worker.sqlite", "aniworld.to")
    try:
        state.listing(Page((Link(TITLE, "Example"),), (), 0, None), NOW)
        tid = identity.title_id("aniworld.to", TITLE)
        episode = TITLE + "/staffel-1/episode-1"
        with state.db:
            state.db.execute(
                "UPDATE work SET checked_at=?,due=? WHERE path=?",
                (NOW, NOW + 604800, TITLE),
            )
            state.db.execute(
                "INSERT INTO work(path,title_id,kind,due,checked_at) VALUES(?,?,'episode',?,?)",
                (episode, tid, NOW, NOW - 700000),
            )
            state.db.execute("INSERT INTO reconciliation_start VALUES(?)", (NOW + 1,))
        assert (
            state.claim(
                NOW + 2,
                incremental=True,
                hourly=5,
                reconciliation_s=604800,
                policy=BALANCED,
            )
            is None
        )
        assert (
            state.claim(
                NOW + 2,
                incremental=True,
                hourly=5,
                reconciliation_s=604800,
                policy=COMPLETE,
            )["path"]
            == episode
        )
        # The total hourly budget is still divided, never raised.
        state.db.execute("DELETE FROM reconciliation_start")
        state.db.execute("DELETE FROM request_start")
        for index in range(5):
            assert state.allow_request(
                NOW + 10 + index,
                0,
                5,
                reconciliation=index < 2,
                reconciliation_divisor=COMPLETE.reconciliation_divisor,
            )
        assert not state.allow_request(
            NOW + 20,
            0,
            5,
            reconciliation=False,
            reconciliation_divisor=COMPLETE.reconciliation_divisor,
        )
    finally:
        state.close()


@pytest.mark.parametrize("profile", ["lightweight", "balanced", "complete"])
def test_background_work_progresses_under_continuous_interactive_contention(
    tmp_path, profile
):
    config = make_config(tmp_path, profile)
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    try:
        state.listing(Page((Link(TITLE, "Example"),), (), 0, None), NOW)
        tid = identity.title_id("aniworld.to", TITLE)
        priority = TITLE + "/staffel-1/episode-1"
        background = TITLE + "/staffel-1/episode-2"
        with state.db:
            state.db.execute(
                "UPDATE worker_meta SET listing_checked_at=?,next_listing=?",
                (NOW, NOW + 100000),
            )
            state.db.execute(
                "UPDATE signal_meta SET origin=?,next_due=?",
                ("https://fixture.invalid", NOW + 100000),
            )
            state.db.execute(
                "UPDATE work SET checked_at=?,due=? WHERE path=?",
                (NOW, NOW + 604800, TITLE),
            )
            state.db.executemany(
                "INSERT INTO work(path,title_id,kind,due,checked_at) VALUES(?,?,'episode',?,?)",
                [
                    # Demand work is due now but not yet historical, so
                    # normal background selection cannot claim it.
                    (priority, tid, NOW, NOW - 1000),
                    (background, tid, NOW, NOW - 700000),
                ],
            )
        clock = [NOW]
        collector = Collector(
            config, state, fetcher=never_fetch, clock=lambda: clock[0]
        )
        selected = []
        for _ in range(10):
            collector.priority_path = priority
            plan = collector.prepare()
            if plan is None:
                selected.append(None)
                clock[0] += 3
                continue
            selected.append(plan.path)
            collector.apply(Ready(plan, _page_for(plan)))
            if plan.path == priority:
                with state.db:
                    state.db.execute(
                        "UPDATE work SET checked_at=?,due=?,lease_until=0 WHERE path=?",
                        (clock[0] - 1000, clock[0], priority),
                    )
            clock[0] += 3
        # Every fifth prepare yields to background work even while demand is
        # continuously renewed; the remaining turns serve explicit demand.
        assert selected.count(priority) == 8
        assert selected.count(background) == 1
        assert selected.count(None) == 1
    finally:
        state.close()


def test_recently_requested_title_gets_one_extra_due_page(tmp_path):
    config = make_config(tmp_path, "balanced")
    state = State(config.state_dir / "aniworld.to.sqlite", "aniworld.to")
    try:
        other = "/anime/stream/aaa"
        state.listing(
            Page((Link(other, "AAA"), Link(TITLE, "Example")), (), 0, None), NOW
        )
        collector = Collector(config, state, fetcher=never_fetch, clock=lambda: NOW)
        collector.priority_path = TITLE
        plan = collector.prepare()
        assert plan.path == TITLE
        season = TITLE + "/staffel-1"
        collector.apply(Ready(plan, Page((Link(season, "Season"),), (), 0, "Example")))
        collector.priority_path = None
        with state.db:
            state.db.execute("UPDATE scheduler SET slot=2")
        assert collector.prepare(signal_allowed=False).path == season
        assert not state.recent_titles
        assert collector.prepare(signal_allowed=False).path == other
    finally:
        state.close()


def test_recent_title_follow_up_skips_unsupported_megakino_paths(tmp_path):
    state = State(tmp_path / "megakino.sqlite", "megakino")
    try:
        supported = "/films/1-example.html"
        unsupported = "/serien/unsupported"
        title_id = state.discover(Link(supported, "Example"), NOW)
        with state.db:
            state.db.execute(
                "UPDATE work SET path=? WHERE path=?", (unsupported, supported)
            )
        state.recent_titles[title_id] = NOW + 300
        assert (
            Signals(state).claim(
                NOW,
                2,
                120,
                604800,
                1200,
                policy=BALANCED,
            )
            is None
        )
    finally:
        state.close()
