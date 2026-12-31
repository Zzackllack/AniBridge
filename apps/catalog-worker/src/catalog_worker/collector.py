"""One persisted page checkpoint at a time; provider failures stay independent."""

import asyncio
import json
import math
import sqlite3
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

from catalog_core.diagnostics import reason
from catalog_core.json_codec import require
from catalog_core.providers.aniworld import EpisodeRow
from catalog_core.providers.aniworld_paths import fetch_path
from catalog_core.providers.recent import Change, Window, signal_path
from catalog_core.providers.transport import AdmissionDeferred, Session
from catalog_core.supervisor import run_child_async

from .adapters import listing_path
from .aniworld import Link, Page
from .config import Config
from .demand_paths import deferred_descendant
from .fetch_slot import FetchSlot
from .listing import Links, Traversal
from .policy import policy_for
from .signals import Signals
from .state import State
from .transactions import atomic


@dataclass(frozen=True)
class Plan:
    now: int
    listing: bool
    work: dict | None
    path: str | None
    started: float = field(default_factory=time.monotonic)
    circuit_lease: int | None = None
    signal: bool = False
    fetch_slot: FetchSlot | None = None


@dataclass(frozen=True)
class Ready:
    plan: Plan
    page: Page | None
    outcome: str = "ok"
    retry_after: int | None = None
    window: Window | None = None
    status: int | None = None
    error_class: str | None = None
    requests: int = 0
    network_s: float = 0
    parser_s: float = 0
    parser_reason: str | None = None
    child_exit: int | None = None


class Collector:
    def __init__(
        self, config: Config, state: State, fetcher=None, clock=time.time
    ) -> None:
        self.priority_path: str | None = None
        self.priority_streak = 0
        self.session = None
        if fetcher is None:
            if state.provider == "megakino":
                from catalog_core.providers.megakino_session import fetch as fetcher
            else:
                self.session = Session(
                    config.providers[state.provider],
                    config.provider_limits(state.provider)["provider_concurrency"],
                    config.headers(state.provider),
                )
                fetcher = self.session.fetch
        self.config, self.state, self.fetcher, self.clock = (
            config,
            state,
            fetcher,
            clock,
        )
        self.policy = policy_for(config.indexing_profile)

    async def before_request(
        self,
        *,
        reconciliation: bool = False,
        fetch_slot: FetchSlot | None = None,
        circuit_lease: int | None = None,
    ) -> None:
        limits = self.config.provider_limits(self.state.provider)
        attempts = 0
        while True:
            # Every iteration either reserves a request, waits for a positive
            # delay or defers. A zero delay with a lost admission race must not
            # spin forever while a producer keeps its fetch/ready slots.
            attempts += 1
            if attempts > 64:
                raise AdmissionDeferred(1)
            now = self.clock()
            blocked = self.state.meta()["blocked_until"]
            if blocked > now and blocked != circuit_lease:
                raise AdmissionDeferred(math.ceil(blocked - now))
            budget = self.state.budget_delay(
                now,
                limits["provider_requests_per_hour"],
                reconciliation=reconciliation,
                reconciliation_divisor=self.policy.reconciliation_divisor,
            )
            if budget:
                raise AdmissionDeferred(budget)
            delay = self.state.request_delay(
                now,
                self.config.provider_interval(self.state.provider),
                limits["provider_requests_per_hour"],
                reconciliation=reconciliation,
                reconciliation_divisor=self.policy.reconciliation_divisor,
            )
            if delay:
                # A redirect resumes in this transport attempt. Restarting the
                # original hop after each spacing deferral could loop forever.
                # These short waits sit outside HTTP deadlines and relinquish
                # global fetch capacity; hourly waits still checkpoint and exit.
                if fetch_slot is not None:
                    await fetch_slot.pause(delay)
                else:
                    await asyncio.sleep(delay)
                continue
            if self.state.allow_request(
                now,
                self.config.provider_interval(self.state.provider),
                limits["provider_requests_per_hour"],
                reconciliation=reconciliation,
                reconciliation_divisor=self.policy.reconciliation_divisor,
            ):
                return

    def admission_delay(self) -> float:
        limits = self.config.provider_limits(self.state.provider)
        return self.state.request_delay(
            self.clock(),
            self.config.provider_interval(self.state.provider),
            limits["provider_requests_per_hour"],
        )

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()

    def _priority_claim(self, now: int) -> dict | None:
        """Only lease existing ledger work. Leave every fifth turn to discovery."""
        if self.priority_path is None or self.priority_streak >= 4:
            return None
        with atomic(self.state.db):
            row = self.state.db.execute(
                """SELECT w.*, p.generation AS signal_generation
                   FROM work w LEFT JOIN signal_pending p USING(path)
                   WHERE w.path=? AND w.lease_until<=?
                   AND (p.due IS NULL OR p.due<=?)
                   AND NOT EXISTS (SELECT 1 FROM omissions o WHERE o.kind='title'
                                   AND o.id=w.title_id AND o.tombstoned=1)""",
                (self.priority_path, now, now),
            ).fetchone()
            if row is None or (row["due"] > now and not deferred_descendant(row, now)):
                return None
            self.state.db.execute(
                "UPDATE work SET lease_until=? WHERE path=?",
                (now + self.config.limits["title_deadline_s"], row["path"]),
            )
            if self.policy.recent_requests:
                recent = self.state.recent_titles
                recent.pop(row["title_id"], None)
                if len(recent) >= 32:
                    del recent[next(iter(recent))]
                recent[row["title_id"]] = now + 300
            # A demand claim must discover children immediately. The existing
            # targeted flag means RSS-only and would defer them for a week.
            return {**dict(row), "incremental": True, "interactive": True}

    def prepare(
        self, listing_allowed: bool = True, signal_allowed: bool = True
    ) -> Plan | None:
        """Reserve one durable page; callers serialize this SQLite boundary."""
        config, state = self.config, self.state
        now = state.clock(int(self.clock()))
        if self.admission_delay():
            return None
        meta = state.meta()
        if meta["blocked_until"] > now:
            return None
        from .storage import check

        check(config)
        priority = self._priority_claim(now)
        self.priority_streak = self.priority_streak + 1 if priority else 0
        recent = (
            priority is None
            and bool(meta["listing_checked_at"])
            and signal_allowed
            and self.policy.signal_background
            and Signals(state).reserve(
                now, config.providers[state.provider], config.limits["title_deadline_s"]
            )
        )
        listing = (
            priority is None
            and not recent
            and listing_allowed
            and meta["next_listing"] <= now
        )
        work = priority or (
            None
            if listing or recent
            else state.claim(
                now,
                config.limits["title_deadline_s"],
                incremental=True,
                reconciliation_s=config.limits["historical_interval_s"],
                active_s=config.limits["active_interval_s"],
                hourly=config.provider_limits(state.provider)[
                    "provider_requests_per_hour"
                ],
                policy=self.policy,
            )
        )
        if not listing and not recent and work is None:
            return None
        traversal = (
            Traversal(state.db, max_pages=self._listing_page_limit())
            if listing
            else None
        )
        path = (
            signal_path(state.provider)
            if recent
            else (
                traversal.next_path(listing_path(state.provider))
                if listing
                else work["path"]
            )
        )
        circuit_lease = None
        if meta["blocked_until"] and path is not None:
            # Reuse the durable cooldown deadline as a finite probe lease. A
            # sibling/restarted producer waits; only this positive page may
            # clear this exact lease, never a later observed provider block.
            circuit_lease = now + config.limits["title_deadline_s"]
            with atomic(state.db):
                state.db.execute(
                    "UPDATE worker_meta SET blocked_until=?", (circuit_lease,)
                )
        return Plan(
            now, listing, work, path, circuit_lease=circuit_lease, signal=recent
        )

    async def collect(self, plan: Plan) -> Ready:
        """Only transport/parsing runs concurrently; no observations mutate here."""
        remaining = self.config.limits["title_deadline_s"] - (
            time.monotonic() - plan.started
        )
        async with asyncio.timeout(max(0, remaining)):
            try:
                return await self._collect(plan)
            except AdmissionDeferred as exc:
                return Ready(
                    plan,
                    None,
                    "admission_deferred",
                    exc.seconds,
                    requests=exc.requests,
                    network_s=exc.duration_s,
                )

    async def _collect(self, plan: Plan) -> Ready:
        config, state = self.config, self.state
        path, listing = plan.path, plan.listing
        if path is None:
            return Ready(plan, Page(Links(state.db), (), 0, None))
        starts = 0

        async def before_request() -> None:
            nonlocal starts
            require(
                starts < config.limits["title_requests_per_slice"],
                "title_request_limit",
            )
            await self.before_request(
                fetch_slot=plan.fetch_slot,
                circuit_lease=plan.circuit_lease,
                reconciliation=bool(
                    plan.work
                    and plan.work.get("incremental")
                    and not plan.work.get("interactive")
                    and not plan.work.get("targeted")
                    and not plan.work.get("batch_bootstrap")
                    and plan.work["checked_at"] is not None
                ),
            )
            starts += 1

        target = urlsplit(fetch_path(path) if state.provider == "aniworld.to" else path)
        options = {"query": dict(parse_qsl(target.query))} if target.query else {}
        result = await self.fetcher(
            config.providers[state.provider],
            target.path,
            **options,
            body_bytes=config.limits["body_bytes"],
            deadline=config.limits["request_deadline_s"],
            before_request=before_request,
        )
        if result.outcome != "ok":
            return Ready(
                plan,
                None,
                result.outcome,
                result.retry_after,
                status=result.status,
                error_class=result.error_class,
                requests=result.requests,
                network_s=result.duration_s,
            )
        parser_started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(
                dir=config.state_dir, prefix="parse-"
            ) as directory:
                source, destination = (
                    Path(directory) / "body",
                    Path(directory) / "records",
                )
                source.write_bytes(result.body)
                await run_child_async(
                    "catalog_worker.parse_child",
                    [
                        str(source),
                        str(destination),
                        "signal" if plan.signal else "listing" if listing else "detail",
                        path,
                        state.provider,
                        config.providers[state.provider],
                        json.dumps(config.sitemap_origins.get(state.provider, [])),
                    ],
                    config.limits["request_deadline_s"],
                )
                # The child's RLIMIT_FSIZE is only a 64-MiB backstop. Bound the
                # in-process JSON load first so a parser flood cannot exhaust the
                # worker's own 512-MiB budget.
                require(
                    destination.stat().st_size <= config.limits["body_bytes"] * 2,
                    "child_records_too_large",
                )
                data = json.loads(destination.read_bytes())
                if plan.signal:
                    return Ready(
                        plan,
                        None,
                        window=Window(
                            tuple(Change(**entry) for entry in data["entries"]),
                            data["unknown_languages"],
                            data["pagination"],
                        ),
                        status=result.status,
                        requests=result.requests,
                        network_s=result.duration_s,
                        parser_s=time.monotonic() - parser_started,
                    )
                page = Page(
                    links=tuple(
                        Link(link["path"], link["name"], tuple(link["aliases"]))
                        for link in data["links"]
                    ),
                    languages=tuple(data["languages"]),
                    unknown_languages=data["unknown_languages"],
                    title=data["title"],
                    next_pages=tuple(data["next_pages"]),
                    year=data["year"],
                    explicit_imdb=data["explicit_imdb"],
                    aliases=tuple(data["aliases"]),
                    episode_title=data["episode_title"],
                    episode_aliases=tuple(data.get("episode_aliases", [])),
                    episodes=tuple(
                        EpisodeRow(**row) for row in data.get("episodes", [])
                    ),
                    availability=data.get("availability", "available"),
                    offers=tuple(data.get("offers", [])),
                )
        except (ValueError, UnicodeError, TimeoutError) as exc:
            return Ready(
                plan,
                None,
                "unexpected_structure",
                error_class=type(exc).__name__,
                parser_reason=getattr(exc, "reason", reason(exc)),
                child_exit=getattr(exc, "exit_code", None),
                status=result.status,
                requests=result.requests,
                network_s=result.duration_s,
                parser_s=time.monotonic() - parser_started,
            )
        return Ready(
            plan,
            page,
            status=result.status,
            requests=result.requests,
            network_s=result.duration_s,
            parser_s=time.monotonic() - parser_started,
        )

    def apply(self, ready: Ready) -> None:
        """Count queue and writer time in the page slice's cumulative deadline."""
        with atomic(self.state.db):
            self.state.db.execute(
                "UPDATE collection_stats SET started_at=CASE WHEN started_at=0 THEN ? ELSE started_at END,"
                "requests=requests+?,pages=pages+?,batch_rows=batch_rows+?,network_ms=network_ms+?,parser_ms=parser_ms+?,"
                "failures=failures+?,admission_deferrals=admission_deferrals+?",
                (
                    ready.plan.now,
                    ready.requests,
                    int(ready.outcome == "ok"),
                    len(ready.page.episodes) if ready.page else 0,
                    int(ready.network_s * 1000),
                    int(ready.parser_s * 1000),
                    int(
                        ready.outcome
                        not in (
                            "ok",
                            "admission_deferred",
                            "local_deadline",
                            "local_resource",
                        )
                    ),
                    int(ready.outcome == "admission_deferred"),
                ),
            )
        deadline = ready.plan.started + self.config.limits["title_deadline_s"]
        if ready.outcome != "ok":
            self._apply(ready)
            return
        if time.monotonic() >= deadline:
            self._apply(Ready(ready.plan, None, "local_deadline"))
            return
        self.state.db.set_progress_handler(lambda: time.monotonic() >= deadline, 1000)
        try:
            require(time.monotonic() < deadline, "title_deadline")
            self._apply(ready)
        except ValueError as exc:
            # Recovery writes have their own bounded SQLite lock timeout. The
            # expired page budget must not interrupt their failure checkpoint.
            self.state.db.set_progress_handler(None, 0)
            if str(exc) == "title_deadline":
                # Queue/writer slowness: release the lease and retry without
                # charging a payload failure to this page.
                self.state.defer(ready.plan, int(self.clock()), 1)
                return
            if ready.plan.signal:
                # Admission overflow rolls back the observation and then exposes
                # the gap. Keep the old window, and retry after consumers drain.
                Signals(self.state).failed(ready.plan.now, 900)
            else:
                # A deterministic payload rejection (for example a duplicated
                # source variant) rolled back inside atomic(). Without a durable
                # failure receipt the same page was re-fetched and re-failed
                # forever on every lease expiry, burning the provider budget.
                failed_at = math.ceil(self.clock())
                with atomic(self.state.db):
                    self.state.failure(
                        ready.plan.work,
                        "unexpected_structure",
                        failed_at,
                        parser_reason="structure_changed",
                        schedule_listing=ready.plan.listing,
                    )
            raise
        except sqlite3.OperationalError as exc:
            self.state.db.set_progress_handler(None, 0)
            if (
                getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_INTERRUPT
                or time.monotonic() < deadline
            ):
                raise
            # Release the work reservation after the interrupted write rolls
            # back. The local timeout should not count as a provider failure.
            self.state.defer(ready.plan, int(self.clock()), 1)
        finally:
            self.state.db.set_progress_handler(None, 0)

    def _apply(self, ready: Ready) -> None:
        """One checkpoint transaction admits a complete observation or failure."""
        if ready.outcome in ("admission_deferred", "local_deadline", "local_resource"):
            self.state.defer(ready.plan, int(self.clock()), ready.retry_after or 1)
            return
        if ready.outcome != "ok":
            # Retry work and its signal checkpoint have the same transaction
            # boundary as a positive observation. Feed failure must not defer
            # independent inventory reconciliation.
            with atomic(self.state.db):
                # Parsing/network/queue waits must not consume Retry-After.
                failed_at = math.ceil(self.clock())
                if (
                    ready.plan.listing
                    and ready.outcome == "not_found"
                    and ready.plan.path != listing_path(self.state.provider)
                ):
                    # The root can advertise a different set of continuations.
                    # A vanished leaf cannot complete the old traversal.
                    Traversal(self.state.db).clear()
                self.state.failure(
                    ready.plan.work,
                    ready.outcome,
                    failed_at,
                    ready.retry_after,
                    status=ready.status,
                    parser_reason=ready.parser_reason,
                    schedule_listing=ready.plan.listing,
                )
                if ready.plan.signal:
                    Signals(self.state).failed(failed_at, 900)
                elif ready.plan.work:
                    Signals(self.state).settle(
                        ready.plan.work, failed_at, success=False
                    )
            return
        with atomic(self.state.db):
            if ready.plan.path is not None:
                self.state.success()
            if ready.plan.circuit_lease is not None:
                self.state.db.execute(
                    "UPDATE worker_meta SET blocked_until=0,block_count=0 WHERE blocked_until=?",
                    (ready.plan.circuit_lease,),
                )
            if ready.plan.signal:
                Signals(self.state).accept(
                    ready.window,
                    ready.plan.now,
                    self.config.limits["signal_interval_s"],
                )
            else:
                self._admit(ready)
                if ready.plan.work:
                    Signals(self.state).settle(
                        ready.plan.work, ready.plan.now, success=True
                    )

    def _admit(self, ready: Ready) -> None:
        config, state = self.config, self.state
        plan, page = ready.plan, ready.page
        listing, work, now, path = plan.listing, plan.work, plan.now, plan.path
        if listing:
            traversal = Traversal(state.db, max_pages=self._listing_page_limit())
            if path is None:
                state.listing(
                    page,
                    now,
                    config.limits["listing_interval_s"],
                    accepted=traversal.clear,
                )
                return
            try:
                complete = traversal.add(path, page, config.limits["writer_batch_size"])
            except ValueError:
                with atomic(state.db):
                    traversal.clear()
                state.failure(None, "unexpected_structure", now)
                return
            # Positive pages can be useful before the enumeration is finished.
            # Only a complete traversal supplies disappearance evidence.
            with atomic(state.db):
                for link in page.links:
                    state.discover(link, now)
                state.db.execute("UPDATE worker_meta SET dirty=1")
            if complete:
                state.listing(
                    Page(Links(state.db), (), 0, None),
                    now,
                    config.limits["listing_interval_s"],
                    accepted=traversal.clear,
                )
        else:
            state.detail(
                work,
                page,
                now,
                config.limits["active_interval_s"],
                config.limits["historical_interval_s"],
            )

    def _listing_page_limit(self) -> int:
        """Filmo uses a larger but still finite checkpointed page budget."""
        return 1000 if self.state.provider == "filmo.to" else 100

    async def tick(self) -> bool:
        """Single-page compatibility entry point for operator/fixture procedures."""
        plan = self.prepare()
        if plan is None:
            return False
        self.apply(await self.collect(plan))
        return True
