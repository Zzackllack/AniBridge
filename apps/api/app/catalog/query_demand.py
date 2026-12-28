"""One bounded wait shared by all eligible providers of a local search."""

import asyncio
import sqlite3
import time
from collections.abc import AsyncIterator
from pathlib import Path

from catalog_core import demand, query

# Includes the initial read. Reserve five seconds for re-reading and projection.
WAIT_BUDGET_S = 10.0
TOTAL_BUDGET_S = 15.0
MAX_WAITERS = 3
POLL_INTERVAL_S = 0.15


async def publications(
    directory: Path, providers: list[str], parsed: query.Query, now: int, started: float
) -> AsyncIterator[list[str]]:
    """Submit once per provider. Each key can trigger at most one reread."""
    submitted = {}
    deadline = started + WAIT_BUDGET_S
    for provider in providers:
        for attempt in range(2):
            try:
                key = await asyncio.to_thread(
                    demand.submit, directory, provider, parsed, now
                )
            except sqlite3.OperationalError as exc:
                if attempt or not _busy(exc) or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(POLL_INTERVAL_S)
                continue
            except OSError, sqlite3.Error, ValueError:
                break
            if key is not None:
                submitted[provider] = key
            break

    while submitted and time.monotonic() < deadline:
        published = []
        clock = now + int(time.monotonic() - started)
        for provider, key in list(submitted.items()):
            try:
                async with asyncio.timeout(max(0, deadline - time.monotonic())):
                    state = await asyncio.to_thread(
                        demand.status, directory, key, clock
                    )
            except sqlite3.OperationalError as exc:
                if _busy(exc):
                    continue
                state = "expired"
            except OSError, sqlite3.Error, ValueError:
                state = "expired"
            if state == "published":
                published.append(provider)
            if state != "pending":
                del submitted[provider]
        if published:
            yield published
        if submitted:
            await asyncio.sleep(
                min(POLL_INTERVAL_S, max(0, deadline - time.monotonic()))
            )


def _busy(exc: sqlite3.OperationalError) -> bool:
    return getattr(exc, "sqlite_errorcode", None) in (
        sqlite3.SQLITE_BUSY,
        sqlite3.SQLITE_LOCKED,
    )
