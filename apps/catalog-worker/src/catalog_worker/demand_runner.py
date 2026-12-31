"""Promote requested pages in the existing collector, never start a second writer."""

import asyncio
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from catalog_core import demand, demand_channel
from catalog_core.protocol import Request
from catalog_core.providers.transport import AdmissionDeferred

from .canonical import Enricher
from .collector import Collector
from .demand_hints import hints
from .demand_identity import resolve_candidates
from .demand_paths import next_path
from .events import Events
from .publication_base import receipt
from .query_reader import execute
from .read_catalog import provider_root, read_pointer

LOCAL_RECHECK_S = 1


@dataclass
class Progress:
    """Disposable hints. Recovery uses the ledger and its publication journal."""

    title_id: str | None = None
    names: tuple[str, ...] | None = None
    paths: set[str] = field(default_factory=set)
    resume_at: int = 0
    generation: int | None = None
    publishing: bool = False
    publication_failures: int = 0
    reported: tuple[str, int] | None = None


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

    async def report(self, job: demand.Job, phase: str, retry_at: int = 0) -> None:
        progress = self.progress[job.key]
        if progress.reported != (phase, retry_at):
            await asyncio.to_thread(
                demand.record, self.directory, job.key, phase, retry_at
            )
            progress.reported = phase, retry_at

    def readable(self, job: demand.Job, pointer: dict) -> bool:
        # A committed pointer can outlive a removed or unreadable artifact.
        # Exercise the actual leased reader, not another full digest scan.
        response = execute(
            self.collector.config.output_dir,
            Request(
                operation="recent",
                provider=job.provider,
                params={"t": "search"},
                limit=1,
            ),
            int(time.time()),
        )
        return (
            response.revision == pointer["revision"]
            and response.snapshot_digest == pointer["artifact"]["sqlite_sha256"]
        )

    async def finish(self, job: demand.Job, published: bool) -> bool:
        if published:
            # Publication acknowledges a generation only after committing its pointer.
            root = provider_root(self.collector.config.output_dir, job.provider)
            pointer = read_pointer(root)
            if type(pointer.get("revision")) is not int:
                raise ValueError("invalid catalog revision")
            stored = self.state.db.execute(
                "SELECT receipt FROM publication_meta"
            ).fetchone()[0]
            if stored != receipt(self.collector.config, pointer):
                # The next step will recheck the job after the publisher has
                # acknowledged its pointer. Until then leave the job pending.
                return False
            if not await asyncio.to_thread(self.readable, job, pointer):
                return False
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
        return True

    async def acknowledge(self, job: demand.Job, progress: Progress, now: int) -> None:
        # Keep a damaged artifact from blocking unrelated jobs on this site.
        # Retry the read without fetching pages or advancing the canonical clock.
        try:
            if await self.finish(job, True):
                return
            phase = (
                "publication"
                if not progress.publication_failures
                else "publication_failed"
            )
        except (OSError, sqlite3.Error, ValueError, TimeoutError):
            phase = "publication_failed"
        progress.resume_at = now + 2 ** min(4, progress.publication_failures)
        progress.publication_failures += 1
        await self.report(job, phase, progress.resume_at)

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
            elif progress.generation is None or progress.generation <= acknowledged:
                if progress.resume_at <= now:
                    await self.acknowledge(job, progress, now)
            else:
                needs_export = True
        if needs_export and time.monotonic() >= self.next_export:
            # All providers still share the normal one-child gate and backoff.
            self.wakeup.set()
            self.next_export = time.monotonic() + 1
        if ready is not None:
            current = self.progress[ready.key]
            try:
                await self.advance(ready, current, now)
            except AdmissionDeferred as exc:
                current.resume_at = int(time.time()) + max(1, exc.seconds)
                await self.report(ready, "cooldown", current.resume_at)
        return bool(ready or needs_export)

    def discovery_pending(self, now: int) -> bool:
        meta = self.state.meta()
        checked = meta["listing_checked_at"]
        if not checked or meta["next_listing"] <= now:
            return True
        # A previous successful traversal may predate a partially staged
        # replacement. Its next page can be deferred by admission or backoff.
        if self.state.db.execute("SELECT 1 FROM listing_page LIMIT 1").fetchone():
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
            candidates = resolve_candidates(state, job, names=progress.names or ())
            if not candidates and job.ids and progress.names is None and not job.text:
                await self.report(job, "mapping")
                progress.names = await hints(self.enricher, state, job)
                candidates = resolve_candidates(state, job, names=progress.names)
            if len(candidates) > 1:
                await self.report(job, "ambiguous")
                await self.finish(job, False)
                return
            if not candidates:
                if (job.text or progress.names) and self.discovery_pending(now):
                    meta = state.meta()
                    retry = max(meta["blocked_until"], meta["next_listing"])
                    # A staged listing can publish new local titles long before
                    # next_listing. Recheck candidates locally on a bounded
                    # cadence without moving either provider admission clock.
                    staged = state.db.execute(
                        "SELECT 1 FROM listing_page LIMIT 1"
                    ).fetchone()
                    progress.resume_at = (
                        min(retry, now + LOCAL_RECHECK_S)
                        if staged and retry > now
                        else max(now + 1, retry)
                    )
                    await self.report(
                        job,
                        "cooldown" if retry > now else "discovery",
                        max(0, retry) if retry > now else 0,
                    )
                    return
                await self.report(
                    job, "no_candidate" if job.text or progress.names else "unresolved"
                )
                await self.finish(job, False)
                return
            tid = candidates.pop()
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
            blocked = state.meta()["blocked_until"]
            if blocked > now:
                raise AdmissionDeferred(blocked - now)
            await self.report(job, "detail")
            progress.paths.add(path)
            self.collector.priority_path = path
            return

        await self.report(job, "mapping")
        await self.enricher.tick(state, now, title_id=tid)
        if job.ids:
            # A background tick may have already failed this lookup, in which
            # case tick() is idle. The durable per-title clock covers both.
            failed = state.db.execute(
                "SELECT next_due FROM mapping_input WHERE title_id=? AND failures>0",
                (tid,),
            ).fetchone()
            if failed:
                if failed[0] >= job.created_at + demand.PENDING_TTL:
                    if self.collector.config.indexing_profile == "legacy":
                        await asyncio.to_thread(demand.expire, self.directory, job.key)
                    else:
                        await self.report(job, "failed", failed[0])
                        await self.finish(job, False)
                    return
                raise AdmissionDeferred(failed[0] - now)
        if self.enricher.last_work in {
            "inputs_changed",
            "admission_deferred",
            "source_cooldown",
        }:
            raise AdmissionDeferred(self.enricher.retry_after or 2)
        # Enrichment may have identified a different native season or episode.
        # Re-evaluate the exact path under the original per-job slice.
        if (
            job.episode
            and len(progress.paths)
            < self.collector.config.limits["title_requests_per_slice"]
        ):
            mapped = next_path(
                state,
                tid,
                job,
                now,
                fresh_s=self.collector.config.limits["active_interval_s"],
            )
            if mapped and mapped not in progress.paths:
                blocked = state.meta()["blocked_until"]
                if blocked > now:
                    raise AdmissionDeferred(blocked - now)
                self.collector.priority_path = mapped
                progress.paths.add(mapped)
                await self.report(job, "detail")
                return
        self.remember_change(progress)
        await self.report(job, "publication")
        if progress.generation is not None:
            progress.publishing = True
        else:
            # A concurrent export or a restart can leave no journal row to
            # observe. A clean title with releases and an acknowledged catalog
            # warrants a reread. The API still verifies IDs and filters.
            published = state.db.execute(
                """SELECT 1 FROM publication_meta
                   WHERE receipt IS NOT NULL AND published_generation>0
                     AND NOT EXISTS (SELECT 1 FROM publication_change WHERE title_id=?)
                     AND EXISTS (SELECT 1 FROM entity JOIN release USING(entity_id)
                                 WHERE title_id=?)""",
                (tid, tid),
            ).fetchone()
            if published is None:
                await self.report(job, "no_offer")
                await self.finish(job, False)
            else:
                progress.publishing = True
                await self.acknowledge(job, progress, now)

    async def run(self, events: Events) -> None:
        next_prune = 0.0
        while True:
            try:
                if time.monotonic() >= next_prune:
                    next_prune = time.monotonic() + 60
                    await asyncio.to_thread(
                        demand.prune, self.directory, int(time.time())
                    )
                busy = await self.step()
            except (OSError, sqlite3.Error, ValueError, TimeoutError) as exc:
                self.collector.priority_path = None
                events.emit(self.state.provider, "demand", type(exc).__name__, 0)
                await asyncio.sleep(2)
            else:
                await asyncio.sleep(0.1 if busy else 0.5)
