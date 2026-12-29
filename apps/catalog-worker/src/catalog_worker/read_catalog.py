"""One compact read catalog, atomically replaced after bounded validation."""

import fcntl
import hashlib
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from catalog_core import schema
from catalog_core.compact import release_summary
from catalog_core.diagnostics import phase
from catalog_core.files import ProcessLock, atomic_write, fsync_directory
from catalog_core.json_codec import INT64_MAX, dumps, integer, loads, require
from catalog_core.manifest import TABLE_LIMITS
from catalog_core.validation_scope import capture, captured

from .config import Config
from .export import RebuildRequired, copy
from .publication_base import clone, receipt
from .publication_state import acknowledge
from .state import State
from .storage import check

# Leave time for active readers to finish their separate SQL budgets.
PUBLICATION_LOCK_WAIT_S = 10
MAX_POINTER_BYTES = 65536


@contextmanager
def lease(root: Path, *, write: bool = False, deadline_s: float = 2) -> Iterator[None]:
    """Readers own bytes until SQL settles; a writer never unlinks leased data."""
    # Linux flock supports shared leases on a read-only descriptor. Readers
    # never need write access to the publisher's volume once the lock exists.
    path = root / "read.lock"
    with path.open("a+b" if write or not path.exists() else "rb") as handle:
        end = time.monotonic() + deadline_s
        while True:
            try:
                fcntl.flock(
                    handle, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB
                )
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise TimeoutError("catalog_busy") from None
                time.sleep(0.01)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def provider_root(root: Path, provider: str) -> Path:
    return root if provider == "aniworld.to" else root / provider


DATABASE_NAME = re.compile(r"read-[0-9a-f]{64}\.sqlite")
POINTER_TEMP_NAME = re.compile(r"\.current\.json\.[0-9a-f]{32}\.tmp")


def read_pointer(root: Path) -> dict:
    with (root / "current.json").open("rb") as stream:
        metadata = loads(stream.read(MAX_POINTER_BYTES + 1), MAX_POINTER_BYTES)
    require(isinstance(metadata, dict), "invalid catalog pointer")
    return metadata


def database_name(metadata: dict) -> str:
    name = metadata.get("database")
    require(
        isinstance(name, str) and DATABASE_NAME.fullmatch(name) is not None,
        "invalid read database",
    )
    return name


def database_file(root: Path, metadata: dict) -> Path:
    """Resolve only the immutable artifact the publisher itself can name.

    current.json is operator-owned, but a tampered or accidentally copied
    pointer must not let the read path open private worker state (or follow a
    symlink) under a read-only SQLite connection.
    """
    path = root / database_name(metadata)
    require(not path.is_symlink() and path.is_file(), "unsafe read database")
    return path


def obsolete_files(root: Path, keep: str | None) -> Iterator[Path]:
    for path in root.iterdir():
        if path.name != keep and (
            DATABASE_NAME.fullmatch(path.name) or POINTER_TEMP_NAME.fullmatch(path.name)
        ):
            yield path


def publish(config: Config, state: State, now: int, *, full: bool = False) -> dict:
    """A provider has one staging owner; its readers/collector remain independent."""
    root = provider_root(config.output_dir, state.provider)
    root.mkdir(parents=True, exist_ok=True)
    owner = ProcessLock(root / "publish.lock")
    try:
        try:
            previous = read_pointer(root)
        except FileNotFoundError:
            revision, active = 1, None
            reclaim = True
        else:
            revision = integer(previous.get("revision"), 1, INT64_MAX - 1) + 1
            active = previous.get("database")
            # A full export can still repair a damaged pointer. Until then,
            # leave candidates alone if the active name cannot be determined.
            reclaim = isinstance(active, str) and DATABASE_NAME.fullmatch(active)
        abandoned = list(obsolete_files(root, active)) if reclaim else []
        if abandoned:
            with lease(root, write=True, deadline_s=PUBLICATION_LOCK_WAIT_S):
                # The last attempt may have exited after replacing the pointer
                # but before syncing it. Persist the observed pointer before
                # removing the artifact an older pointer could still refer to.
                fsync_directory(root)
                for path in abandoned:
                    path.unlink()
        return _publish(config, state, now, revision, full=full)
    finally:
        owner.close()


def _publish(
    config: Config, state: State, now: int, revision: int, *, full: bool = False
) -> dict:
    """Export metadata only. No signed/compressed consumer artifact is built."""
    root = provider_root(config.output_dir, state.provider)
    # SQLite unlinks sort files while they remain open. Keep them under the
    # charged worker root so storage.used can account for their /proc descriptors.
    os.environ["SQLITE_TMPDIR"] = str(config.state_dir)
    destination = root / "staging.sqlite"
    # The staging owner lock proves no publisher still uses these names. Remove
    # abandoned SQLite sidecars too, before quota admission or opening a new DB:
    # a killed child can leave a hot rollback journal beside the old staging file.
    for suffix in ("", "-journal", "-wal", "-shm"):
        destination.with_name(destination.name + suffix).unlink(missing_ok=True)
    check(config, startup=True, public_reserve=1024**3)
    schema_version = 3 if state.provider == "filmo.to" else 2
    # Scoped row-proof reuse is currently defined only for schema2. Filmo uses
    # a full finite export until a schema3 admission scope is implemented.
    incremental = (
        schema_version == 2
        and not full
        and clone(config, state, root, destination, now)
    )
    db = (
        sqlite3.connect(destination)
        if incremental
        else schema.create(destination, version=schema_version)
    )
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA temp_store=FILE")
    data_version = db.execute("PRAGMA data_version").fetchone()[0]
    if incremental:
        capture(db)
    end = time.monotonic() + 300
    last_storage_check = 0.0

    def exhausted() -> bool:
        nonlocal last_storage_check
        current = time.monotonic()
        # Quota accounting walks owned files and /proc descriptors. Doing that
        # every 10,000 VM instructions made it part of SQL's inner loop. Retain
        # the wall/file caps per callback and account storage four times/second.
        if current - last_storage_check >= 0.25:
            check(config)
            last_storage_check = current
        return current >= end or destination.stat().st_size > 1024**3

    db.set_progress_handler(exhausted, 10000)
    try:
        with phase("export"):
            snapshot = copy(
                db,
                str(state.db.execute("PRAGMA database_list").fetchone()[2]),
                state.provider,
                config.publication_sources,
                incremental=incremental,
            )
            with phase("export_summary"):
                counts = {
                    name: schema.row_count(db, name, schema_version)
                    for name in TABLE_LIMITS
                }
                # Exact compact groups replace repeated whole-catalog TV/language
                # counts while a poll's cutoff includes the entire group. A later
                # cutoff still uses SQL; bootstrap timestamps are not release dates.
                summary = release_summary(db)
    except RebuildRequired, sqlite3.IntegrityError:
        db.close()
        destination.unlink(missing_ok=True)
        if not incremental:
            raise
        return _publish(config, state, now, revision, full=True)
    except BaseException:
        db.close()
        destination.unlink(missing_ok=True)
        raise
    try:
        with destination.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        metadata = {
            "provider": state.provider,
            "source_id": config.source_id,
            "revision": revision,
            "catalog_schema_version": schema_version,
            "identity_version": 2 if schema_version == 3 else 1,
            "published_at": now,
            "listing_checked_at": snapshot.listing_checked_at,
            "coverage": {"details": "partial", "mappings": "partial"},
            "counts": counts,
            "release_summary": summary,
            "artifact": {"sqlite_sha256": digest},
        }
        with phase("validation"):
            if incremental:
                schema.validate(destination, metadata, scope=captured(db))
            else:
                schema.validate(destination, metadata)
        require(
            db.execute("PRAGMA data_version").fetchone()[0] == data_version,
            "staging changed outside publisher",
        )
        with destination.open("rb") as stream:
            os.fsync(stream.fileno())
        metadata["database"] = f"read-{digest}.sqlite"
        target = root / metadata["database"]
        pointer = dumps(metadata)
        require(len(pointer) <= MAX_POINTER_BYTES, "catalog pointer too large")
        with (
            phase("publication_lock"),
            lease(root, write=True, deadline_s=PUBLICATION_LOCK_WAIT_S),
            phase("publication"),
        ):
            # The pointer is the sole commit point. Sync the new name before the
            # pointer can reference it. atomic_write then makes the pointer
            # durable before any obsolete catalog can be unlinked.
            # Replacing identical bytes also repairs an existing corrupted file.
            # The exclusive lease ensures no reader still owns the old inode.
            os.replace(destination, target)
            fsync_directory(root)
            atomic_write(root / "current.json", pointer)
            for old in obsolete_files(root, target.name):
                old.unlink()
        acknowledge(
            state.db,
            snapshot.generation,
            snapshot.content_generation,
            receipt(config, metadata),
            now,
        )
        return metadata
    finally:
        db.close()
        destination.unlink(missing_ok=True)


def verify(root: Path) -> dict:
    """One startup digest check, never a full file read per search."""
    with lease(root):
        metadata = read_pointer(root)
        with database_file(root, metadata).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != metadata["artifact"]["sqlite_sha256"]:
            raise ValueError("catalog_pair_mismatch")
        return metadata
