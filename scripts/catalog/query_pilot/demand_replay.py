"""Offline real client-to-worker demand replay through fixture local state.

Exercises the production ProviderSearch/Client, shared local demand queue,
DemandRunner/Collector/enricher and published read catalog. No socket or live
provider/canonical request is made; the metadata query server runs over an
in-process ASGI transport and every fetcher is a bounded local fixture.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path

import httpx
from app.catalog.query_providers import ProviderSearch
from app.catalog.state_schema import STATEMENTS as API_STATEMENTS
from catalog_core import demand, demand_channel
from catalog_core.providers.aniworld import Link, Page, parse
from catalog_core.providers.transport import Fetch
from catalog_core.query_client import Cache, Client
from catalog_worker.canonical import Enricher
from catalog_worker.collector import Collector, Ready
from catalog_worker.config import Config, load
from catalog_worker.demand_runner import DemandRunner
from catalog_worker.query_server import create_app
from catalog_worker.read_catalog import publish, read_pointer
from catalog_worker.state import State

PROVIDER = "aniworld.to"
SOURCE_ID = "demand-replay"
TOKEN = "disposable-demand-replay-token"
TITLE_PATH = "/anime/stream/example"
SEASON_PATH = TITLE_PATH + "/staffel-1"
EPISODE_PATH = SEASON_PATH + "/episode-1"
TITLE_NAME = "Example Show"
EPISODE_NAME = "One"
TVDB_ID = "123"
YEAR = 2020
POLL_SECONDS = 0.05
SKYHOOK = "https://skyhook.sonarr.tv"

TITLE_HTML = f"""<html><body>
<h1>{TITLE_NAME}</h1>
<a href="{SEASON_PATH}">Season 1</a>
<span itemprop="startDate">
  <a href="https://aniworld.to/animes/jahr/{YEAR}">{YEAR}</a>
</span>
</body></html>""".encode()

SEASON_HTML = f"""<html><body>
<a href="{EPISODE_PATH}">{EPISODE_NAME}</a>
</body></html>""".encode()

EPISODE_HTML = f"""<html><body>
<h1 class="episode-title">
  <span class="episode-title__context">{TITLE_NAME} &#183; Staffel 1 &#183; Episode 1</span>
  <span class="episode-title__main">{EPISODE_NAME}</span>
</h1>
<button data-provider-name="VOE" data-play-url="/r?t=private" data-language-id="1"></button>
<button data-provider-name="VOE" data-play-url="/r?t=private" data-language-id="2"></button>
</body></html>""".encode()


def fixture_pages() -> dict[str, Page]:
    return {
        TITLE_PATH: parse(TITLE_HTML, "detail", TITLE_PATH),
        SEASON_PATH: parse(SEASON_HTML, "detail", SEASON_PATH),
        EPISODE_PATH: parse(EPISODE_HTML, "detail", EPISODE_PATH),
    }


def canonical_fetcher(calls: list[tuple[str, dict | None]]):
    async def fetch(origin: str, path: str, **kwargs) -> Fetch:
        if origin != SKYHOOK:
            raise AssertionError(f"unexpected canonical origin: {origin}")
        calls.append((path, kwargs.get("query")))
        if path == f"/v2/tvdb/shows/eng/{TVDB_ID}/official":
            payload = {"title": TITLE_NAME, "tvdbId": int(TVDB_ID), "year": YEAR}
        elif path == "/v2/tvdb/search":
            payload = [
                {
                    "tvdbId": int(TVDB_ID),
                    "title": TITLE_NAME,
                    "firstAired": f"{YEAR}-01-01",
                }
            ]
        elif path == f"/v1/tvdb/shows/en/{TVDB_ID}":
            payload = {
                "tvdbId": int(TVDB_ID),
                "title": TITLE_NAME,
                "firstAired": f"{YEAR}-01-01",
                "episodes": [
                    {
                        "seasonNumber": 1,
                        "episodeNumber": 1,
                        "title": EPISODE_NAME,
                    }
                ],
            }
        else:
            raise AssertionError(f"unexpected canonical request: {path}")
        return Fetch("ok", json.dumps(payload).encode())

    return fetch


async def forbidden_provider_fetch(origin: str, path: str, **kwargs) -> Fetch:
    raise AssertionError(f"unexpected provider fetch: {origin} {path}")


def worker_config(root: Path) -> Config:
    state_dir = root / "state"
    output_dir = root / "read"
    state_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = root / "worker.json"
    path.write_text(
        json.dumps(
            {
                "providers": {PROVIDER: "https://aniworld.to"},
                "canonical_sources": {"tv": "skyhook", "movie": "off"},
                "publication_sources": ["skyhook-v1"],
                "state_dir": str(state_dir),
                "output_dir": str(output_dir),
                "source_id": SOURCE_ID,
            }
        )
        + "\n"
    )
    return load(path)


def api_database(path: Path) -> None:
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "CREATE TABLE job(id TEXT PRIMARY KEY,status TEXT,progress REAL,"
            "downloaded_bytes INTEGER,total_bytes INTEGER,speed REAL,eta INTEGER,"
            "message TEXT,result_path TEXT,source_site TEXT,created_at TEXT,"
            "updated_at TEXT)"
        )
        db.execute(
            "CREATE TABLE clienttask(hash TEXT PRIMARY KEY,name TEXT,slug TEXT,"
            "season INTEGER,episode INTEGER,language TEXT,site TEXT,job_id TEXT,"
            "save_path TEXT,category TEXT,added_on TEXT,completion_on TEXT,state TEXT)"
        )
        for statement in API_STATEMENTS:
            db.execute(statement)


def demand_rows(directory: Path) -> list[dict]:
    with closing(sqlite3.connect(directory / demand.FILENAME)) as db:
        db.row_factory = sqlite3.Row
        return [
            dict(row)
            for row in db.execute(
                "SELECT provider,mode,text,status FROM demand_job "
                "ORDER BY created_at,rowid"
            )
        ]


class WorkerPump:
    """Drive the real runner and collector without the production scheduler."""

    def __init__(
        self,
        config: Config,
        state: State,
        collector: Collector,
        runner: DemandRunner,
        wakeup: asyncio.Event,
        pages: dict[str, Page],
    ) -> None:
        self.config = config
        self.state = state
        self.collector = collector
        self.runner = runner
        self.wakeup = wakeup
        self.pages = pages
        self.served: list[str] = []
        self.published: list[int] = []
        self.running = True

    async def run(self) -> None:
        while self.running:
            await self.runner.step()
            if self.wakeup.is_set():
                self.wakeup.clear()
                metadata = publish(self.config, self.state, int(time.time()))
                self.published.append(metadata["revision"])
            if self.collector.priority_path is not None:
                self.collect_priority()
            await asyncio.sleep(POLL_SECONDS)

    def collect_priority(self) -> None:
        expected = self.collector.priority_path
        plan = self.collector.prepare()
        if plan is None or plan.path != expected:
            raise AssertionError(
                f"priority path was not claimed: expected {expected!r}, got {plan!r}"
            )
        page = self.pages.get(plan.path)
        if page is None:
            raise AssertionError(f"no fixture page for {plan.path}")
        self.collector.apply(Ready(plan, page))
        self.served.append(plan.path)


async def replay(root: Path, *, bootstrap: bool = False) -> dict:
    now = int(time.time())
    config = worker_config(root)
    config.output_dir.mkdir(parents=True, exist_ok=True)
    demand_dir = root / "demand"
    demand_dir.mkdir(parents=True, exist_ok=True)
    database = root / "api.sqlite"
    api_database(database)

    state_path = config.state_dir / f"{PROVIDER}.sqlite"
    state = State(state_path, PROVIDER)
    collector = None
    enricher = None
    client = None
    pump: WorkerPump | None = None
    pump_task = None
    try:
        # Start with a known series title only: no entity, episode or release.
        state.listing(Page((Link(TITLE_PATH, TITLE_NAME),), (), 0, None), now)
        if state.db.execute("SELECT count(*) FROM entity").fetchone()[0] != 0:
            raise AssertionError("fixture ledger must start without episodes")
        # Also exercise a first install before a read catalog exists.
        initial_revision = 0 if bootstrap else publish(config, state, now)["revision"]

        app = create_app(config.output_dir, TOKEN)
        client = Client(
            "http://127.0.0.1",
            SOURCE_ID,
            TOKEN,
            Cache(root / "query-cache.sqlite"),
            demand_dir=demand_dir,
            transport=httpx.ASGITransport(app=app),
        )
        work_dir = root / "query-work"
        work_dir.mkdir()
        search = ProviderSearch(
            client,
            database,
            work_dir,
            (PROVIDER,),
            demand_dir=demand_dir,
        )

        collector = Collector(config, state, fetcher=forbidden_provider_fetch)
        canonical_calls: list[tuple[str, dict | None]] = []
        enricher = Enricher(
            config.canonical_sources,
            fetcher=canonical_fetcher(canonical_calls),
            states=[state],
        )
        wakeup = asyncio.Event()
        runner = DemandRunner(demand_dir, collector, enricher, wakeup)
        pump = WorkerPump(config, state, collector, runner, wakeup, fixture_pages())
        pump_task = asyncio.create_task(pump.run())

        params = {
            "t": "tvsearch",
            **({"tvdbid": TVDB_ID} if bootstrap else {"q": TITLE_NAME}),
            "season": "1",
            "ep": "1",
        }
        cold_started = time.monotonic()
        cold = await search.search(params, now=int(time.time()))
        cold_s = round(time.monotonic() - cold_started, 3)
        if pump_task.done() and not pump_task.cancelled():
            await pump_task

        cold_rows, cold_total, cold_headers = cold
        if not cold_rows or cold_total != len(cold_rows):
            raise AssertionError(
                f"expected same-search releases, got total={cold_total} rows={len(cold_rows)}"
            )
        if {row["language"] for row in cold_rows} != {"de-dub", "en-sub"}:
            raise AssertionError("unexpected release languages in cold response")
        for row in cold_rows:
            if (
                row["provider"] != PROVIDER
                or row["kind"] != "episode"
                or row["season"] != 1
                or row["episode"] != 1
                or row["native_season"] != 1
                or row["native_episode"] != 1
                or row["namespace"] != "tvdb"
                or row["external_id"] != TVDB_ID
            ):
                raise AssertionError(f"unexpected canonical/native row: {row}")
        if pump.served != [TITLE_PATH, SEASON_PATH, EPISODE_PATH]:
            raise AssertionError(f"unexpected collected pages: {pump.served}")
        expected = [f"/v2/tvdb/shows/eng/{TVDB_ID}/official"] if bootstrap else []
        if [path for path, _ in canonical_calls] != expected + [
            "/v2/tvdb/search",
            f"/v1/tvdb/shows/en/{TVDB_ID}",
        ]:
            raise AssertionError(f"unexpected canonical calls: {canonical_calls}")
        queue_rows = demand_rows(demand_dir)
        if len(queue_rows) != 1 or queue_rows[0]["status"] != "published":
            raise AssertionError(f"unexpected demand queue rows: {queue_rows}")
        if queue_rows[0]["text"] != ("" if bootstrap else TITLE_NAME.casefold()):
            raise AssertionError(f"unexpected demand text: {queue_rows[0]}")
        pointer = read_pointer(config.output_dir)
        if pointer["revision"] <= initial_revision:
            raise AssertionError("publish did not advance the read catalog revision")
        if demand_channel.hint(demand_dir, PROVIDER) != pointer["revision"]:
            raise AssertionError("published revision was not announced to clients")

        # A repeated search is served from the warm cache and never wakes work.
        warm_pages = len(pump.served)
        warm_requests = client.requests
        warm_hits = client.hits
        warm = await search.search(params, now=int(time.time()))
        await asyncio.sleep(0.15)
        warm_rows, warm_total, warm_headers = warm
        if warm != cold:
            raise AssertionError("warm repeat did not return the same response")
        if client.requests != warm_requests or client.hits <= warm_hits:
            raise AssertionError("warm repeat did not use the client cache")
        if len(pump.served) != warm_pages:
            raise AssertionError("warm repeat triggered collection work")
        if demand.pending(demand_dir, PROVIDER, int(time.time())):
            raise AssertionError("warm repeat left pending demand")
        if len(demand_rows(demand_dir)) != 1:
            raise AssertionError("warm repeat submitted another demand job")
        if app.state.completed < 1:
            raise AssertionError("query server did not answer over ASGI")

        return {
            "status": "passed",
            "initial_revision": initial_revision,
            "final_revision": pointer["revision"],
            "published_revisions": pump.published,
            "collected_pages": pump.served,
            "canonical_requests": [path for path, _ in canonical_calls],
            "demand": queue_rows,
            "cold": {
                "total": cold_total,
                "languages": sorted(row["language"] for row in cold_rows),
                "release_ids": [row["release_id"] for row in cold_rows],
                "headers": cold_headers,
                "duration_s": cold_s,
            },
            "warm": {
                "total": warm_total,
                "rows_equal": warm_rows == cold_rows,
                "headers_equal": warm_headers == cold_headers,
                "client_requests_unchanged": client.requests == warm_requests,
                "client_cache_hits": client.hits - warm_hits,
                "collected_pages_unchanged": len(pump.served) == warm_pages,
            },
        }
    finally:
        if pump is not None:
            pump.running = False
        if pump_task is not None:
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)
        if enricher is not None:
            await enricher.close()
        if client is not None:
            await client.close()
        if collector is not None:
            await collector.close()
        state.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--root",
        type=Path,
        help="new empty disposable directory (default: temporary directory)",
    )
    parser.add_argument(
        "--bootstrap",
        action="store_true",
        help="start without a published catalog and search by TVDB ID only",
    )
    args = parser.parse_args()
    if args.root is None:
        with tempfile.TemporaryDirectory(prefix="demand-replay-") as temporary:
            result = asyncio.run(
                asyncio.wait_for(replay(Path(temporary), bootstrap=args.bootstrap), 30)
            )
    else:
        args.root.mkdir(parents=True, exist_ok=True)
        if any(args.root.iterdir()):
            raise ValueError("--root must be an empty disposable directory")
        result = asyncio.run(
            asyncio.wait_for(replay(args.root, bootstrap=args.bootstrap), 30)
        )
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
