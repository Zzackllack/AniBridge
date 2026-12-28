"""Promote requested pages in the existing collector, never start a second writer."""

import asyncio
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from catalog_core import demand, demand_channel
from catalog_core.providers.transport import AdmissionDeferred

from .canonical import Enricher
from .collector import Collector
from .demand_hints import hints
from .demand_identity import resolve
from .demand_paths import next_path
from .events import Events
from .read_catalog import provider_root, read_pointer


@dataclass
class Progress:
    """Disposable hints. Recovery uses the ledger and its publication journal."""

    title_id: str | None = None
    names: tuple[str, ...] | None = None
    paths: set[str] = field(default_factory=set)
    resume_at: int = 0
    generation: int | None = None
    publishing: bool = False


class DemandRunner:
    """One consumer per provider under the worker's existing process lock."""

    def __init__(
        self,
        directory: Path,
        collector: Collector,
        enricher: Enricher,
        wakeup: asyncio.Event,
    ) -> None:
        self.directory = directory
        self.collector = collector
        self.state = collector.state
        self.enricher = enricher
        self.wakeup = wakeup
        self.progress: dict[str, Progress] = {}
        self.next_export = 0.0

    async def finish(self, job: demand.Job, published: bool) -> None:
        if published:
            # Publication acknowledges a generation only after committing its pointer.
            root = provider_root(self.collector.config.output_dir, job.provider)
            pointer = read_pointer(root)
            if type(pointer.get("revision")) is not int:
                raise ValueError("invalid catalog revision")
            if pointer["revision"] != demand_channel.hint(self.directory, job.provider):
                await asyncio.to_thread(
                    demand_channel.announce,
                    self.directory,
                    job.provider,
                    pointer["revision"],
                )
        await asyncio.to_thread(
            demand.finish,
            self.directory,
            job.key,
            int(time.time()),
            published=published,
        )

    async def step(self) -> bool:
        state = self.state
        now = int(time.time())
        jobs = await asyncio.to_thread(
            demand.pending, self.directory, state.provider, now
        )
        active = {job.key for job in jobs}
        for key in self.progress.keys() - active:
            del self.progress[key]
        self.collector.priority_path = None
        if not jobs:
            return False

        acknowledged = state.db.execute(
            "SELECT published_generation FROM publication_meta"
        ).fetchone()[0]
        ready = None
        needs_export = False
        for job in jobs:
            progress = self.progress.setdefault(job.key, Progress())
            if not progress.publishing:
                if ready is None and progress.resume_at <= now:
                    ready = job
            elif progress.generation <= acknowledged:
                await self.finish(job, True)
            else:
                needs_export = True
        if needs_export and time.monotonic() >= self.next_export:
            # All providers still share the normal one-child gate and backoff.
            self.wakeup.set()
            self.next_export = time.monotonic() + 5
        if ready is not None:
            current = self.progress[ready.key]
            try:
                await self.advance(ready, current, now)
            except AdmissionDeferred as exc:
                current.resume_at = int(time.time()) + max(1, exc.seconds)
        return True

    def discovery_pending(self, now: int) -> bool:
        meta = self.state.meta()
        checked = meta["listing_checked_at"]
        if not checked or meta["next_listing"] <= now:
            return True
        # Only accelerate a normal, successful listing cadence. Never override
        # provider backoff or force a paginated movie inventory on a miss.
        if (
            self.state.provider in ("aniworld.to", "s.to")
            and now - checked >= 900
            and meta["next_listing"]
            == checked + self.collector.config.limits["listing_interval_s"]
            and meta["state"] == "partial"
        ):
            with self.state.db:
                self.state.db.execute("UPDATE worker_meta SET next_listing=?", (now,))
            return True
        return False

    def remember_change(self, progress: Progress) -> None:
        row = self.state.db.execute(
            "SELECT generation FROM publication_change WHERE title_id=?",
            (progress.title_id,),
        ).fetchone()
        if row:
            progress.generation = row[0]

    async def advance(self, job: demand.Job, progress: Progress, now: int) -> None:
        state = self.state
        tid = progress.title_id
        if tid is None:
            tid = resolve(state, job, names=progress.names or ())
            if tid is None and job.ids and progress.names is None:
                names = await hints(self.enricher, state, job)
                progress.names = names
                if names:
                    tid = resolve(state, job, names=names)
            if tid is None:
                if (job.text or progress.names) and self.discovery_pending(now):
                    raise AdmissionDeferred(1)
                await self.finish(job, False)
                return
            progress.title_id = tid

        # A normal publisher may acknowledge and clear the journal while
        # enrichment awaits a network response. Retain the observed target.
        self.remember_change(progress)
        path = next_path(
            state,
            tid,
            job,
            now,
            fresh_s=self.collector.config.limits["active_interval_s"],
        )
        if path is not None and (
            path in progress.paths
            or len(progress.paths)
            < self.collector.config.limits["title_requests_per_slice"]
        ):
            progress.paths.add(path)
            self.collector.priority_path = path
            return

        await self.enricher.tick(state, now, title_id=tid)
        if self.enricher.last_work in {
            "inputs_changed",
            "admission_deferred",
            "source_cooldown",
        }:
            raise AdmissionDeferred(2)
        self.remember_change(progress)
        if progress.generation is not None:
            progress.publishing = True
        else:
            await self.finish(job, False)

    async def run(self, events: Events) -> None:
        while True:
            try:
                busy = await self.step()
            except (OSError, sqlite3.Error, ValueError, TimeoutError) as exc:
                self.collector.priority_path = None
                events.emit(self.state.provider, "demand", type(exc).__name__, 0)
                await asyncio.sleep(2)
            else:
                await asyncio.sleep(0.1 if busy else 0.5)
