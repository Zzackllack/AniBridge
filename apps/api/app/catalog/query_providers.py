"""Provider orchestration with bounded merging and explicit partial failures."""

import asyncio
import sqlite3
import time
from pathlib import Path

from catalog_core import query
from catalog_core.query_client import Client, Unavailable

from . import query_demand
from .query_local import Search, collector_categories, filmo_audio_languages

# Cancelled provider searches keep their request-owned SQLite directory alive
# until their worker thread exits. The helper returns without awaiting them, so
# the registry owns the references and drains them during API shutdown.
_DETACHED: set[asyncio.Task] = set()


def _consume(task: asyncio.Task) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except BaseException:  # noqa: BLE001 -- done-callback cleanup
        pass


def _settled(task: asyncio.Task) -> None:
    _DETACHED.discard(task)
    _consume(task)


def _detach(task: asyncio.Task) -> None:
    """Cancel a pending provider at most once and keep it referenced."""
    if task.done():
        _consume(task)
        return
    if not task.cancelling():
        task.cancel()
    _DETACHED.add(task)
    task.add_done_callback(_settled)


async def settle_pending() -> None:
    """Finish detached provider cleanup before the event loop shuts down."""
    while _DETACHED:
        pending = tuple(_DETACHED)
        # Shielding keeps a cancelled shutdown from cancelling provider tasks
        # a second time; they stay tracked until their cleanup really finishes.
        await asyncio.gather(
            *(asyncio.shield(task) for task in pending), return_exceptions=True
        )
        done = {task for task in pending if task.done()}
        _DETACHED.difference_update(done)
        for task in done:
            _consume(task)


def _demand_candidate(parsed: query.Query) -> bool:
    """Only explicit first-page title or ID lookups may wake the collector."""
    return (
        parsed.offset == 0
        and parsed.mode in ("tvsearch", "movie")
        and (bool(parsed.ids) or bool(parsed.text))
    )


def _provider_searchable(search: Search, options: dict) -> bool:
    """Skip providers whose configured filters already exclude every row."""
    modes = options.get("modes", ("download",))
    if "modes" in options and not modes:
        return False
    languages = options.get("languages")
    if search.provider == "filmo.to":
        offer_hosts = getattr(search, "offer_hosts", None)
        if offer_hosts is not None and not offer_hosts:
            return False
        if not filmo_audio_languages(languages):
            return False
    elif languages is not None:
        allowed = languages.get(search.provider)
        if allowed is not None and not allowed:
            return False
    return True


async def _interactive_results(requests: list, deadline: float) -> list:
    """Let every provider finish within the existing request budget.

    Reserve the last 100 ms for cancellation and merging, otherwise the
    outer timeout can discard healthy results along with a stalled sibling.
    A cached or stale hit must not truncate another provider's search.
    Pending providers are cancelled once and left to finish owned cleanup
    after the response returns.
    """
    tasks = [asyncio.create_task(request) for request in requests]
    try:
        done, pending = await asyncio.wait(
            tasks, timeout=max(0, deadline - time.monotonic() - 0.1)
        )
    except BaseException:
        for task in tasks:
            _detach(task)
        raise
    results = []
    for task in tasks:
        if task in pending:
            _detach(task)
            results.append(TimeoutError())
        elif task in done:
            try:
                results.append(task.result())
            except BaseException as exc:  # noqa: BLE001 -- merged as failure
                results.append(exc)
    return results


class ProviderSearch:
    """Merge finite provider pages; an unavailable provider cannot erase siblings."""

    def __init__(
        self,
        client: Client,
        database: Path,
        directory: Path,
        providers: tuple[str, ...],
        supported_hosts: tuple[str, ...] | None = None,
        *,
        demand_dir: Path | None = None,
    ) -> None:
        # Match the worker's two title slots without holding a slot across
        # pagination or local projection, where siblings can make progress.
        request_slots = asyncio.Semaphore(2)
        self.client = client
        self.demand_dir = demand_dir
        self.waiters = 0
        self.searches = [
            Search(
                client,
                database,
                directory,
                provider,
                supported_hosts,
                request_slots=request_slots,
            )
            for provider in providers
        ]
        self.active = 0

    async def close(self) -> None:
        await settle_pending()

    async def _aggregate(
        self,
        searches: list[Search],
        parsed: query.Query,
        params: dict[str, str],
        options: dict,
        *,
        deadline: float | None = None,
    ) -> tuple[list[dict], int, dict[str, str]]:
        if len(searches) == 1:
            # With no merge, the worker can seek directly to recent offsets.
            return await searches[0].search(params, **options)

        # Each provider is asked for its own top ``offset+limit`` rows. A
        # provider therefore never receives a cross-provider offset, and
        # the merged list is sliced exactly once below. This is the RSS
        # page contract: no provider page can be treated as already sliced,
        # and a page after a provider outage still starts at this offset.
        window = parsed.offset + parsed.limit
        rows, total, headers, failed = [], 0, {}, []
        # Start bounded searches together so one provider cannot consume
        # the entire deadline before a healthy sibling has been queried.
        requests = [
            search.search(params, _window=window, **options) for search in searches
        ]
        if deadline is not None and requests:
            results = await _interactive_results(requests, deadline)
        else:
            results = await asyncio.gather(*requests, return_exceptions=True)
        stale_age = None
        age_header = "X-AniBridge-Catalog-Age"
        for search, result in zip(searches, results, strict=True):
            if isinstance(result, (Unavailable, TimeoutError)):
                failed.append(search.provider)
                continue
            if isinstance(result, BaseException):
                raise result
            page, count, diagnostics = result
            rows.extend(page)
            total += count
            headers.update(diagnostics)
            if age_header in diagnostics:
                stale_age = max(stale_age or 0, int(diagnostics[age_header]))
        if stale_age is not None:
            headers[age_header] = str(stale_age)

        rows.sort(
            key=lambda row: (-row["first_seen_at"], row["release_id"], row["mode"])
        )
        page = rows[parsed.offset : window]
        if not page and (failed or stale_age is not None):
            # An incomplete provider set cannot establish an empty page.
            if getattr(self, "demand_dir", None) is not None:
                for result in results:
                    if (
                        isinstance(result, (Unavailable, TimeoutError))
                        and str(result) != "http_503"
                    ):
                        raise result
            raise Unavailable("catalog_unavailable")
        if failed:
            headers.update(
                {
                    "X-AniBridge-Catalog-Partial": "true",
                    "X-AniBridge-Catalog-Unavailable": ",".join(failed),
                }
            )
        return page, total, headers

    async def _search_with_demand(
        self,
        demand_dir: Path,
        searches: list[Search],
        parsed: query.Query,
        params: dict[str, str],
        options: dict,
        started: float,
    ) -> tuple[list[dict], int, dict[str, str]]:
        initial_error = None
        deadline = started + query_demand.TOTAL_BUDGET_S
        try:
            async with asyncio.timeout(max(0, deadline - time.monotonic())):
                initial = await self._aggregate(
                    searches, parsed, params, options, deadline=deadline
                )
        except Unavailable as exc:
            # An empty installation has no read pointer yet. Never turn
            # throttling, bad credentials or a busy reader into a crawl.
            if str(exc) not in {"catalog_unavailable", "http_503"}:
                raise
            initial_error = exc
        else:
            page, total, _ = initial
            if page or total:
                return initial

        providers = [
            search.provider
            for search in searches
            if _provider_searchable(search, options)
            and not (search.provider == "megakino" and parsed.mode == "tvsearch")
        ]
        if providers and self.waiters < query_demand.MAX_WAITERS:
            self.waiters += 1
            try:
                async with asyncio.timeout(max(0, deadline - time.monotonic())):
                    async for published in query_demand.publications(
                        demand_dir,
                        providers,
                        parsed,
                        options.get("now", int(time.time())),
                        started,
                    ):
                        for provider in published:
                            self.client.invalidate(provider)
                        try:
                            result = await self._aggregate(
                                searches, parsed, params, options, deadline=deadline
                            )
                        except Unavailable:
                            continue
                        # A publication may still fail this user's language or
                        # numbering filters. Other providers can finish later.
                        if result[0] or result[1]:
                            return result
                        initial, initial_error = result, None
            except Unavailable, TimeoutError, sqlite3.Error:
                # The optional retry must preserve the initial outcome.
                pass
            finally:
                self.waiters -= 1
        if initial_error is not None:
            raise initial_error
        return initial

    async def search(
        self, params: dict[str, str], **options
    ) -> tuple[list[dict], int, dict[str, str]]:
        if self.active >= 8:
            raise Unavailable("search_busy")
        self.active += 1
        started = time.monotonic()
        try:
            parsed = query.parse(params)
            searches = [
                search
                for search in self.searches
                if collector_categories(
                    search.provider,
                    parsed,
                    options.get("anime_category", 5070),
                    options.get("movie_category", 2000),
                )
            ]
            if not searches:
                return [], 0, {}
            demand_dir = getattr(self, "demand_dir", None)
            if demand_dir is None or not _demand_candidate(parsed):
                return await self._aggregate(searches, parsed, params, options)
            return await self._search_with_demand(
                demand_dir, searches, parsed, params, options, started
            )
        finally:
            self.active -= 1
