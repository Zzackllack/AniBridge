"""Provider orchestration with bounded merging and explicit partial failures."""

import asyncio
from pathlib import Path

from catalog_core import query
from catalog_core.query_client import Client, Unavailable

from .query_local import Search, collector_categories


class ProviderSearch:
    """Merge finite provider pages; an unavailable provider cannot erase siblings."""

    def __init__(
        self,
        client: Client,
        database: Path,
        directory: Path,
        providers: tuple[str, ...],
        supported_hosts: tuple[str, ...] | None = None,
    ) -> None:
        # Match the worker's two title slots without holding a slot across
        # pagination or local projection, where siblings can make progress.
        request_slots = asyncio.Semaphore(2)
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

    async def search(
        self, params: dict[str, str], **options
    ) -> tuple[list[dict], int, dict[str, str]]:
        if self.active >= 8:
            raise Unavailable("search_busy")
        self.active += 1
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
            results = await asyncio.gather(
                *(
                    search.search(params, _window=window, **options)
                    for search in searches
                ),
                return_exceptions=True,
            )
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
                raise Unavailable("catalog_unavailable")
            if failed:
                headers.update(
                    {
                        "X-AniBridge-Catalog-Partial": "true",
                        "X-AniBridge-Catalog-Unavailable": ",".join(failed),
                    }
                )
            return page, total, headers
        finally:
            self.active -= 1
