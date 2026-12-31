"""Interactive demand scheduling around provider searches."""

import asyncio
import threading
import time

import pytest

from app.catalog import query_demand
from app.catalog.query_providers import ProviderSearch
from catalog_core import query
from catalog_core.query_client import Unavailable

NOW = int(time.time())


class FakeClient:
    token = "client-secret-must-not-leave-this-object"

    def __init__(self):
        self.invalidated = []

    def invalidate(self, provider):
        self.invalidated.append(provider)


class FakeQueue:
    def __init__(self, submit=None, status=None):
        self.submits = []
        self.status_calls = []
        self._submit = submit
        self._status = status

    def submit(self, directory, provider, parsed, now):
        self.submits.append((directory, provider, parsed, now))
        if self._submit is not None:
            return self._submit(directory, provider, parsed, now)
        return f"key:{provider}"

    def status(self, directory, key, now):
        self.status_calls.append((directory, key, now))
        if self._status is not None:
            return self._status(directory, key, now)
        return "pending"


class ProviderStub:
    def __init__(self, provider, *outcomes, offer_hosts=None):
        self.provider = provider
        self.outcomes = list(outcomes)
        self.calls = []
        self.client = None
        self.offer_hosts = offer_hosts

    async def search(self, params, **options):
        self.calls.append((dict(params), dict(options)))
        outcome = self.outcomes[min(len(self.calls) - 1, len(self.outcomes) - 1)]
        if callable(outcome):
            outcome = outcome()
            if asyncio.iscoroutine(outcome):
                outcome = await outcome
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


def row(provider="aniworld.to", release="r1", seen=10):
    return {
        "provider": provider,
        "release_id": release,
        "first_seen_at": seen,
        "mode": "download",
    }


def make_search(tmp_path, *stubs, client=None, demand_dir=None):
    client = client or FakeClient()
    search = ProviderSearch(
        client,
        tmp_path / "private.sqlite",
        tmp_path / "scratch",
        tuple(stub.provider for stub in stubs),
        demand_dir=demand_dir if demand_dir is not None else tmp_path / "demand",
    )
    search.searches = list(stubs)
    for stub in stubs:
        stub.client = client
    return search, client


def test_first_page_miss_submits_publishes_once_and_retries_same_filters(
    tmp_path, monkeypatch
):
    client = FakeClient()
    aniworld = ProviderStub("aniworld.to", ([], 0, {}))
    sto = ProviderStub("s.to", ([], 0, {}), ([row("s.to")], 1, {}))
    queue = FakeQueue(
        submit=lambda directory, provider, parsed, now: f"key:{provider}",
        status=lambda directory, key, now: (
            "published" if key == "key:s.to" else "pending"
        ),
    )
    monkeypatch.setattr(query_demand, "demand", queue)
    demand_dir = tmp_path / "queue"
    search, client = make_search(
        tmp_path, aniworld, sto, client=client, demand_dir=demand_dir
    )
    params = {"t": "tvsearch", "q": "Example", "season": "1", "ep": "2"}
    options = {
        "now": NOW,
        "modes": ("download",),
        "languages": {"aniworld.to": {"de-dub"}, "s.to": {"de-dub"}},
    }

    rows, total, headers = asyncio.run(search.search(params, **options))
    assert rows == [row("s.to")] and total == 1 and headers == {}
    assert client.invalidated == ["s.to"]
    assert len(queue.submits) == 2
    assert {provider for _, provider, _, _ in queue.submits} == {
        "aniworld.to",
        "s.to",
    }
    for directory, provider, parsed, now in queue.submits:
        assert directory == demand_dir
        assert provider in {"aniworld.to", "s.to"}
        assert parsed == query.parse(params)
        assert now == NOW
    assert len(queue.status_calls) >= 2
    assert all(directory == demand_dir for directory, _, _ in queue.status_calls)
    # One retry with the original params and filters, never a second submit.
    assert len(aniworld.calls) == len(sto.calls) == 2
    assert aniworld.calls[0] == aniworld.calls[1]
    assert sto.calls[0] == sto.calls[1]
    assert len(queue.submits) == 2


def test_usable_sibling_returns_without_scheduling_or_waiting(tmp_path, monkeypatch):
    queue = FakeQueue()
    monkeypatch.setattr(query_demand, "demand", queue)
    healthy = ProviderStub("aniworld.to", ([row("aniworld.to")], 1, {}))
    broken = ProviderStub("s.to", Unavailable("http_503"))
    search, _ = make_search(tmp_path, healthy, broken)

    rows, total, headers = asyncio.run(
        search.search({"t": "tvsearch", "q": "Example"}, now=NOW)
    )
    assert rows == [row("aniworld.to")] and total == 1
    assert headers["X-AniBridge-Catalog-Partial"] == "true"
    assert headers["X-AniBridge-Catalog-Unavailable"] == "s.to"
    assert queue.submits == [] and queue.status_calls == []


@pytest.mark.parametrize(
    "params",
    [
        {"t": "search", "q": "Example"},
        {"t": "search", "q": "Example", "offset": "0"},
        {"t": "tvsearch", "q": "Example", "offset": "1"},
        {"t": "tvsearch"},
        {"t": "movie"},
    ],
)
def test_ineligible_queries_never_submit_demand(tmp_path, monkeypatch, params):
    queue = FakeQueue()
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub("aniworld.to", ([], 0, {}))
    search, _ = make_search(tmp_path, stub)

    result = asyncio.run(search.search(params, now=NOW))
    assert result == ([], 0, {})
    assert queue.submits == [] and queue.status_calls == []


@pytest.mark.parametrize(
    ("provider", "params"),
    [
        ("aniworld.to", {"t": "tvsearch", "tvdbid": "123", "season": "0"}),
        ("aniworld.to", {"t": "tvsearch", "q": "Example"}),
        ("megakino", {"t": "movie", "tmdbid": "123"}),
        ("megakino", {"t": "movie", "imdbid": "tt1234567"}),
    ],
)
def test_targeted_first_page_queries_submit_each_provider_once(
    tmp_path, monkeypatch, provider, params
):
    queue = FakeQueue(submit=lambda *args: None)
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub(provider, ([], 0, {}))
    demand_dir = tmp_path / "queue"
    search, _ = make_search(tmp_path, stub, demand_dir=demand_dir)

    assert asyncio.run(search.search(params, now=NOW)) == ([], 0, {})
    assert queue.submits == [(demand_dir, provider, query.parse(params), NOW)]
    assert queue.status_calls == []


def test_filtered_providers_are_not_scheduled(tmp_path, monkeypatch):
    queue = FakeQueue(submit=lambda *args: None)
    monkeypatch.setattr(query_demand, "demand", queue)

    def case(stub, params, **options):
        search, _ = make_search(tmp_path, stub)
        assert asyncio.run(search.search(params, **options)) == ([], 0, {})
        return queue.submits

    assert (
        case(
            ProviderStub("aniworld.to", ([], 0, {})),
            {"t": "movie", "tmdbid": "123"},
            now=NOW,
        )
        == []
    )
    assert (
        case(
            ProviderStub("aniworld.to", ([], 0, {})),
            {"t": "tvsearch", "q": "Example", "cat": "2000"},
            now=NOW,
        )
        == []
    )
    assert (
        case(
            ProviderStub("filmo.to", ([], 0, {}), offer_hosts=frozenset()),
            {"t": "movie", "tmdbid": "123"},
            now=NOW,
        )
        == []
    )
    assert (
        case(
            ProviderStub("filmo.to", ([], 0, {}), offer_hosts=frozenset({"VOE"})),
            {"t": "movie", "tmdbid": "123"},
            now=NOW,
            languages={"filmo.to": set()},
        )
        == []
    )
    assert (
        case(
            ProviderStub("aniworld.to", ([], 0, {})),
            {"t": "tvsearch", "q": "Example"},
            now=NOW,
            languages={"aniworld.to": set()},
        )
        == []
    )
    assert (
        case(
            ProviderStub("aniworld.to", ([], 0, {})),
            {"t": "tvsearch", "q": "Example"},
            now=NOW,
            modes=(),
        )
        == []
    )
    assert queue.submits == []


def test_known_total_evidence_does_not_schedule(tmp_path, monkeypatch):
    queue = FakeQueue()
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub("aniworld.to", ([], 2, {}))
    search, _ = make_search(tmp_path, stub)

    assert asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW)) == (
        [],
        2,
        {},
    )
    assert queue.submits == []


def test_outage_schedules_and_preserves_original_error(tmp_path, monkeypatch):
    monkeypatch.setattr(query_demand, "WAIT_BUDGET_S", 0.05)
    monkeypatch.setattr(query_demand, "TOTAL_BUDGET_S", 0.2)
    monkeypatch.setattr(query_demand, "POLL_INTERVAL_S", 0.01)
    queue = FakeQueue()
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub("aniworld.to", Unavailable("http_503"))
    search, _ = make_search(tmp_path, stub)

    started = time.monotonic()
    with pytest.raises(Unavailable, match="http_503"):
        asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW))
    assert time.monotonic() - started < 0.4
    assert len(queue.submits) == 1
    assert len(queue.status_calls) >= 1


def test_outage_recovers_after_publication(tmp_path, monkeypatch):
    queue = FakeQueue(status=lambda *args: "published")
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub("aniworld.to", Unavailable("http_503"), ([row()], 1, {}))
    search, client = make_search(tmp_path, stub)

    rows, total, headers = asyncio.run(
        search.search({"t": "tvsearch", "q": "Example"}, now=NOW)
    )
    assert rows == [row()] and total == 1 and headers == {}
    assert client.invalidated == ["aniworld.to"]
    assert len(queue.submits) == 1


def test_outage_preserves_error_when_retry_also_fails(tmp_path, monkeypatch):
    queue = FakeQueue(status=lambda *args: "published")
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub(
        "aniworld.to",
        Unavailable("http_503"),
        Unavailable("catalog_changed"),
    )
    search, _ = make_search(tmp_path, stub)

    with pytest.raises(Unavailable, match="http_503"):
        asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW))


def test_published_healthy_miss_keeps_miss_when_retry_fails(tmp_path, monkeypatch):
    queue = FakeQueue(status=lambda *args: "published")
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub(
        "aniworld.to",
        ([], 0, {}),
        Unavailable("catalog_changed"),
    )
    search, client = make_search(tmp_path, stub)

    assert asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW)) == (
        [],
        0,
        {},
    )
    assert client.invalidated == ["aniworld.to"]
    assert len(queue.submits) == 1


def test_initial_read_consumes_wait_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(query_demand, "WAIT_BUDGET_S", 0.03)
    monkeypatch.setattr(query_demand, "TOTAL_BUDGET_S", 0.3)
    monkeypatch.setattr(query_demand, "POLL_INTERVAL_S", 0.01)
    queue = FakeQueue()
    monkeypatch.setattr(query_demand, "demand", queue)

    async def slow_initial():
        await asyncio.sleep(0.06)
        return [], 0, {}

    stub = ProviderStub("aniworld.to", slow_initial)
    search, _ = make_search(tmp_path, stub)

    started = time.monotonic()
    result = asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW))
    elapsed = time.monotonic() - started
    assert result == ([], 0, {})
    assert len(queue.submits) == 1
    assert queue.status_calls == []
    assert elapsed < 0.25


def test_published_retry_cannot_exceed_total_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(query_demand, "WAIT_BUDGET_S", 0.05)
    monkeypatch.setattr(query_demand, "TOTAL_BUDGET_S", 0.1)
    monkeypatch.setattr(query_demand, "POLL_INTERVAL_S", 0.01)
    queue = FakeQueue(status=lambda *args: "published")
    monkeypatch.setattr(query_demand, "demand", queue)

    async def slow_retry():
        await asyncio.sleep(0.5)
        return [row()], 1, {}

    stub = ProviderStub("aniworld.to", ([], 0, {}), slow_retry)
    search, client = make_search(tmp_path, stub)

    started = time.monotonic()
    result = asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW))
    elapsed = time.monotonic() - started
    assert result == ([], 0, {})
    assert client.invalidated == ["aniworld.to"]
    assert elapsed < 0.3


def test_real_demand_queue_round_trip(tmp_path):
    demand = query_demand.demand
    queue_dir = tmp_path / "demand"
    stub = ProviderStub("aniworld.to", ([], 0, {}), ([row()], 1, {}))
    search, client = make_search(tmp_path, stub, demand_dir=queue_dir)

    async def run():
        task = asyncio.create_task(
            search.search({"t": "tvsearch", "q": "Example"}, now=NOW)
        )
        jobs = []
        for _ in range(200):
            jobs = await asyncio.to_thread(
                demand.pending, queue_dir, "aniworld.to", NOW
            )
            if jobs:
                break
            await asyncio.sleep(0.01)
        assert len(jobs) == 1
        await asyncio.to_thread(
            demand.finish, queue_dir, jobs[0].key, NOW, published=True
        )
        return await asyncio.wait_for(task, timeout=2)

    rows, total, headers = asyncio.run(run())
    assert rows == [row()] and total == 1 and headers == {}
    assert client.invalidated == ["aniworld.to"]


def test_demand_runs_off_event_loop_and_receives_only_safe_arguments(
    tmp_path, monkeypatch
):
    loop_thread = threading.get_ident()
    submit_threads, status_threads = [], []

    class RecordingQueue:
        def __init__(self):
            self.submits = []

        def submit(self, directory, provider, parsed, now):
            self.submits.append((directory, provider, parsed, now))
            submit_threads.append(threading.get_ident())
            return "key"

        def status(self, directory, key, now):
            status_threads.append(threading.get_ident())
            return "published"

    queue = RecordingQueue()
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub("aniworld.to", ([], 0, {}), ([row()], 1, {}))
    search, client = make_search(tmp_path, stub)
    params = {
        "t": "tvsearch",
        "q": "Example",
        "tvdbid": "123",
        "apikey": "untrusted-api-key",
        "url": "https://untrusted.example/path",
    }

    rows, total, _ = asyncio.run(search.search(params, now=NOW))
    assert rows == [row()] and total == 1
    assert submit_threads and all(thread != loop_thread for thread in submit_threads)
    assert status_threads and all(thread != loop_thread for thread in status_threads)
    assert len(queue.submits) == 1
    directory, provider, parsed, now = queue.submits[0]
    assert directory == tmp_path / "demand"
    assert provider == "aniworld.to"
    assert parsed == query.parse(params)
    assert now == NOW
    rendered = repr((directory, provider, parsed, now))
    assert "untrusted-api-key" not in rendered
    assert "untrusted.example" not in rendered
    assert client.token not in rendered


def test_waiter_capacity_and_cancellation_release_slots(tmp_path, monkeypatch):
    monkeypatch.setattr(query_demand, "WAIT_BUDGET_S", 2.0)
    monkeypatch.setattr(query_demand, "TOTAL_BUDGET_S", 3.0)
    monkeypatch.setattr(query_demand, "POLL_INTERVAL_S", 0.01)
    queue = FakeQueue()
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub("aniworld.to", ([], 0, {}))
    search, _ = make_search(tmp_path, stub)

    async def run():
        tasks = [
            asyncio.create_task(
                search.search({"t": "tvsearch", "q": f"Example {index}"}, now=NOW)
            )
            for index in range(3)
        ]
        for _ in range(200):
            if search.waiters == 3 and len(queue.submits) == 3:
                break
            await asyncio.sleep(0.005)
        assert search.waiters == 3 and len(queue.submits) == 3

        fourth = await asyncio.wait_for(
            search.search({"t": "tvsearch", "q": "Example 4"}, now=NOW), timeout=0.2
        )
        assert fourth == ([], 0, {})
        assert search.waiters == 3 and len(queue.submits) == 3

        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        for _ in range(200):
            if search.waiters == 2:
                break
            await asyncio.sleep(0.005)
        assert search.waiters == 2

        replacement = asyncio.create_task(
            search.search({"t": "tvsearch", "q": "Example 5"}, now=NOW)
        )
        tasks.append(replacement)
        for _ in range(200):
            if search.waiters == 3 and len(queue.submits) == 4:
                break
            await asyncio.sleep(0.005)
        assert search.waiters == 3 and len(queue.submits) == 4

        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert search.waiters == 0

    asyncio.run(run())


def test_cancellation_releases_slot_while_queue_call_is_blocked(tmp_path, monkeypatch):
    monkeypatch.setattr(query_demand, "WAIT_BUDGET_S", 2.0)
    monkeypatch.setattr(query_demand, "TOTAL_BUDGET_S", 3.0)
    started = threading.Event()
    release = threading.Event()

    def blocking_status(directory, key, now):
        started.set()
        release.wait(timeout=1)
        return "pending"

    queue = FakeQueue(status=blocking_status)
    monkeypatch.setattr(query_demand, "demand", queue)
    stub = ProviderStub("aniworld.to", ([], 0, {}))
    search, _ = make_search(tmp_path, stub)

    async def run():
        try:
            task = asyncio.create_task(
                search.search({"t": "tvsearch", "q": "Example"}, now=NOW)
            )
            while not started.is_set():
                await asyncio.sleep(0.005)
            assert search.waiters == 1
            cancelled_at = time.monotonic()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=0.2)
            assert time.monotonic() - cancelled_at < 0.2
            assert search.waiters == 0
        finally:
            release.set()

    asyncio.run(run())


def test_filtered_publication_keeps_waiting_for_other_provider(tmp_path, monkeypatch):
    outcomes = iter(("pending", "published"))
    queue = FakeQueue(
        status=lambda directory, key, now: (
            "published" if key.endswith("aniworld.to") else next(outcomes)
        )
    )
    monkeypatch.setattr(query_demand, "demand", queue)
    monkeypatch.setattr(query_demand, "POLL_INTERVAL_S", 0.001)
    empty = ([], 0, {})
    first = ProviderStub("aniworld.to", empty, empty, empty)
    second = ProviderStub("s.to", empty, empty, ([row("s.to")], 1, {}))
    search, client = make_search(tmp_path, first, second)
    result = asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW))
    assert result[0] == [row("s.to")]
    assert client.invalidated == ["aniworld.to", "s.to"]
    assert len(queue.submits) == 2


def test_rate_limit_does_not_schedule_a_crawl(tmp_path, monkeypatch):
    queue = FakeQueue()
    monkeypatch.setattr(query_demand, "demand", queue)
    search, _ = make_search(
        tmp_path,
        ProviderStub("aniworld.to", Unavailable("http_429")),
        ProviderStub("s.to", ([], 0, {})),
    )
    with pytest.raises(Unavailable, match="http_429"):
        asyncio.run(search.search({"t": "tvsearch", "q": "Example"}, now=NOW))
    assert not queue.submits


def test_slow_sibling_cannot_erase_a_hit_on_reread(tmp_path, monkeypatch):
    cancelled = asyncio.Event()

    async def stalled():
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    queue = FakeQueue(status=lambda *args: "published")
    monkeypatch.setattr(query_demand, "demand", queue)
    monkeypatch.setattr(query_demand, "TOTAL_BUDGET_S", 1.0)
    search, _ = make_search(
        tmp_path,
        ProviderStub("aniworld.to", ([], 0, {}), ([row()], 1, {})),
        ProviderStub("s.to", ([], 0, {}), stalled),
    )
    rows, total, headers = asyncio.run(
        search.search({"t": "tvsearch", "tvdbid": "123"}, now=NOW)
    )
    assert rows == [row()] and total == 1
    assert headers["X-AniBridge-Catalog-Unavailable"] == "s.to"
    assert cancelled.is_set() and search.waiters == search.active == 0


@pytest.mark.parametrize("stale", [False, True])
def test_fast_hit_preserves_a_healthy_slower_sibling(tmp_path, stale):
    async def slower():
        await asyncio.sleep(0.35)
        return [row("s.to", "r2")], 1, {}

    headers = {"X-AniBridge-Catalog-Stale": "true"} if stale else {}
    search, _ = make_search(
        tmp_path,
        ProviderStub("aniworld.to", ([row()], 1, headers)),
        ProviderStub("s.to", slower),
    )
    rows, total, merged = asyncio.run(
        search.search({"t": "tvsearch", "tvdbid": "123"}, now=NOW)
    )
    assert rows == [row(), row("s.to", "r2")] and total == 2
    assert "X-AniBridge-Catalog-Unavailable" not in merged


def test_slow_projection_outliving_deadline_keeps_sibling_hit_and_directory(
    tmp_path, monkeypatch
):
    from app.catalog import query_local

    monkeypatch.setattr(query_demand, "TOTAL_BUDGET_S", 0.75)
    started = threading.Event()
    release = threading.Event()
    observed = {"cancellations": 0}
    queue = FakeQueue(status=lambda *args: "published")
    monkeypatch.setattr(query_demand, "demand", queue)

    def blocking_materialize(filename, batches):
        observed["path"] = filename
        filename.write_bytes(b"owned")
        started.set()
        try:
            if not release.wait(timeout=5):
                raise TimeoutError("test did not release the database thread")
            observed["exists_at_thread_exit"] = filename.exists()
            return {"provider": "s.to"}
        finally:
            observed["finished"] = True

    monkeypatch.setattr(query_local, "materialize", blocking_materialize)

    async def slow_projection():
        real = query_local.Search(
            FakeClient(), tmp_path / "private.sqlite", tmp_path, "s.to"
        )
        try:
            await real.project(
                [],
                query.parse({"t": "tvsearch", "q": "Example"}),
                [],
                now=NOW,
                modes=("download",),
                languages=None,
                anime_category=5070,
                movie_category=2000,
            )
        except asyncio.CancelledError:
            observed["cancellations"] += 1
            observed["cancelling"] = asyncio.current_task().cancelling()
            raise

    search, _ = make_search(
        tmp_path,
        ProviderStub("aniworld.to", ([], 0, {}), ([row()], 1, {})),
        ProviderStub("s.to", ([], 0, {}), slow_projection),
    )

    async def run():
        try:
            task = asyncio.create_task(
                search.search({"t": "tvsearch", "q": "Example"}, now=NOW)
            )
            assert await asyncio.to_thread(started.wait, 1.0), (
                "projection did not start"
            )
            rows, total, headers = await asyncio.wait_for(task, timeout=2)
            assert rows == [row()] and total == 1
            assert headers["X-AniBridge-Catalog-Partial"] == "true"
            assert headers["X-AniBridge-Catalog-Unavailable"] == "s.to"
            path = observed["path"]
            assert path.exists(), "query directory vanished while its thread still ran"
            assert search.waiters == 0
            release.set()
            await asyncio.wait_for(search.close(), timeout=2)
        finally:
            release.set()

    asyncio.run(run())
    assert observed["cancellations"] == 1
    assert observed["cancelling"] == 1
    assert observed["exists_at_thread_exit"] is True
    assert not observed["path"].exists()


def test_outer_cancellation_cancels_pending_providers_once(tmp_path):
    ready = asyncio.Event()
    cancelled = []
    started = []

    def stalled(provider):
        async def run():
            started.append(provider)
            if len(started) == 2:
                ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append((provider, asyncio.current_task().cancelling()))
                raise

        return run

    search, _ = make_search(
        tmp_path,
        ProviderStub("aniworld.to", stalled("aniworld.to")),
        ProviderStub("s.to", stalled("s.to")),
    )

    async def run():
        task = asyncio.create_task(
            search.search({"t": "tvsearch", "q": "Example"}, now=NOW)
        )
        await asyncio.wait_for(ready.wait(), timeout=1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(search.close(), timeout=1)
        assert search.active == 0 and search.waiters == 0

    asyncio.run(run())
    assert sorted(provider for provider, _ in cancelled) == ["aniworld.to", "s.to"]
    assert all(count == 1 for _, count in cancelled)
