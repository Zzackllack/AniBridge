"""Own the finite metadata cache and user-local durable job scheduler."""

import asyncio
import sqlite3
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from catalog_core.files import ProcessLock
from catalog_core.query_client import Cache, Client
from loguru import logger

from app.config import DOWNLOAD_RATE_LIMIT_BYTES_PER_SEC, MAX_CONCURRENCY

from .async_database import call
from .client import ClientJobs
from .config import Config
from .executor import SubprocessExecutor
from .jobs import Jobs
from .query_providers import ProviderSearch
from .runner import Runner
from .strm_http import Playback

# Two 256-MiB children are the full private allowance; MAX_CONCURRENCY may be
# higher because the legacy scheduler does not share this budget.
MAX_CATALOG_DOWNLOADS = 2


class Runtime:
    def __init__(
        self,
        config: Config,
        database: Path,
        directory: Path,
        downloads: Path,
        origins: dict[str, str],
        hosts: tuple[str, ...],
        *,
        executor=None,
        transport=None,
        clock=time.time,
        strm_mode="direct",
        concurrency: int | None = None,
        bandwidth: int | None = None,
    ) -> None:
        if config.mode != "query" or not origins:
            raise ValueError("query pilot requires enabled provider origins")
        if executor is None and sys.platform != "linux":
            raise ValueError("private job enforcement requires Linux; use Docker")
        if concurrency is None:
            concurrency = max(1, min(MAX_CATALOG_DOWNLOADS, MAX_CONCURRENCY))
        if bandwidth is None:
            bandwidth = DOWNLOAD_RATE_LIMIT_BYTES_PER_SEC or None
        logger.debug(
            "Catalog scheduler: concurrency={}, bandwidth={}",
            concurrency,
            f"{bandwidth} B/s" if bandwidth else "unlimited",
        )
        directory.mkdir(parents=True, exist_ok=True)
        self.owner = ProcessLock(directory / "query.lock")
        self.directory = directory
        self.tasks = []
        self.clock = clock
        self.config = config
        try:
            self.metadata = None
            self.search = None
            try:
                self.metadata = Client(
                    config.origin,
                    config.source_id,
                    config.bearer_token(),
                    Cache(directory / "query-cache.sqlite"),
                    transport=transport,
                    demand_dir=config.demand_dir,
                    allow_private_http=config.allow_private_http,
                )
                self.search = ProviderSearch(
                    self.metadata,
                    database,
                    directory,
                    tuple(origins),
                    hosts,
                    demand_dir=config.demand_dir,
                )
            except sqlite3.Error:
                # A broken disposable cache cannot stop already accepted local jobs.
                # Search fails explicitly until the operator repairs that cache.
                pass
            self.jobs = Jobs(
                database,
                downloads,
                set(origins),
                metadata_limit=1024**3,
                hosts=hosts,
                strm_mode=strm_mode,
            )
            self.client = ClientJobs(self.jobs)
            self.runner = Runner(
                self.jobs,
                executor
                or SubprocessExecutor(
                    origins,
                    hosts,
                    downloads,
                    bandwidth=bandwidth,
                    strm_mode=strm_mode,
                ),
                clock=clock,
                concurrency=concurrency,
            )
            # Playback only needs a scratch directory, never a snapshot registry.
            self.playback = Playback(
                SimpleNamespace(directory=directory), self.jobs, origins, hosts
            )
        except BaseException:
            self.owner.close()
            raise

    def mapping_check(self, payload: dict) -> str | None:
        # The accepted self-contained request remains usable after cache eviction
        # or service loss. Identity/path checks happen in Jobs.decode/admission.
        if not payload.get("legacy"):
            payload["catalog_source"] = {
                "source_id": self.config.source_id,
                "origin": self.config.origin,
            }
            return "local_request"
        return None

    def legacy_path(self, payload: dict) -> None:
        return None

    async def removals(self) -> None:
        while True:
            try:
                # Claim commits in a worker thread before the executor is added
                # to running. Cleanup must not snapshot ownership in that gap.
                async with self.runner.lifecycle_lock:
                    await call(
                        self.client.settle_removals,
                        set(self.runner.running),
                        int(self.clock()),
                    )
            except OSError, sqlite3.Error:
                await asyncio.sleep(1)
            await asyncio.sleep(0.1)

    @asynccontextmanager
    async def running(self):
        try:
            self.tasks = [
                asyncio.create_task(self.runner.run()),
                asyncio.create_task(self.removals()),
            ]
            yield self
        finally:
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            try:
                if self.search is not None:
                    await self.search.close()
                await self.playback.close()
                if self.metadata is not None:
                    await self.metadata.close()
            finally:
                self.owner.close()
