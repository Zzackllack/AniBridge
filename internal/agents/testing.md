# Testing

## Frozen project checks

Run each uv project from its own directory:

```sh
(cd apps/api && uv run --python 3.14 --frozen pytest -q -rs --tb=short)
(cd packages/catalog-core && uv run --python 3.14 --frozen pytest -q)
(cd apps/catalog-worker && uv run --python 3.14 --frozen pytest -q)
(cd apps/api && uv run --frozen ruff check app tests && uv run --frozen ruff format --check app tests)
(cd apps/api && uv run --frozen pylint --fail-under=7.5 app)
actionlint
```

`apps/api/pytest.ini` enables API coverage; report its revision/platform and keep
it separate from mapping accuracy, scenario coverage and operational confidence.
Inspect skips/xfails. Mac success does not execute Linux-only resource checks.

## Suite map

- API `tests/integration/api`: health, Torznab, qBittorrent and STRM HTTP behavior.
- API `tests/unit`: config/core/DB/provider/host/script/utility behavior, including
  query caches, corrections, durable batches, progress and import handoff.
- API `tests/integration/test_real_aniworld_package.py`: installed upstream package
  contracts in subprocesses; do not replace them with import stubs.
- `scripts/catalog/query_pilot/acceptance`: offline generated-input and
  acceptance-runner regressions collected by the default API pytest run.
- Core `tests`: identity/magnet/schema/reader/transport and process supervision.
- Worker `tests`: collection/reconciliation, canonical evidence/retries,
  publication/leases/last-good, migrations/backup/rollback and query serving.
- Worker `tests/fixtures`: small reproducible metadata inputs consumed by tests;
  keep these tracked, unlike generated run receipts.

Focused safety regressions include `test_feed_failure_isolation.py`,
`test_pipeline_fatal_writer.py`, `test_storage_inventory_errors.py`, canonical
failure/identity suites, publication migration/follow-up suites and API
authentication/login-body/progress/completion cases. Frozen mapping fixtures
are regression cases; their existing label chronology is not a blind trial.

## Native CI and images

`.github/workflows/tests.yml` runs independent frozen API/core/worker jobs and
native API/worker image jobs on AMD64/ARM64. The production worker image excludes pytest/Ruff. Its `test` target adds only
the frozen dev-tools site-packages over the same installed runtime; native CI
verifies the production image separately and runs core/worker suites with that
test overlay. API images run the full behavioral suite with their
native dependencies/FFmpeg. The API worker fixture dependency is dev-only;
its native test container adds the read-only worker source to `PYTHONPATH`,
while production installs use `--no-dev`. Jobs use UID1000, 2 CPU/2 GiB, no network and
Linux-local scratch; source is mounted read-only. Create the `data/` mountpoint
before mounting its isolated tmpfs, never bind developer persistent state.

`Tests / Required Gate` always runs and rejects failed/cancelled/skipped
dependencies. Required-check enforcement is a separate GitHub policy decision.
Publishing previews is separate from tests and does not deploy anything.

The ordinary API job installs FFmpeg. `media_limit_probe.py` uses finite generated
1080p input to compare 256/320/512-MiB virtual-address caps. Supported-control
failure must exit nonzero; run diagnostics after test/artifact capture. Native
remux/probe use 320 MiB; parser/transfer limits remain 256 MiB. A short probe is
not a capacity or general-format guarantee.

## Copied-state and real-client checks

Use existing helpers under `scripts/catalog/query_pilot` before inventing new
harnesses. `audit_snapshot.py` requires marked WAL-free consistent copies for
full-ledger accounting. Replay/benchmark writers use disposable copies only.
Compare pinned snapshots, not sequential live reads. Never open active WAL state
as immutable or copy only an active main DB. Keep backups and `/state/backup`.

Writable state must enforce process-lock exclusion. The runtime rejects shared
filesystems that accept conflicting locks; use tested named-volume/Linux-local
storage instead of deleting lock files or disabling ownership checks.

The [generated acceptance runner](../../scripts/catalog/query_pilot/ACCEPTANCE.md)
uses real Sonarr/Prowlarr, generated media and the production job path. The
separate Filmo scenario uses real Radarr/Prowlarr with authenticated multipart
grabs, byte progress, embedded tracks, actual output movement and a bounded
restart window. The base Sonarr scenario retains its source file. The separate
`acceptance-numbering.yaml` scenario exercises authenticated Sonarr grabs,
swapped native numbering, explicit Move and duplicate re-add after restart.
These fixtures
do not prove real provider extraction/playback or complete E2E coverage.
Never mix acceptance volumes with developer `data/` or ordinary/VPN dev stacks.
The optional `acceptance-filmo-hls.yaml` overlay tests separate generated HLS
video/audio tracks, estimated totals during transfer and real Radarr queue
progress. The default MP4 scenario alone cannot establish that HLS progress works.

Keep generated reports/measurements under ignored `internal/local/`, with any
needed archive outside the checkout. Specifications contain current contracts
and concise findings, not dated execution histories or repeated audit matrices.
Open unverified acceptance work stays in
[the current list](../specs/020-catalog-query-api-evaluation/ISSUES.md).

The patched-certifi regression is an installed-environment security tripwire,
not a provider-behavior test. Run it in candidate images as well as local uv
environments; local success does not establish deployed package identity.

## Household acceptance

Exercise the three image roles with `scripts/ci/household_smoke.sh` and a
local tag or pulled digest. Run `scripts/acceptance/household-recovery.sh IMAGE`
on the AIO image. Both scripts create isolated Docker state. Never point
fixtures at operator volumes. A process health check can pass during initial
discovery. Require an ID-matched release to claim readiness for a client.

Run `uv run --project apps/api python scripts/household/bench.py --mode aio`
and repeat with `split` and `baseline` on a cgroup v2 Docker host. Preload
the household images selected by the Compose environment. For the comparison
build the old API and worker Dockerfiles from the same base checkout as
`anibridge-query-api:aio-baseline` and `anibridge-query-worker:aio-baseline`.
The harness checks network isolation, mounts fixture fetchers, exercises
discovery through Torznab and samples whole service cgroups. Run
`scripts/household/switch.py` with the same Python command to test stopped
switches and last-good reads. Use `scripts/catalog/query_pilot/household_restore.py`
for disposable WAL-inclusive migration and rollback checks.

For separate real-client checks tag the candidate split images locally as
`anibridge-query-api:TAG` and `anibridge-query-worker:TAG`. Run
`scripts/acceptance/household-clients.sh TAG tv` and repeat with `movie`.
Compose 2.24.4+ is required for the mount override. Only the tester gets
client configuration. These use public metadata lookups, preseeded catalogs
and generated files. They retain the uniquely named project volumes.

For cold AIO acceptance run `scripts/acceptance/household-aio-clients.sh IMAGE all`
with the local AIO image and pinned client images available. Each scenario
uses a new project and removes only its disposable volumes on exit. The
first-use case tests empty registration. TV and movie use a control release,
separate cold direct and forwarded targets queried by the test driver, one
explicit generated release selection through the warmed client target, grab,
import, cleanup and restart. A client-initiated cold release search is not
covered by this evidence; add its own cold target before claiming that path.
Only the tester reads client credentials. Sonarr and Radarr need public
metadata access. The AIO fixture network is internal. Keep test drivers,
fixtures and generated media out of the images.

For comparable paced measurements pass `--cpuset 0,1 --memory-limit 2g`
to each household benchmark. Record per-container limits, original misses,
follow-up attempts and cold and warm costs. Keep raw output local.
