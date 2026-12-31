"""Read-only worker state observer for the household benchmark.

Run inside the collector/AIO container as a short-lived exec probe. It reads
only the fixture's own worker SQLite state, read pointers, events and demand
queue. It never writes product state and prints only selected fields.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

STATE = Path("/state")
READ = Path("/read")
DEMAND = Path("/demand")


def config() -> dict:
    try:
        return json.loads(Path("/config/worker.json").read_bytes())
    except (OSError, ValueError):
        return {"providers": {}}


def providers(config_data: dict) -> list[str]:
    value = config_data.get("providers")
    if isinstance(value, dict):
        return list(value)
    return []


def provider_root(provider: str) -> Path:
    return READ if provider == "aniworld.to" else READ / provider


def connect_ro(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    return db


def rows(db: sqlite3.Connection, query: str, args: tuple = ()) -> list[dict]:
    try:
        return [dict(row) for row in db.execute(query, args)]
    except sqlite3.Error:
        return []


def scalar(db: sqlite3.Connection, query: str, args: tuple = ()):
    try:
        row = db.execute(query, args).fetchone()
        return row[0] if row else None
    except sqlite3.Error:
        return None


def wait_mapping(
    provider_names: list[str], namespace: str, external_id: str, timeout: float
) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        results = {}
        missing = []
        for provider in provider_names:
            path = STATE / f"{provider}.sqlite"
            found = False
            try:
                if path.exists():
                    with closing(connect_ro(path)) as db:
                        row = rows(
                            db,
                            "SELECT checked_at FROM canonical_title WHERE namespace=? AND external_id=? LIMIT 1",
                            (namespace, external_id),
                        )
                        if row:
                            found = True
                            results[provider] = row[0]
            except (OSError, sqlite3.Error):
                pass
            if not found:
                missing.append(provider)
        if not missing:
            return {
                "ok": True,
                "at": time.time(),
                "namespace": namespace,
                "external_id": external_id,
                "providers": results,
            }
        if time.monotonic() >= deadline:
            return {
                "ok": False,
                "at": time.time(),
                "namespace": namespace,
                "external_id": external_id,
                "providers": results,
                "missing": missing,
            }
        time.sleep(0.05)


def read_pointer(provider: str) -> dict | None:
    path = provider_root(provider) / "current.json"
    try:
        raw = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    return {
        key: raw.get(key)
        for key in (
            "provider",
            "source_id",
            "revision",
            "catalog_schema_version",
            "published_at",
            "listing_checked_at",
            "coverage",
            "counts",
        )
        if key in raw
    }


def worker_events() -> list[dict]:
    path = STATE / "logs/worker.jsonl"
    if not path.exists():
        return []
    result = []
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    for line in lines[-2000:]:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        keep = {
            key: item[key]
            for key in (
                "timestamp",
                "provider",
                "stage",
                "outcome",
                "duration_s",
                "network_s",
                "parser_s",
                "requests",
                "http_status",
                "phase",
                "reason",
                "wait_s",
                "attempts",
            )
            if key in item
        }
        result.append(keep)
    return result


def demand_rows() -> list[dict]:
    path = DEMAND / "demand.sqlite"
    if not path.exists():
        return []
    try:
        with closing(connect_ro(path)) as db:
            rows_out = rows(db, "SELECT * FROM demand_job ORDER BY created_at, rowid")
    except (OSError, sqlite3.Error):
        return []
    for row in rows_out:
        row.pop("request_key", None)
        text = row.pop("text", "")
        row["text_len"] = len(text)
    return rows_out


def provider_snapshot(provider: str) -> dict:
    path = STATE / f"{provider}.sqlite"
    result: dict = {
        "provider": provider,
        "database": path.exists(),
        "read_pointer": read_pointer(provider),
    }
    if not path.exists():
        return result
    try:
        with closing(connect_ro(path)) as db:
            meta = rows(db, "SELECT * FROM worker_meta LIMIT 1")
            result["worker_meta"] = meta[0] if meta else None
            result["titles"] = rows(
                db,
                "SELECT title_id,path,display_title,year,media_type,observed_at,detail_status FROM title ORDER BY path",
            )
            result["mappings"] = rows(
                db,
                "SELECT title_id,namespace,external_id,evidence,checked_at FROM canonical_title ORDER BY title_id,namespace",
            )
            result["mapping_inputs"] = rows(
                db,
                "SELECT title_id,checked_at,next_due,outcome,failures FROM mapping_input ORDER BY title_id",
            )
            result["work"] = rows(
                db,
                "SELECT path,title_id,kind,due,lease_until,failures,checked_at FROM work ORDER BY path",
            )
            result["counts"] = {
                table: scalar(db, f"SELECT count(*) FROM {table}")
                for table in (
                    "title",
                    "entity",
                    "release",
                    "canonical_title",
                    "canonical_episode",
                    "work",
                    "listing_record",
                )
            }
            result["mapping_replay"] = rows(
                db,
                "SELECT title_id,matcher,examined_at,counts FROM matching_replay ORDER BY title_id",
            )
            publication_meta = rows(
                db,
                "SELECT generation,content_generation,published_generation,published_content_generation FROM publication_meta LIMIT 1",
            )
            result["publication_meta"] = (
                publication_meta[0] if publication_meta else None
            )
        result["publications"] = [
            {key: row.get(key) for key in ("revision", "published_at", "committed")}
            for row in (rows_publications(path))
        ]
    except (OSError, sqlite3.Error) as exc:
        result["error"] = type(exc).__name__
    return result


def rows_publications(path: Path) -> list[dict]:
    try:
        with closing(connect_ro(path)) as db:
            return rows(
                db,
                "SELECT revision,published_at,committed FROM publication ORDER BY revision",
            )
    except (OSError, sqlite3.Error):
        return []


def snapshot() -> dict:
    data = config()
    provider_names = providers(data)
    return {
        "at": time.time(),
        "providers": {name: provider_snapshot(name) for name in provider_names},
        "worker_events": worker_events(),
        "demand": demand_rows(),
    }


def main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("snapshot", "wait-mapping"))
    parser.add_argument("--provider", action="append", default=[])
    parser.add_argument("--namespace", default="tvdb")
    parser.add_argument("--external-id", required=False)
    parser.add_argument("--timeout", type=float, default=60)
    args = parser.parse_args(argv)
    if args.mode == "wait-mapping":
        if args.external_id is None:
            parser.error("--external-id required")
        names = args.provider or providers(config())
        result = wait_mapping(names, args.namespace, args.external_id, args.timeout)
        print(json.dumps(result))
        if not result["ok"]:
            raise SystemExit(1)
    else:
        print(json.dumps(snapshot()))


if __name__ == "__main__":
    main(sys.argv[1:])
