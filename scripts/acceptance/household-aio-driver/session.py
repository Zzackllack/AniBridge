from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import httpx
from upstream import pilot_filmo, pilot_run

AIO = "http://anibridge:8000"
RESULT = Path("/fixture-control/result.json")
CONTROL = Path("/fixture-control")
STATE = Path("/state")
DATA = Path("/data")
FAILURE_LOG = Path("/data/acceptance-aio-fixture-events.jsonl")


def credentials() -> dict:
    saved = json.loads((DATA / "credentials.json").read_text())
    return {
        "indexer_key": saved["INDEXER_API_KEY"],
        "qbit_username": "anibridge",
        "qbit_password": saved["QBIT_PASSWORD"],
    }


def config_hashes() -> dict:
    result = {}
    for path in (
        Path("/config/settings.json"),
        Path("/config/worker.json"),
        Path("/config/metadata-token"),
        Path("/data/credentials.json"),
    ):
        if path.is_file():
            result[str(path)] = pilot_run.digest(path)
    return result


def poll(check, seconds: float, interval: float = 1.0, message: str = "wait expired"):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(interval)
    raise TimeoutError(message)


def wait_aio(seconds: float = 90) -> None:
    def ready() -> bool:
        try:
            with httpx.Client(trust_env=False, timeout=2) as http:
                return http.get(AIO + "/health").status_code == 200
        except httpx.HTTPError:
            return False

    poll(ready, seconds, 0.5, "AIO did not become healthy")


def wait_client(
    name: str, port: int, config: Path, version: str
) -> tuple[httpx.Client, str]:
    key = pilot_filmo.api_key(config)

    def ready() -> bool:
        try:
            with httpx.Client(
                headers={"X-Api-Key": key}, trust_env=False, timeout=3
            ) as probe:
                return (
                    probe.get(
                        f"http://{name}:{port}{version}/system/status"
                    ).status_code
                    == 200
                )
        except httpx.HTTPError:
            return False

    poll(ready, 90, 1, f"{name} API did not become ready")
    # Return an unopened client so callers can use it as a context manager.
    client = httpx.Client(
        base_url=f"http://{name}:{port}{version}",
        headers={"X-Api-Key": key},
        trust_env=False,
        timeout=30,
    )
    return client, key


class QbitSession:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def __enter__(self) -> httpx.Client:
        return self.client

    def __exit__(self, *args: object) -> None:
        self.client.close()


def qbit_session() -> QbitSession:
    secrets = credentials()
    client = httpx.Client(base_url=AIO, trust_env=False, timeout=30)
    response = client.post(
        "/api/v2/auth/login",
        data={
            "username": secrets["qbit_username"],
            "password": secrets["qbit_password"],
        },
    )
    if (
        response.status_code != 200
        or response.text.strip() != "Ok."
        or "SID" not in client.cookies
    ):
        client.close()
        raise RuntimeError(f"qBittorrent login failed: {response.status_code}")
    return QbitSession(client)


def qbit_jobs(api: httpx.Client) -> list[dict]:
    response = api.get("/api/v2/torrents/info")
    response.raise_for_status()
    return response.json()


def sqlite_ro(path: Path) -> sqlite3.Connection:
    return closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10))


def job_record(job_id: int | None = None, hash_value: str | None = None) -> dict | None:
    with sqlite_ro(DATA / "anibridge_jobs.db") as db:
        if job_id is not None:
            row = db.execute(
                "SELECT j.id,j.status,d.attempts FROM job j "
                "JOIN durable_request d ON j.id=d.job_id WHERE j.id=?",
                (job_id,),
            ).fetchone()
        else:
            row = db.execute(
                "SELECT j.id,j.status,d.attempts FROM job j "
                "JOIN durable_request d ON j.id=d.job_id "
                "JOIN clienttask c ON j.id=c.job_id WHERE c.hash=?",
                (hash_value,),
            ).fetchone()
    return None if row is None else {"id": row[0], "status": row[1], "attempts": row[2]}


def job_counts() -> dict:
    with sqlite_ro(DATA / "anibridge_jobs.db") as db:
        return {
            "job": db.execute("SELECT count(*) FROM job").fetchone()[0],
            "durable_request": db.execute(
                "SELECT count(*) FROM durable_request"
            ).fetchone()[0],
            "clienttask": db.execute("SELECT count(*) FROM clienttask").fetchone()[0],
            "grab_alias": db.execute("SELECT count(*) FROM grab_alias").fetchone()[0],
        }
