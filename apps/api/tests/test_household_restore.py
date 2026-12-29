"""Household restore regression stays offline and disposable."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from scripts.catalog.query_pilot import household_restore as restore

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts/catalog/query_pilot/household_restore.py"


def _immutable(path: Path):
    return closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    )


def _file_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def test_cli_runs_disposable_wal_copy_upgrade_restore(tmp_path):
    root = tmp_path / "restore"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["status"] == "passed"
    assert summary["wal_copy_upgrade_rollback"]["status"] == "passed"
    assert summary["previous_backup"]["status"] == "passed"
    assert summary["incompatible"] == {
        "unknown_schema": "refused",
        "unsupported_revision": "refused",
        "damaged_previous_backup": "refused",
    }

    # The fixture really had committed rows only in an uncheckpointed WAL.
    source = root / "wal-copy/source/data/anibridge_jobs.db"
    source_wal = source.with_name(source.name + "-wal")
    assert summary["wal_copy_upgrade_rollback"]["source_wal_bytes"] > 0
    assert source_wal.stat().st_size > 0
    with _immutable(source) as db:
        assert db.execute("SELECT id FROM job").fetchall() == [("baseline",)]
    with closing(sqlite3.connect(source)) as db:
        assert db.execute("SELECT count(*) FROM job").fetchone() == (3,)

    # Copying preserves the WAL rows through the real API migration.
    upgraded = root / "wal-copy/upgrade/data/anibridge_jobs.db"
    backup = upgraded.with_name(restore.BACKUP_NAME)
    with closing(sqlite3.connect(upgraded)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (restore.HEAD_REVISION,)
        ]
        assert db.execute(
            "SELECT id,status,downloaded_bytes FROM job ORDER BY id"
        ).fetchall() == [
            ("baseline", "completed", 111),
            ("wal-completed", "completed", 456),
            ("wal-queued", "failed", 0),
        ]
        assert db.execute(
            "SELECT prior_state,error_code FROM durable_request WHERE job_id='wal-queued'"
        ).fetchone() == ("queued", "legacy_request_incomplete")
        assert db.execute(
            "SELECT job_id,state FROM clienttask WHERE hash=?",
            ("a" * 40,),
        ).fetchone() == ("wal-completed", "completed")
    assert _file_hash(backup) == summary["wal_copy_upgrade_rollback"]["backup_sha256"]
    with _immutable(backup) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (restore.PRE_REVISION,)
        ]
        assert db.execute("SELECT id,status FROM job ORDER BY id").fetchall() == [
            ("baseline", "completed"),
            ("wal-completed", "completed"),
            ("wal-queued", "queued"),
        ]
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='durable_request'"
        ).fetchone()

    # Rollback restores the old revision and pre-migration rows without new WAL.
    rolled_back = root / "wal-copy/rollback/data/anibridge_jobs.db"
    assert not rolled_back.with_name(rolled_back.name + "-wal").exists()
    with _immutable(rolled_back) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (restore.PRE_REVISION,)
        ]
        assert db.execute("SELECT id,status FROM job ORDER BY id").fetchall() == [
            ("baseline", "completed"),
            ("wal-completed", "completed"),
            ("wal-queued", "queued"),
        ]
        assert not db.execute(
            "SELECT 1 FROM sqlite_schema WHERE name='durable_request'"
        ).fetchone()

    # A pre-existing backup is preserved byte-for-byte, including on rollback.
    previous_backup = (
        root / "previous-backup/target/data/anibridge_jobs.db.pre-catalog-v3.backup"
    )
    assert (
        _file_hash(previous_backup)
        == summary["previous_backup"]["preserved_backup_sha256"]
    )
    with _immutable(previous_backup) as db:
        assert db.execute("SELECT id,status FROM job").fetchall() == [
            ("previous-backup", "completed")
        ]
    previous_rollback = root / "previous-backup/rollback/data/anibridge_jobs.db"
    with _immutable(previous_rollback) as db:
        assert db.execute("SELECT id,status FROM job").fetchall() == [
            ("previous-backup", "completed")
        ]
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (restore.PRE_REVISION,)
        ]

    # Incompatible states stay untouched and never acquire a backup.
    unknown = root / "incompatible/unknown-schema/data/anibridge_jobs.db"
    assert not unknown.with_name(restore.BACKUP_NAME).exists()
    with _immutable(unknown) as db:
        assert db.execute("SELECT value FROM foreign_state").fetchall() == [
            ("do not touch",)
        ]
    unsupported = root / "incompatible/unsupported-revision/data/anibridge_jobs.db"
    assert not unsupported.with_name(restore.BACKUP_NAME).exists()
    with _immutable(unsupported) as db:
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [
            ("20990101_0001",)
        ]
    damaged = (
        root
        / "incompatible/damaged-backup/data/anibridge_jobs.db.pre-catalog-v3.backup"
    )
    assert damaged.read_bytes() == b"not a sqlite backup"


def test_cli_refuses_nonempty_root(tmp_path):
    occupied = tmp_path / "occupied"
    occupied.mkdir()
    sentinel = occupied / "keep.txt"
    sentinel.write_text("keep")
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(occupied)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode != 0
    assert "new or empty" in result.stderr
    assert sentinel.read_text() == "keep"
    assert sorted(occupied.iterdir()) == [sentinel]


def test_run_regression_refuses_nonempty_directory(tmp_path):
    (tmp_path / "keep").write_text("keep")
    with pytest.raises(ValueError, match="new or empty"):
        restore.run_regression(tmp_path)


def test_restore_backup_discards_newer_wal(tmp_path):
    backup = tmp_path / "previous.sqlite"
    with closing(sqlite3.connect(backup)) as db:
        db.execute("CREATE TABLE marker(value TEXT)")
        db.execute("INSERT INTO marker VALUES ('restored')")
        db.commit()

    data = tmp_path / "data"
    data.mkdir()
    database = data / restore.DATABASE_NAME
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE marker(value TEXT)")
        db.execute("INSERT INTO marker VALUES ('newer')")
        db.commit()
    wal = database.with_name(database.name + "-wal")
    shm = database.with_name(database.name + "-shm")
    wal.write_bytes(b"stale wal")
    shm.write_bytes(b"stale shm")

    restore.restore_backup(backup, data)

    assert not wal.exists()
    assert not shm.exists()
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT value FROM marker").fetchall() == [("restored",)]
