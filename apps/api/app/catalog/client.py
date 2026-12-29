"""One qBittorrent projection and durable alias-removal intents for catalog jobs."""

import json
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from .jobs import JobError, Jobs
from .output_paths import output_paths

# One bounded read page. Callers iterate to completion; they never materialize
# download history in a single query.
ALIAS_BATCH_SIZE = 100
JOB_BATCH_SIZE = 100
TASK_BATCH_SIZE = 100


def epoch(value: str | None) -> int:
    if not value:
        return 0
    return int(datetime.fromisoformat(value).replace(tzinfo=timezone.utc).timestamp())


def hash_values(hashes: str) -> list[str] | None:
    if hashes == "all":
        return None
    values = hashes.split("|")
    if not 1 <= len(values) <= 100 or any(
        len(value) != 40 or any(c not in "0123456789abcdefABCDEF" for c in value)
        for value in values
    ):
        raise JobError("invalid_request", 400)
    return [value.lower() for value in values]


class ClientJobs:
    def __init__(self, jobs: Jobs, public_root: str | None = None) -> None:
        self.jobs, self.public_root = jobs, public_root

    def alias_batches(
        self, hashes: str = "all", *, durable: bool = True, category: str | None = None
    ) -> Iterator[list[dict]]:
        """Read ordered alias pages; no reader remains leased across a yield."""
        values = hash_values(hashes)
        after = ""
        while True:
            with closing(self.jobs.db()) as db:
                batch = self._alias_page(
                    db, after, values, durable=durable, category=category
                )
            if not batch:
                return
            after = batch[-1]["hash"]
            yield batch

    @staticmethod
    def _alias_page(
        db: sqlite3.Connection,
        after: str,
        values: list[str] | None,
        *,
        durable: bool = True,
        category: str | None = None,
    ) -> list[dict]:
        where = (
            "c.hash>? AND "
            + ("" if durable else "NOT ")
            + "EXISTS (SELECT 1 FROM durable_request d WHERE d.job_id=c.job_id)"
        )
        params = [after]
        if values is not None:
            where += " AND c.hash IN (" + ",".join("?" for _ in values) + ")"
            params.extend(values)
        if category is not None:
            where += " AND coalesce(c.category,'')=?"
            params.append(category)
        return [
            dict(row)
            for row in db.execute(
                f"SELECT c.* FROM clienttask c WHERE {where} ORDER BY c.hash LIMIT {ALIAS_BATCH_SIZE}",
                params,
            )
        ]

    def aliases(self, hashes: str = "all") -> list[dict]:
        """Small-selection compatibility helper; runtime history uses batches."""
        return [row for batch in self.alias_batches(hashes) for row in batch]

    def views(
        self, *, durable: bool = True, category: str | None = None
    ) -> Iterator[dict]:
        for batch in self.alias_batches(durable=durable, category=category):
            with closing(self.jobs.db()) as db:
                projected = []
                for alias in batch:
                    record = db.execute(
                        "SELECT * FROM job WHERE id=?", (alias["job_id"],)
                    ).fetchone()
                    if durable:
                        projected.append(self.view(alias, dict(record)))
                    else:
                        from app.api.qbittorrent.projection import torrent_info_record

                        legacy = dict(alias)
                        for name in ("added_on", "completion_on"):
                            if legacy[name] is not None:
                                legacy[name] = datetime.fromisoformat(legacy[name])
                        projected.append(
                            torrent_info_record(
                                SimpleNamespace(**legacy),
                                SimpleNamespace(**dict(record)) if record else None,
                            )
                        )
            yield from projected

    @staticmethod
    def _has_other_alias(
        db: sqlite3.Connection, job: str, requested: list[str] | set[str]
    ) -> bool:
        return bool(
            db.execute(
                "SELECT 1 FROM clienttask WHERE job_id=? AND hash NOT IN ("
                + ",".join("?" for _ in requested)
                + ") LIMIT 1",
                [job, *requested],
            ).fetchone()
        )

    def _cancel_for_removal(
        self, db: sqlite3.Connection, job: sqlite3.Row, now: int
    ) -> None:
        target = self.jobs.cancellation_status(job["status"])
        if target != job["status"]:
            self.jobs.change_state(db, job["id"], target, job["prior_state"], now)

    def job_batches(self, hashes: str) -> Iterator[list[str]]:
        """Select at most 100 distinct jobs per read without loading history."""
        values = hash_values(hashes)
        after = ""
        while True:
            where = "c.job_id=d.job_id"
            params = [after]
            if values is not None:
                where += " AND c.hash IN (" + ",".join("?" for _ in values) + ")"
                params.extend(values)
            with closing(self.jobs.db()) as db:
                batch = [
                    row[0]
                    for row in db.execute(
                        "SELECT d.job_id FROM durable_request d WHERE d.job_id>? "
                        f"AND EXISTS (SELECT 1 FROM clienttask c WHERE {where}) "
                        f"ORDER BY d.job_id LIMIT {JOB_BATCH_SIZE}",
                        params,
                    )
                ]
            if not batch:
                return
            after = batch[-1]
            # Release the read connection before callers commit transitions.
            yield batch

    def transition(self, hashes: str, action: str, now: int) -> None:
        for batch in self.job_batches(hashes):
            for job in batch:
                self.jobs.action(job, action, now, include_hashes=False)

    def _relative_path(self, path: str) -> Path | None:
        try:
            return Path(path).resolve().relative_to(self.jobs.download_dir)
        except OSError, ValueError:
            return None

    def view(self, alias: dict, row: dict | None = None) -> dict:
        if row is None:
            row = self.jobs.get(alias["job_id"], include_hashes=False)
        projection = self.jobs.project(row)
        content = projection["content_path"] or ""
        save = alias["save_path"] or str(self.jobs.download_dir)
        # A replaced handoff path is unsafe even without public path mapping.
        relative = None
        if content and not Path(content).is_symlink():
            relative = self._relative_path(content)
        outside_root = bool(content and relative is None)
        if relative is None:
            content = ""
        else:
            save = str(Path(content).parent)
        if self.public_root:
            public_root = Path(self.public_root)
            relative_save = (
                relative.parent if relative is not None else self._relative_path(save)
            )
            save = str(
                public_root if relative_save is None else public_root / relative_save
            )
            if relative is not None:
                content = str(public_root / relative)
        view = {
            **projection,
            "hash": alias["hash"],
            "name": alias["name"],
            "category": alias["category"] or "",
            "save_path": save,
            "content_path": content,
            "completion_on": epoch(projection["completion_on"]),
            "added_on": epoch(alias["added_on"]),
            "downloaded": row["downloaded_bytes"] or 0,
            "upspeed": 0,
            "num_seeds": 0,
            "num_leechs": 0,
            "anibridge_output_missing": projection["anibridge_output_missing"]
            or outside_root,
        }
        return view

    def discard_output(self, job: dict) -> None:
        """Delete a published result and AniBridge-owned partials for one job.

        Callers only use this after `deleteFiles=true` and after no other alias
        still references the job. Root containment is rechecked here because a
        mutable database or a replaced symlink is not ownership proof.
        """
        result = job.get("result_path")
        if result:
            target = Path(result)
            if not target.is_symlink() and target.resolve().is_relative_to(
                self.jobs.download_dir
            ):
                target.unlink(missing_ok=True)
        try:
            payload = json.loads(job.get("payload") or "{}")
            root, _ = output_paths(payload, job["id"])
        except KeyError, TypeError, ValueError:
            return
        if root.is_symlink() or not root.resolve().is_relative_to(
            self.jobs.download_dir
        ):
            return
        try:
            shutil.rmtree(root)
        except FileNotFoundError:
            pass

    def remove(self, hashes: str, delete_files: bool, now: int) -> None:
        values = hash_values(hashes)
        after = ""
        while True:
            with closing(self.jobs.db()) as db, db:
                # Choose the aliases under the same lock used to admit them.
                db.execute("BEGIN IMMEDIATE")
                aliases = self._alias_page(db, after, values)
                if not aliases:
                    return
                after = aliases[-1]["hash"]
                grouped: dict[str, list[str]] = {}
                for alias in aliases:
                    grouped.setdefault(alias["job_id"], []).append(alias["hash"])
                for job_id, submitted in grouped.items():
                    body = json.dumps(
                        {
                            "job_id": job_id,
                            "hashes": submitted,
                            "delete_files": delete_files,
                        }
                    )
                    db.execute(
                        "INSERT INTO catalog_task VALUES(?, 'remove_aliases', 'queued', ?, 1, ?, ?)",
                        (str(uuid4()), body, now, now),
                    )
                    if not self._has_other_alias(db, job_id, submitted):
                        job = db.execute(
                            "SELECT j.id,j.status,d.prior_state FROM job j "
                            "JOIN durable_request d ON d.job_id=j.id WHERE j.id=?",
                            (job_id,),
                        ).fetchone()
                        self._cancel_for_removal(db, job, now)
            if len(aliases) < ALIAS_BATCH_SIZE:
                return

    def settle_removals(self, running: set[str], now: int) -> None:
        with closing(self.jobs.db()) as db:
            task_ids = [
                row["id"]
                for row in db.execute(
                    "SELECT id FROM catalog_task WHERE type='remove_aliases' "
                    "AND state='queued' ORDER BY created_at,rowid LIMIT ?",
                    (TASK_BATCH_SIZE,),
                )
            ]
        for task_id in task_ids:
            with closing(self.jobs.db()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                task = db.execute(
                    "SELECT body FROM catalog_task WHERE id=? AND state='queued'",
                    (task_id,),
                ).fetchone()
                if task is None:
                    continue
                body = json.loads(task["body"])
                job_id, requested = body["job_id"], set(body["hashes"])
                if not self._has_other_alias(db, job_id, requested):
                    job = db.execute(
                        "SELECT j.id,j.status,j.result_path,d.payload,d.prior_state "
                        "FROM job j JOIN durable_request d ON d.job_id=j.id WHERE j.id=?",
                        (job_id,),
                    ).fetchone()
                    # Serialize the final-alias decision with admission. Wait
                    # for the executor to release the files before cleanup.
                    self._cancel_for_removal(db, job, now)
                    if job_id in running:
                        continue
                    self.jobs.settle_cancel_in_transaction(db, job_id, now)
                    if body["delete_files"]:
                        self.discard_output(dict(job))
                for value in requested:
                    db.execute(
                        "DELETE FROM grab_alias WHERE hash=? AND job_id=?",
                        (value, job_id),
                    )
                    db.execute(
                        "DELETE FROM clienttask WHERE hash=? AND job_id=?",
                        (value, job_id),
                    )
                db.execute(
                    "UPDATE catalog_task SET state='succeeded',version=version+1,updated_at=? WHERE id=?",
                    (now, task_id),
                )
