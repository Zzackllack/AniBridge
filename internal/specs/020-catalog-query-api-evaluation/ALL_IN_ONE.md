# All-in-one self-hosting proposal

Prototype a single Docker container for households after the query API
integration. The [single-host Compose stack](../../../scripts/catalog/query_pilot/SELF_HOSTED.md)
is the implementation available today. It runs separate services. There is
no AIO image or setup wizard yet.

## Installation experience

The goal is one image, one application port and one update for a household
or NAS. An operator chooses persistent paths and file ownership. The UI
guides them through provider, language, download and streaming preferences.
They need no separate database server, maintainer-run catalog, Sonarr/Radarr
credentials, or library access for indexing. Provider and canonical metadata
requests still need outbound connectivity.

Illustrative interface only. The image reference, mounts and settings are
design inputs for the prototype.

```yaml
services:
  anibridge:
    image: ${ANIBRIDGE_AIO_IMAGE:?Select a tested AIO image}
    ports:
      - "127.0.0.1:8000:8000"
    volumes:
      - ./config:/config
      - ./data:/data
      - ./downloads:/downloads
    environment:
      PUID: "1000"
      PGID: "1000"
      TZ: Europe/Berlin
    restart: unless-stopped
```

Loopback is the starting point for local use. Document authenticated LAN
access and shared download paths for other containers and machines.

## Packaging and ownership

```text
Browser, Sonarr, Radarr, Prowlarr
              |
       AniBridge API + UI                 one exposed application port
          |            |
   metadata reads   private priority queue
          |            |
    metadata API     collector + canonical matching
          |            |
          +-- validated read catalogs <-- private SQLite ledgers
```

Keep the existing three processes and their contracts. Evaluate a small
supervisor such as s6-overlay for startup ordering, bounded restarts, signal
forwarding, child reaping and graceful shutdown. Initialize permissions,
migrations and internal credentials once. Reuse those credentials across
restarts. Limit the reader to published catalogs and lease files, protect
collector state and keep job, playback and download operations in AniBridge.
Verify process permissions inside the shared container. Bind the metadata
service internally and keep the priority queue private.

Continue supporting separate containers for operators who want independent
resource limits, failure isolation, upgrade schedules or a shared remote
catalog. Remote clients use the read API. Local priority scheduling still
requires an explicitly shared local queue. Avoid a second implementation
of matching, publication or download handling.

## First run and indexing

1. Initialize durable state and check permissions, locks, storage and migration
   status. Preserve existing operator choices on upgrades.
2. Select providers, languages, media paths and an indexing profile.
3. Discover titles first. Show title discovery, verified mapping, season
   coverage and observed language availability separately. Show a useful
   next action for a pending or ambiguous result.
4. Offer to prepare a real movie or episode before connecting an indexer.
   Sonarr can reject an empty category feed. Show the client connection
   settings once a matching release is available.
5. Prioritize specific searches and manual preparation. Continue work within
   provider limits if a request ends early. Explain when to search again.

| Proposed profile | Background work |
| --- | --- |
| Lightweight | Discover titles and prepare requested content. Keep required retries and freshness checks. |
| Balanced (proposed default) | Favor requested and recent content while gradually filling gaps and checking older titles. |
| Complete | Work toward full coverage under the same budgets, with room for interactive requests. |

Allow users to prepare a movie, season or series, keep it updated, refresh
availability and review mappings. Preparation persists metadata only.
Keep alphabetical browsing independent of worker priority. Show queue
progress and failures without requiring a full crawl before first use.

## Decision criteria

A single container simplifies setup but shares the resource limit and restart
boundary across all three processes. Compare it with the same workload in
the existing Compose stack. Its collector, API and reader have separate caps
of 2 GiB, 1 GiB and 512 MiB. Those limits do not establish actual consumption.

| Proposed measurement | Initial target to test |
| --- | --- |
| Total idle memory | Under 300 MB |
| Normal operation | Under 512 MB |
| Active indexing | Under 1 GB |
| Peak catalog publication | Under 2 GB |
| CPU allocation | 1–2 cores |
| Working catalog at comparable coverage | Under 5 GB |
| Managed catalog storage | Preserve the 30,000,000,000-byte cap, including backups, staging, scratch, logs and reserve |

The figures are prototype goals. Measure the entire container, including
children, under the same CPU and memory constraints. Report media storage
and media-processing peaks separately. Packaging alone does not save RAM.

- [ ] Compare cold install through first usable search, warm queries, update
      and rollback on representative small hosts and NAS storage.
- [ ] Overlap publication with searches, downloads and playback. Measure
      latency, peak memory, disk use, and progress during resource pressure.
- [ ] Stop each process and then the whole container. Verify last-good reads,
      recovery of accepted jobs, preservation of queue state and no duplicate
      collectors, migrations or imports.
- [ ] Test persistence, file ownership, secret isolation and upgrade from the
      separate stack on a copy. Preserve the previous state for rollback.
- [ ] Choose the default installation only after comparing both packages.
      If AIO cannot isolate costly work reliably, keep Compose as the default
      and automate its setup. Reconcile this decision with the separate
      [public service proposal](PUBLIC_SERVICE.md) before changing any defaults.
