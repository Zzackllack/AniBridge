# Household self-hosting in the v3 preview

The [one-container preset](../../../docker/compose.aio.yaml) and
[split preset](../../../docker/compose.split.yaml) implement the same local
query contract. Follow the [installation guide](../../../docs/src/guide/household.md)
for credentials, first results, backups and recovery. Each preset is opt-in.
Client-only, remote catalog, private pilot and stable v2 installations retain
their existing entrypoints and storage.

## Ownership and service boundaries

- A short root bootstrap prepares empty volume roots, then drops to PUID and
  PGID. A setup lock, private atomic files and matching installation markers
  protect the five managed volumes. Only an unchanged split startup may
  validate a running installation. Settings import and topology changes need
  stopped writers. Never adopt a nonempty unmarked database.
- The API owns migrations under an exclusive API lock, client authentication,
  local corrections, Torznab, qBittorrent, jobs, downloads and STRM. It binds
  port 8000, published on host loopback. A single collector owns its ledger,
  discovery, mapping and publication. Only these two roles use the demand
  queue. No new public write endpoint exists.
- In AIO, tini reaps descendants and forwards signals. Debian Supervisor
  provides process groups, local status and bounded startup retries without
  another overlay distribution. Only the manager and its control socket need
  root. It launches three unprivileged services in two frozen Python
  environments. The API and collector trust one another under PUID. The
  loopback reader uses a distinct UID, a runtime copy of its bearer and
  configuration, and group read access to published files and lease locks.
  In split mode an internal network and separate mounts isolate the reader.
- The authenticated reader serves validated SQLite revisions. Publication
  keeps the previous revision until validation and the atomic switch succeed.
  A missing initial pointer is pending. An unreadable revision is an error.
  Process health does not certify coverage or provider availability.

## First use

A specific TVDB episode or TMDB movie goes through the existing bounded
priority search. Discovery starts from provider listings. Matching still
requires unique canonical evidence, coordinates and an observed release.
The local preparation command never grabs media. Operators can inspect
counts and retry after cooldowns. RSS and broad searches do not enqueue
unbounded work. Season preparation reports only verified results on one page.
A UI and persistent series pinning remain separate work.

The household `indexing_profile` defaults to `balanced`. Old settings missing
the key resolve to `complete`. Standalone workers without the key keep their
legacy policy. The frozen v1 generator and current generator recognize earlier
presets across stopped topology and profile changes. Reject manual edits.

All profiles use the same ledger, leases, admission and publication gates.
After four successive interactive page claims, normal scheduling gets a turn.
Lightweight discovers inventory and retains retries and prepared-page upkeep.
Balanced gives recent requests a bounded follow-up preference (32 titles,
five minutes) alongside feed, new and historical work. Complete also admits
parked descendants ahead of history and allows reconciliation to use half
the hourly budget instead of one fifth. Mapping keeps retry and refresh turns
even during first-pass collection. An interactive tick cannot spend a reserved
background turn.

The private demand queue retains at most 32 pending jobs for two minutes and
128 completions for five minutes. Per-job phases expire with their jobs.
An acknowledged generation requires a readable revision before notification.
Each API process allows three waiters, ten seconds for publication and fifteen
seconds total. Specific searches reserve the final 100 ms for cancellation and merging.
The original query still verifies its own identifiers, corrections and filters.

## Limits and acceptance

AIO shares two CPUs and 2 GiB. Split services have independent caps. The
30,000,000,000-byte managed budget allocates 18 GB to state, 9 GB to
publication, 1 GB to worker runtime and 2 GB to the remaining household
overhead. The worker admits operations against its quotas including WAL,
backups, staging, scratch and required reserve. Household overhead includes
images, rotated logs, API state and demand. Monitor that allowance separately.
Downloads and external disaster-recovery snapshots require additional space.

Use [disposable acceptance](../../agents/testing.md#household-acceptance)
to measure first correct results including initial discovery. Compare working
sets against 300 MB idle, 512 MB during normal queries, 1 GB indexing and
2 GB at publication. Generated media costs are a separate measurement.
Small fixtures cannot establish full-provider endurance or playback capacity.
