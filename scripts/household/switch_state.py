"""Fingerprint disposable stopped state before and after a preset change."""

import hashlib
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from catalog_core import demand, query

queue = Path("/demand")
ledger = Path("/state/aniworld.to.sqlite")
now = int(time.time())
if sys.argv[1] == "seed":
    # The fixture collector is stopped. Leave one genuine pending job and
    # a retry deadline long enough to cross both initializer runs.
    job = demand.submit(
        queue,
        "aniworld.to",
        query.parse({"t": "tvsearch", "tvdbid": sys.argv[2], "season": "1", "ep": "1"}),
        now,
    )
    assert job
    with closing(sqlite3.connect(ledger)) as db, db:
        changed = db.execute(
            "UPDATE mapping_input SET failures=1,next_due=? WHERE checked_at IS NOT NULL",
            (now + 3600,),
        )
        assert changed.rowcount

with closing(sqlite3.connect(ledger.resolve().as_uri() + "?mode=ro", uri=True)) as db:
    clocks = db.execute(
        "SELECT title_id,failures,next_due FROM mapping_input ORDER BY title_id"
    ).fetchall()
pointers = {
    str(path): hashlib.sha256(path.read_bytes()).hexdigest()
    for path in Path("/read").rglob("current.json")
}
assert pointers and clocks
pending = demand.pending(queue, "aniworld.to", now)
assert pending
print(
    json.dumps([pointers, clocks, sorted(job.key for job in pending)], sort_keys=True)
)
