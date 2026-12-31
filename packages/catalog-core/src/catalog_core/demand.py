"""Bounded local demand queue shared by opted-in API and collector processes.

Only exact specific searches are admitted; there is no HTTP surface here and
no job payload becomes a provider URL. All state lives in one small SQLite file
under the caller's shared state directory.
"""

import hashlib
import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from catalog_core import identity
from catalog_core.json_codec import dumps, integer, loads, require
from catalog_core.query import Query

FILENAME = "demand.sqlite"
SCHEMA_VERSION = 1

PENDING_TTL = 120
COOLDOWN = 300
MAX_PENDING = 32
MAX_RETAINED = 128
SQLITE_TIMEOUT = 0.2

MAX_TEXT_BYTES = 512
MIN_TEXT_TOKEN = 2
MAX_KEY_BYTES = 128
MODES = ("tvsearch", "movie")
STATUSES = ("pending", "published", "miss")
MAX_COORDINATE = 2**31 - 1
MIN_YEAR = 1800
MAX_YEAR = 2200

CONTROL = re.compile(r"[\x00-\x1f\x7f]")
URL = re.compile(
    r"(?i)(?:[a-z][a-z0-9+.-]*://|www\.|(?:^|\s)(?:https?|ftps?|file|data|www)(?=\s|$))"
)

DDL = """
CREATE TABLE IF NOT EXISTS demand_job (
    key TEXT PRIMARY KEY,
    request_key TEXT NOT NULL,
    provider TEXT NOT NULL,
    mode TEXT NOT NULL,
    text TEXT NOT NULL,
    ids TEXT NOT NULL,
    season INTEGER,
    episode INTEGER,
    year INTEGER,
    created_at INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','published','miss')),
    finished_at INTEGER,
    CHECK(
        (status='pending' AND finished_at IS NULL)
        OR (status<>'pending' AND finished_at IS NOT NULL)
    )
)
"""


@dataclass(frozen=True)
class Job:
    key: str
    provider: str
    mode: str
    text: str
    ids: dict[str, str]
    season: int | None
    episode: int | None
    year: int | None
    created_at: int

    def __post_init__(self) -> None:
        _validate_key(self.key)
        _provider(self.provider)
        integer(self.created_at)
        require(self.mode in MODES, "unsupported demand mode")
        _validate_text(self.text)
        _validate_ids(self.mode, self.ids)
        require(bool(self.ids or self.text), "missing demand title or ID")
        if self.season is not None:
            require(self.mode == "tvsearch", "movie coordinates")
            integer(self.season, 0, MAX_COORDINATE)
        if self.episode is not None:
            require(self.season is not None, "episode requires season")
            integer(self.episode, 1, MAX_COORDINATE)
        if self.year is not None:
            integer(self.year, MIN_YEAR, MAX_YEAR)

    def fingerprint(self) -> str:
        # Caller-specific language, category and pagination settings never
        # affect the evidence fetched from a provider.
        return hashlib.sha256(
            dumps(
                [
                    self.provider,
                    self.mode,
                    self.text,
                    self.ids,
                    self.season,
                    self.episode,
                    self.year,
                ]
            )
        ).hexdigest()


def _provider(provider: str) -> None:
    require(
        type(provider) is str and provider in identity.PROVIDERS, "unknown provider"
    )


def _validate_key(key: object) -> str:
    require(type(key) is str, "invalid job key")
    require(0 < len(key.encode("utf-8")) <= MAX_KEY_BYTES, "invalid job key")
    require(CONTROL.search(key) is None and "://" not in key, "invalid job key")
    return key


def _validate_text(value: object) -> str:
    require(type(value) is str, "invalid demand text")
    require(len(value.encode("utf-8")) <= MAX_TEXT_BYTES, "demand text too large")
    require(CONTROL.search(value) is None, "invalid demand text")
    require(value == identity.search_key(value), "demand text must be normalized")
    require(URL.search(value) is None, "raw URL in demand")
    if value:
        require(
            any(len(token) >= MIN_TEXT_TOKEN for token in value.split()),
            "demand text too broad",
        )
    return value


def _validate_ids(mode: str, ids: object) -> dict[str, str]:
    require(type(ids) is dict, "invalid demand ids")
    require(len(ids) <= len(identity.NAMESPACES), "invalid demand ids")
    result: dict[str, str] = {}
    for namespace, value in ids.items():
        require(
            type(namespace) is str and namespace in identity.NAMESPACES,
            "unknown ID namespace",
        )
        identity.validate_external_id(namespace, value)
        if namespace in ("tvdb", "tmdb-tv"):
            require(mode == "tvsearch", "unsupported_id")
        elif namespace == "tmdb-movie":
            require(mode == "movie", "unsupported_id")
        result[namespace] = value
    return dict(sorted(result.items()))


@contextmanager
def _connect(directory: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    directory.mkdir(parents=True, exist_ok=True)
    with (
        closing(sqlite3.connect(directory / FILENAME, timeout=SQLITE_TIMEOUT)) as db,
        db,
    ):
        db.row_factory = sqlite3.Row
        if write:
            # Join and capacity checks must see the same queue as the insert.
            db.execute("BEGIN IMMEDIATE")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.execute(DDL)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        else:
            require(version == SCHEMA_VERSION, "unsupported demand schema")
        yield db


def _read(row: sqlite3.Row) -> Job:
    require(type(row["ids"]) is str, "invalid demand ids")
    require(row["status"] in STATUSES, "invalid demand status")
    return Job(
        row["key"],
        row["provider"],
        row["mode"],
        row["text"],
        loads(row["ids"].encode(), limit=4096),
        row["season"],
        row["episode"],
        row["year"],
        row["created_at"],
    )


def submit(directory: Path, provider: str, query: Query, now: int) -> str | None:
    """Join active work or enqueue it. A full or cooling queue declines immediately."""
    require(
        isinstance(query, Query) and query.offset == 0 and not query.recent,
        "not a targeted search",
    )
    job = Job(
        uuid4().hex,
        provider,
        query.mode,
        query.text,
        query.ids,
        query.season,
        query.episode,
        query.year,
        now,
    )
    fingerprint = job.fingerprint()
    with _connect(directory, write=True) as db:
        db.execute(
            "DELETE FROM demand_job WHERE status='pending' AND created_at<=?",
            (now - PENDING_TTL,),
        )
        previous = db.execute(
            """SELECT key,status FROM demand_job WHERE request_key=?
               AND (status='pending' OR finished_at>?)
               ORDER BY created_at DESC LIMIT 1""",
            (fingerprint, now - COOLDOWN),
        ).fetchone()
        if previous:
            return (
                _validate_key(previous["key"])
                if previous["status"] == "pending"
                else None
            )
        count = db.execute(
            "SELECT count(*) FROM demand_job WHERE status='pending'"
        ).fetchone()[0]
        if count >= MAX_PENDING:
            return None
        db.execute(
            """INSERT INTO demand_job(key,request_key,provider,mode,text,ids,
               season,episode,year,created_at,status) VALUES(?,?,?,?,?,?,?,?,?,?,'pending')""",
            (
                job.key,
                fingerprint,
                provider,
                job.mode,
                job.text,
                dumps(job.ids).decode(),
                job.season,
                job.episode,
                job.year,
                now,
            ),
        )
        return job.key


def pending(directory: Path, provider: str, now: int) -> list[Job]:
    _provider(provider)
    integer(now)
    with _connect(directory) as db:
        rows = db.execute(
            """SELECT * FROM demand_job WHERE status='pending' AND provider=?
               AND created_at>? AND created_at<=? ORDER BY created_at,rowid LIMIT ?""",
            (provider, now - PENDING_TTL, now, MAX_PENDING),
        )
        return [_read(row) for row in rows]


def expire(directory: Path, key: str) -> None:
    """Release a slot without caching a miss when a retry outlives its job."""
    _validate_key(key)
    with _connect(directory, write=True) as db:
        db.execute("DELETE FROM demand_job WHERE key=? AND status='pending'", (key,))


def finish(directory: Path, key: str, now: int, *, published: bool) -> None:
    """A late callback must never settle a replacement for an expired job."""
    _validate_key(key)
    integer(now)
    require(type(published) is bool, "invalid demand completion")
    with _connect(directory, write=True) as db:
        db.execute(
            """UPDATE demand_job SET status=?, finished_at=? WHERE key=?
               AND status='pending' AND created_at>? AND created_at<=?""",
            ("published" if published else "miss", now, key, now - PENDING_TTL, now),
        )
        db.execute(
            """DELETE FROM demand_job WHERE rowid IN (
               SELECT rowid FROM demand_job WHERE status<>'pending'
               ORDER BY finished_at DESC,rowid DESC LIMIT -1 OFFSET ?)""",
            (MAX_RETAINED,),
        )


def status(directory: Path, key: str, now: int) -> str:
    _validate_key(key)
    integer(now)
    with _connect(directory) as db:
        row = db.execute("SELECT * FROM demand_job WHERE key=?", (key,)).fetchone()
        if row is None:
            return "expired"
        job = _read(row)
        if row["status"] == "pending" and job.created_at + PENDING_TTL <= now:
            return "expired"
        return row["status"]


# Kept separate from the frozen v1 job payload. Old processes can still read
# and finish these jobs during an upgrade. No extra copy of search text or IDs.
PHASES = frozenset(
    {
        "discovery",
        "detail",
        "mapping",
        "publication",
        "publication_failed",
        "ambiguous",
        "no_candidate",
        "cooldown",
        "failed",
        "unresolved",
        "no_offer",
    }
)


def record(directory: Path, key: str, phase: str, retry_at: int = 0) -> None:
    _validate_key(key)
    require(phase in PHASES, "invalid indexing phase")
    integer(retry_at)
    with _connect(directory, write=True) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS demand_phase(
            key TEXT PRIMARY KEY, phase TEXT NOT NULL, retry_at INTEGER NOT NULL)""")
        db.execute("""CREATE TRIGGER IF NOT EXISTS demand_phase_cleanup
            AFTER DELETE ON demand_job BEGIN
            DELETE FROM demand_phase WHERE key=old.key;
            END""")
        db.execute(
            """INSERT OR REPLACE INTO demand_phase
               SELECT key,?,? FROM demand_job WHERE key=? AND status='pending'""",
            (phase, retry_at, key),
        )


def prune(directory: Path, now: int) -> None:
    """Expire idle history too, even when nobody submits a replacement."""
    integer(now)
    with _connect(directory, write=True) as db:
        db.execute(
            """DELETE FROM demand_job WHERE
               (status='pending' AND created_at<=?) OR finished_at<=?""",
            (now - PENDING_TTL, now - COOLDOWN),
        )


@dataclass(frozen=True)
class Diagnostic:
    provider: str
    status: str
    phase: str
    age_s: int
    retry_at: int


def diagnostics(
    directory: Path, now: int, query: Query | None = None
) -> list[Diagnostic]:
    """Local read-only summary. Do not initialize a queue as the exec user."""
    path = directory / FILENAME
    if not path.is_file():
        return []
    with closing(
        sqlite3.connect(
            path.resolve().as_uri() + "?mode=ro", uri=True, timeout=SQLITE_TIMEOUT
        )
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='demand_job'"
        ).fetchone():
            return []
        phases = {}
        if db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='demand_phase'"
        ).fetchone():
            phases = {
                key: (phase, retry)
                for key, phase, retry in db.execute(
                    "SELECT key,phase,retry_at FROM demand_phase LIMIT ?",
                    (MAX_RETAINED + MAX_PENDING,),
                )
            }
        result = []
        for row in db.execute(
            """SELECT * FROM demand_job WHERE
               (status='pending' AND created_at>?) OR finished_at>?
               ORDER BY created_at DESC LIMIT ?""",
            (now - PENDING_TTL, now - COOLDOWN, MAX_PENDING + MAX_RETAINED),
        ):
            job = _read(row)
            if query is not None and (
                job.mode,
                job.ids,
                job.text,
                job.year,
                job.season,
                job.episode,
            ) != (
                query.mode,
                query.ids,
                query.text,
                query.year,
                query.season,
                query.episode,
            ):
                continue
            phase, retry = phases.get(job.key, ("unknown", 0))
            if phase not in PHASES:
                phase = "unknown"
            integer(retry)
            if row["finished_at"] is not None:
                retry = max(retry, integer(row["finished_at"]) + COOLDOWN)
            result.append(
                Diagnostic(
                    job.provider,
                    row["status"],
                    phase,
                    max(0, now - job.created_at),
                    retry,
                )
            )
        return result
