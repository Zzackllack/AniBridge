"""Private queue diagnostics shared by household.status and household.prepare."""

import sqlite3
import time
from collections import Counter
from pathlib import Path

from catalog_core import demand, query

ACTIONS = {
    "discovery": "Listing still in progress. Retry after more titles appear.",
    "detail": "Checking provider pages. Retry after collection.",
    "mapping": "Checking canonical metadata. Retry after matching.",
    "publication_failed": "Cannot read the published revision. Check the reader, permissions and free space.",
    "publication": "Waiting for a readable revision. Check the collector if this persists.",
    "ambiguous": "Multiple titles match. Check the year, external ID and local corrections.",
    "no_candidate": "No unique candidate in checked inventory. Verify the provider and title.",
    "cooldown": "Work deferred. Allow the provider or metadata source to recover.",
    "failed": "Indexing failed. Inspect collector logs and retry deadlines.",
    "unresolved": "ID could not be resolved. Verify the ID and metadata source.",
    "no_offer": "No verified offer. Check availability and language.",
    "unknown": "Cause unknown. Check household.status and the collector logs.",
}


def explain(params: dict[str, str] | None = None) -> None:
    now = int(time.time())
    try:
        rows = demand.diagnostics(
            Path("/demand"), now, query.parse(params) if params else None
        )
    except (OSError, sqlite3.Error, ValueError):
        print("Queue unavailable. Check demand volume permissions and collector logs.")
        return
    pending = [row for row in rows if row.status == "pending"]
    if params is None:
        counts = Counter(row.phase for row in pending)
        print(
            f"Priority queue {len(pending)}/{demand.MAX_PENDING}, oldest {max((r.age_s for r in pending), default=0)}s"
        )
        for phase, count in sorted(counts.items()):
            print(f"  {count} {phase}. {ACTIONS[phase]}")
    elif not rows:
        print(ACTIONS["unknown"])
    else:
        for row in rows:
            action = ACTIONS[row.phase]
            if row.status == "published":
                action = "Revision published. No verified match returned. Check coordinates, filters and availability."
            retry = f" Retry in {row.retry_at - now}s." if row.retry_at > now else ""
            print(f"{row.provider} · {action}{retry}")
