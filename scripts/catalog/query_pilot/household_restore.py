"""Offline disposable upgrade/copy/restore regression for the API jobs DB.

Run with uv from the repository root:

    uv run --project apps/api python scripts/catalog/query_pilot/household_restore.py

Every database is created under a temporary or explicitly empty directory. The
real API preflight and migrations run in subprocesses against those copies, so
this never opens an operator's DATA_DIR or contacts a provider. Pass ``--root``
to keep the disposable artifacts for inspection.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
API_ROOT = REPO_ROOT / "apps" / "api"

PRE_REVISION = "20260204_0003"
HEAD_REVISION = "20261003_0008"
DATABASE_NAME = "anibridge_jobs.db"
BACKUP_NAME = DATABASE_NAME + ".pre-catalog-v3.backup"

_BASELINE_JOB = (
    "baseline",
    "completed",
    100.0,
    111,
    "/downloads/baseline.mkv",
    "aniworld.to",
    "2026-01-01",
    "2026-01-01",
)
_WAL_COMPLETED_JOB = (
    "wal-completed",
    "completed",
    100.0,
    456,
    "/downloads/wal.mkv",
    "s.to",
    "2026-01-02",
    "2026-01-02",
)
_WAL_QUEUED_JOB = (
    "wal-queued",
    "queued",
    0.0,
    0,
    "/downloads/queued.mkv",
    "aniworld.to",
    "2026-01-03",
    "2026-01-03",
)
_PREVIOUS_JOB = (
    "previous-backup",
    "completed",
    100.0,
    77,
    "/downloads/previous.mkv",
    "s.to",
    "2025-12-01",
    "2025-12-01",
)
_INSERT_JOB = (
    "INSERT INTO job("
    "id,status,progress,downloaded_bytes,result_path,source_site,"
    "created_at,updated_at"
    ") VALUES(?,?,?,?,?,?,?,?)"
)
_INSERT_CLIENT_TASK = (
    "INSERT INTO clienttask("
    "hash,name,slug,season,episode,language,site,job_id,save_path,added_on,state"
    ") VALUES(?,?,?,?,?,?,?,?,?,?,?)"
)


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _api_environment(data_dir: Path) -> dict[str, str]:
    download_dir = data_dir.parent / "downloads"
    download_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(
        DATA_DIR=str(data_dir),
        DOWNLOAD_DIR=str(download_dir),
        DB_MIGRATE_ON_STARTUP="0",
        LOG_LEVEL="CRITICAL",
        ANIBRIDGE_TEST_MODE="1",
        ANIBRIDGE_UPDATE_CHECK="0",
        ANIBRIDGE_LOG_PATH="/dev/null",
        CATALOG_SITES="aniworld.to,s.to,megakino",
        CATALOG_MODE="",
        CATALOG_CONFIG_FILE="",
        CATALOG_API_URL="",
        CATALOG_SOURCE_ID="",
        CATALOG_API_TOKEN="",
        CATALOG_API_TOKEN_FILE="",
        CATALOG_ALLOW_PRIVATE_HTTP="",
    )
    return env


def _run_api(data_dir: Path, statement: str, *, check: bool = True):
    result = subprocess.run(
        [sys.executable, "-c", statement],
        cwd=API_ROOT,
        env=_api_environment(data_dir),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if check and result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(
            f"API migration failed with exit {result.returncode}: {detail}"
        )
    return result


def api_upgrade_to(data_dir: Path, revision: str) -> None:
    _run_api(
        data_dir,
        "from alembic import command\n"
        "from app.db import models\n"
        f"command.upgrade(models._get_alembic_config(), {revision!r})",
    )


def api_migrate(data_dir: Path, *, check: bool = True):
    return _run_api(
        data_dir,
        "from app.db.models import apply_migrations\napply_migrations()",
        check=check,
    )


def api_verify_backup(data_dir: Path, backup: Path) -> None:
    _run_api(
        data_dir,
        "from pathlib import Path\n"
        "from app.db.preflight import verify_backup\n"
        f"verify_backup(Path({str(backup)!r}))",
    )


def _query(
    path: Path,
    statement: str,
    *,
    immutable: bool = False,
    parameters: tuple = (),
):
    if immutable:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
    else:
        connection = sqlite3.connect(path)
    with closing(connection) as db:
        return db.execute(statement, parameters).fetchall()


def _jobs(path: Path, *, immutable: bool = False) -> dict[str, str]:
    return dict(
        _query(path, "SELECT id,status FROM job ORDER BY id", immutable=immutable)
    )


def create_pre_migration_wal(case_dir: Path, template: Path) -> Path:
    """Copy the 0003 template and commit rows only into an uncheckpointed WAL."""
    data_dir = case_dir / "data"
    (case_dir / "downloads").mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    database = data_dir / DATABASE_NAME
    shutil.copyfile(template, database)

    # Put the baseline row in the main file so immutable main-only reads can
    # distinguish it from the later WAL-only rows.
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute(_INSERT_JOB, _BASELINE_JOB)
        connection.commit()
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    connection = sqlite3.connect(database)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        if not hasattr(sqlite3, "SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE"):
            raise RuntimeError("SQLite cannot retain an uncheckpointed WAL")
        connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        with connection:
            connection.execute(_INSERT_JOB, _WAL_COMPLETED_JOB)
            connection.execute(_INSERT_JOB, _WAL_QUEUED_JOB)
            connection.execute(
                _INSERT_CLIENT_TASK,
                (
                    "a" * 40,
                    "Wal.Example.S01E01",
                    "wal-example",
                    1,
                    1,
                    "German Dub",
                    "s.to",
                    "wal-completed",
                    "/downloads",
                    "2026-01-02",
                    "completed",
                ),
            )
    finally:
        connection.close()

    wal = database.with_name(database.name + "-wal")
    if not wal.is_file() or wal.stat().st_size == 0:
        raise RuntimeError("pre-migration fixture did not retain its WAL")
    return database


def copy_wal_snapshot(source_data_dir: Path, target_data_dir: Path) -> Path:
    """Copy a stopped database together with its committed WAL bytes."""
    target_data_dir.mkdir(parents=True, exist_ok=True)
    source = source_data_dir / DATABASE_NAME
    target = target_data_dir / DATABASE_NAME
    shutil.copyfile(source, target)
    source_wal = source.with_name(source.name + "-wal")
    if not source_wal.is_file():
        raise RuntimeError("source copy has no WAL to preserve")
    shutil.copyfile(source_wal, target.with_name(target.name + "-wal"))
    return target


def restore_backup(backup: Path, data_dir: Path) -> Path:
    """Restore a stopped database and discard any WAL belonging to the newer file."""
    data_dir.mkdir(parents=True, exist_ok=True)
    database = data_dir / DATABASE_NAME
    for suffix in ("-wal", "-shm"):
        database.with_name(database.name + suffix).unlink(missing_ok=True)
    temporary = data_dir / f".{database.name}.restore"
    try:
        shutil.copyfile(backup, temporary)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, database)
    finally:
        temporary.unlink(missing_ok=True)
    return database


def _verify_pre_migration_backup(backup: Path, expected_jobs: dict[str, str]) -> None:
    if not backup.is_file():
        raise AssertionError("expected retained pre-migration backup is missing")
    with closing(
        sqlite3.connect(backup.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise AssertionError("retained backup failed integrity check")
        if db.execute("SELECT version_num FROM alembic_version").fetchall() != [
            (PRE_REVISION,)
        ]:
            raise AssertionError("retained backup revision changed")
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_schema "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if tables != {
            "job",
            "episodeavailability",
            "clienttask",
            "strmurlmapping",
            "alembic_version",
        }:
            raise AssertionError("retained backup schema is unexpected")
        if dict(db.execute("SELECT id,status FROM job")) != expected_jobs:
            raise AssertionError("retained backup rows are incomplete")


def _verify_upgraded(data_dir: Path, *, forbidden: tuple[str, ...] = ()) -> None:
    database = data_dir / DATABASE_NAME
    with closing(sqlite3.connect(database)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise AssertionError("upgraded database failed integrity check")
        if db.execute("SELECT version_num FROM alembic_version").fetchall() != [
            (HEAD_REVISION,)
        ]:
            raise AssertionError("upgrade did not reach the current revision")
        jobs = dict(db.execute("SELECT id,status FROM job"))
        if jobs != {
            "baseline": "completed",
            "wal-completed": "completed",
            "wal-queued": "failed",
        }:
            raise AssertionError(f"upgraded job rows changed: {jobs!r}")
        if any(identifier in jobs for identifier in forbidden):
            raise AssertionError("unrelated row leaked into upgraded database")
        if db.execute(
            "SELECT downloaded_bytes,result_path,source_site FROM job "
            "WHERE id='wal-completed'"
        ).fetchone() != (456, "/downloads/wal.mkv", "s.to"):
            raise AssertionError("WAL-committed job fields were not preserved")
        if db.execute(
            "SELECT prior_state,error_code FROM durable_request "
            "WHERE job_id='wal-queued'"
        ).fetchone() != ("queued", "legacy_request_incomplete"):
            raise AssertionError("WAL-committed queued job was not migrated")
        if db.execute(
            "SELECT name,job_id,save_path,state FROM clienttask WHERE hash=?",
            ("a" * 40,),
        ).fetchone() != (
            "Wal.Example.S01E01",
            "wal-completed",
            "/downloads",
            "completed",
        ):
            raise AssertionError("WAL-committed client task was not preserved")


def _verify_rolled_back(data_dir: Path, expected_jobs: dict[str, str]) -> None:
    database = data_dir / DATABASE_NAME
    with closing(
        sqlite3.connect(database.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    ) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise AssertionError("rolled-back database failed integrity check")
        if db.execute("SELECT version_num FROM alembic_version").fetchall() != [
            (PRE_REVISION,)
        ]:
            raise AssertionError("rollback did not restore the old revision")
        tables = {
            row[0]
            for row in db.execute(
                "SELECT name FROM sqlite_schema "
                "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if "durable_request" in tables or "catalog_source" in tables:
            raise AssertionError("rollback left new catalog tables behind")
        if dict(db.execute("SELECT id,status FROM job")) != expected_jobs:
            raise AssertionError("rollback lost pre-migration rows")


def _expect_refusal(data_dir: Path, expected_error: str) -> None:
    result = api_migrate(data_dir, check=False)
    if result.returncode == 0:
        raise AssertionError("incompatible state was accepted")
    output = result.stderr + result.stdout
    if expected_error not in output:
        raise AssertionError(f"unexpected refusal: {output.strip()}")


def check_wal_copy_upgrade_rollback(root: Path, template: Path) -> dict:
    case_dir = root / "wal-copy"
    source_case = case_dir / "source"
    source_database = create_pre_migration_wal(source_case, template)
    source_wal = source_database.with_name(source_database.name + "-wal")
    wal_bytes = source_wal.stat().st_size
    if _jobs(source_database, immutable=True) != {"baseline": "completed"}:
        raise AssertionError("committed WAL rows unexpectedly reached the main file")

    target_case = case_dir / "upgrade"
    target_database = copy_wal_snapshot(source_case / "data", target_case / "data")
    target_wal = target_database.with_name(target_database.name + "-wal")
    if not target_wal.is_file() or target_wal.stat().st_size == 0:
        raise AssertionError("copy lost its WAL file")
    if _jobs(target_database, immutable=True) != {"baseline": "completed"}:
        raise AssertionError("copy checkpointed WAL rows into the main file")
    source_hashes = {path.name: sha256(path) for path in (source_database, source_wal)}

    api_migrate(target_case / "data")
    for path in (source_database, source_wal):
        if sha256(path) != source_hashes[path.name]:
            raise AssertionError("upgrade modified the source fixture")
    backup = target_database.with_name(BACKUP_NAME)
    expected_jobs = {
        "baseline": "completed",
        "wal-completed": "completed",
        "wal-queued": "queued",
    }
    _verify_pre_migration_backup(backup, expected_jobs)
    _verify_upgraded(target_case / "data")
    backup_hash = sha256(backup)

    # A restart on the upgraded copy must not replace the retained backup.
    api_migrate(target_case / "data")
    if sha256(backup) != backup_hash:
        raise AssertionError("restart replaced the retained backup")
    _verify_upgraded(target_case / "data")

    rollback_data = case_dir / "rollback" / "data"
    rollback_data.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        source = target_database.with_name(target_database.name + suffix)
        if source.exists():
            shutil.copyfile(source, rollback_data / (DATABASE_NAME + suffix))
    rollback_database = restore_backup(backup, rollback_data)
    _verify_rolled_back(rollback_data, expected_jobs)
    api_verify_backup(rollback_data, rollback_database)
    if sha256(backup) != backup_hash:
        raise AssertionError("rollback modified the retained backup")

    return {
        "status": "passed",
        "source_wal_bytes": wal_bytes,
        "backup_sha256": backup_hash,
        "upgraded_revision": HEAD_REVISION,
        "rollback_revision": PRE_REVISION,
    }


def check_previous_backup(root: Path, template: Path) -> dict:
    case_dir = root / "previous-backup"
    prior_data = case_dir / "prior" / "data"
    prior_data.mkdir(parents=True, exist_ok=True)
    prior_database = prior_data / DATABASE_NAME
    shutil.copyfile(template, prior_database)
    with closing(sqlite3.connect(prior_database)) as db:
        db.execute(_INSERT_JOB, _PREVIOUS_JOB)
        db.commit()
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    target_case = case_dir / "target"
    target_database = create_pre_migration_wal(target_case, template)
    backup = target_database.with_name(BACKUP_NAME)
    shutil.copyfile(prior_database, backup)
    previous_hash = sha256(backup)

    api_migrate(target_case / "data")
    if sha256(backup) != previous_hash:
        raise AssertionError("existing previous backup was overwritten")
    _verify_pre_migration_backup(backup, {"previous-backup": "completed"})
    _verify_upgraded(target_case / "data", forbidden=("previous-backup",))

    rollback_data = case_dir / "rollback" / "data"
    restore_backup(backup, rollback_data)
    _verify_rolled_back(rollback_data, {"previous-backup": "completed"})
    if sha256(backup) != previous_hash:
        raise AssertionError("rollback modified the previous backup")
    return {
        "status": "passed",
        "preserved_backup_sha256": previous_hash,
        "upgraded_revision": HEAD_REVISION,
        "rollback_revision": PRE_REVISION,
    }


def check_incompatible(root: Path, template: Path) -> dict:
    incompatible = root / "incompatible"

    unknown_data = incompatible / "unknown-schema" / "data"
    unknown_data.mkdir(parents=True, exist_ok=True)
    unknown_database = unknown_data / DATABASE_NAME
    with closing(sqlite3.connect(unknown_database)) as db:
        db.execute("CREATE TABLE foreign_state(value TEXT)")
        db.execute("INSERT INTO foreign_state VALUES ('do not touch')")
        db.commit()
    unknown_before = sha256(unknown_database)
    _expect_refusal(unknown_data, "Unsupported private database")
    if sha256(unknown_database) != unknown_before:
        raise AssertionError("refused unknown schema was modified")
    if unknown_database.with_name(BACKUP_NAME).exists() or list(
        unknown_data.glob(".catalog-backup-*")
    ):
        raise AssertionError("refused unknown schema left a backup")

    revision_data = incompatible / "unsupported-revision" / "data"
    revision_data.mkdir(parents=True, exist_ok=True)
    revision_database = revision_data / DATABASE_NAME
    shutil.copyfile(template, revision_database)
    with closing(sqlite3.connect(revision_database)) as db:
        db.execute("UPDATE alembic_version SET version_num='20990101_0001'")
        db.commit()
    revision_before = sha256(revision_database)
    _expect_refusal(revision_data, "Unsupported private database revision")
    if sha256(revision_database) != revision_before:
        raise AssertionError("refused revision was modified")
    if revision_database.with_name(BACKUP_NAME).exists():
        raise AssertionError("refused revision left a backup")

    damaged_case = incompatible / "damaged-backup"
    damaged_database = create_pre_migration_wal(damaged_case, template)
    damaged_wal = damaged_database.with_name(damaged_database.name + "-wal")
    damaged_backup = damaged_database.with_name(BACKUP_NAME)
    damaged_backup.write_bytes(b"not a sqlite backup")
    damaged_before = {path: sha256(path) for path in (damaged_database, damaged_wal)}
    _expect_refusal(damaged_case / "data", "Retained migration backup")
    if damaged_backup.read_bytes() != b"not a sqlite backup":
        raise AssertionError("refused damaged backup was replaced")
    if any(sha256(path) != digest for path, digest in damaged_before.items()):
        raise AssertionError("refused damaged backup changed live files")

    return {
        "unknown_schema": "refused",
        "unsupported_revision": "refused",
        "damaged_previous_backup": "refused",
    }


def run_regression(root: Path) -> dict:
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("regression root must be a new or empty directory")
    template_case = root / "template"
    template_data = template_case / "data"
    api_upgrade_to(template_data, PRE_REVISION)
    template = template_data / DATABASE_NAME
    return {
        "status": "passed",
        "template_revision": PRE_REVISION,
        "wal_copy_upgrade_rollback": check_wal_copy_upgrade_rollback(root, template),
        "previous_backup": check_previous_backup(root, template),
        "incompatible": check_incompatible(root, template),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        help="new or empty disposable directory; omitted uses a cleaned temp dir",
    )
    args = parser.parse_args(argv)
    if args.root is not None:
        root = args.root.resolve()
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            parser.error("--root must be a new or empty directory")
        result = run_regression(root)
    else:
        with tempfile.TemporaryDirectory(
            prefix="anibridge-household-restore-"
        ) as temporary:
            result = run_regression(Path(temporary))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
