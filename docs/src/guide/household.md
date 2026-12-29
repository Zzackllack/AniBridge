---
title: Self-host the v3 preview
outline: deep
---

# Self-host the v3 preview

Use a fresh directory on one Linux Docker host with Compose v2, local storage
and either amd64 or arm64. Stable `latest` remains v2. Keep any v2 installation
and its data separate. For a remote catalog, use [query configuration](/guide/catalog-query)
instead. These presets deliberately enable the local collector and priority queue.

## Choose a package

The AIO image runs the API, private reader and collector together. The split
example gives them separate resource limits and mounts. Both use the same
project name and state layout. Choose **one**. There is no Python setup,
maintainer-hosted catalog, Sonarr/Radarr key or media library mount.

For the published v3 channel, download one file into an empty directory.
Before a change lands on `v3`, replace `v3` in the download URL with its full
tested commit and put `ANIBRIDGE_TAG=sha-<that same commit>` in `.env`.
The corresponding package must have finished publishing. Use the reviewed
manifest digests below for a reproducible installation.

### One container

```sh
curl -fL https://raw.githubusercontent.com/Zzackllack/AniBridge/v3/docker/compose.aio.yaml -o compose.yaml
docker compose pull
docker compose up -d
docker compose exec anibridge python -m household.status
```

### Separate containers

```sh
curl -fL https://raw.githubusercontent.com/Zzackllack/AniBridge/v3/docker/compose.split.yaml -o compose.yaml
docker compose pull
docker compose up -d
docker compose exec api python -m household.status
docker compose exec collector python -m catalog_worker.cli --config /config/worker.json --status
```

The one-shot initializer should exit successfully. The worker image supplies it,
the collector and the reader. The reader has an internal network and writable
publication leases. Only the API and collector mount the priority queue.
Do not expose port 8080. The API listens at [localhost:8000](http://127.0.0.1:8000/health).
The health path reports the API process. No setup UI is required.

## Paths and preferences

Before starting, set values in `.env` next to `compose.yaml` if these defaults
do not fit. Select a dedicated writable downloads directory, never a library.
For bind mounts, create the directory as the intended owner first. Use the same
numeric identity and `/downloads` path in the importing client.

```dotenv
PUID=1000
PGID=1000
TZ=Europe/Berlin
ANIBRIDGE_DOWNLOADS=./downloads
```

Keep config, API state, collector ledger, published revisions and demand on
local Docker volumes. NFS, SMB and some Docker Desktop bind mounts cannot
exclude a second SQLite writer reliably. The queue retains normalized searches.
Protect these volumes and backups like private credentials. Changing the
project name or Docker context selects different storage.

### Change the preset

First startup creates `/config/settings.json`. Its complete default is shown below.
Edit this file only. The initializer derives `worker.json` from it. Leave internal
credentials and installation markers alone.

```json
{
  "providers": ["aniworld.to", "s.to", "filmo.to"],
  "languages": ["de-dub", "en-dub", "de-sub", "en-sub"],
  "streaming": "no",
  "secure_cookies": false
}
```

Remove providers you do not use or add `megakino`. Languages narrow the
provider defaults for TV and megakino. Filmo uses the audio tracks reported
by each offer. Use `both` for downloads and STRM or `only` for STRM alone.
Direct STRM links need access to the video host from the player. Set
`secure_cookies` to true behind HTTPS. Plain HTTP clients cannot send secure
cookies. Timezone and ownership belong in the Compose environment.

For split, substitute `api` in the export command and `initialize` in
the import command. Stop writers before applying settings.

```sh
docker compose exec -T anibridge cat /config/settings.json > settings.json
# Edit settings.json in a text editor.
docker compose down
docker compose run --rm --no-deps -T --entrypoint python anibridge -m household.configure apply < settings.json
docker compose up -d
```

## Prepare a first release

Run one command with a title available on the selected sites. These examples
use real identifiers. Availability, numbering, language and provider access vary.
For split, substitute `api` for `anibridge`.

```sh
docker compose exec anibridge python -m household.prepare episode 81189 1 1
docker compose exec anibridge python -m household.prepare movie 10331
```

An episode uses TVDB ID, season and episode. A movie uses TMDB ID.
Only a verified ID and, for TV, matching coordinates
can produce success. Preparation issues a bounded local Torznab search. It
does not grab media. Initial listing discovery, detail checks, mapping and
validated publication take time. Exit 2 means no verified match yet. Check
status, allow at least a minute, then retry. Priority work can outlive the
10-second wait. Pending requests expire after two minutes and completed work
can cool down for five minutes. Repeated searches cannot bypass provider limits.
Broad queries and RSS never initiate a crawl.

The collector needs outbound HTTPS to enabled catalog sites, Skyhook for TV
metadata and Radarr's public metadata service for movies. This is separate
from your own Radarr server. Downloads and streaming also need the selected
video hosts. Provider challenges, outages and ambiguous IDs can leave an
item unavailable even with a healthy container.

## Connect clients

The preset generates separate indexer and qBittorrent credentials once.
Display only the client fields on a trusted interactive terminal. Keep them
in your password manager. Use `api` for split.

```sh
docker compose exec anibridge python -m household.configure clients
```

Sonarr can reject an empty category feed. First confirm at least one real
release in the category. For local clients use Torznab URL
`http://127.0.0.1:8000/torznab`, API path `/api`, TV categories 5000/5070
and movie category 2000. Allow more than 15 seconds per search. The
qBittorrent-compatible download client uses the same host and port.
Configure the shared downloads mount before the first grab. Leave your
library mounted only in the importing client.

Loopback inside a client container refers to that container. For LAN use,
keep the host binding on loopback and put a trusted HTTPS reverse proxy with
authentication and a client network allowlist in front. Restrict its routes to
the required clients. Do not send query strings or cookies to access logs.
Never forward the metadata or supervisor socket. Do not publish this preview
directly to the Internet.

## Upgrade, switch modes or restore

1. Stop new grabs, finish imports and record outstanding job hashes. Record
   the Compose file, project name, settings, host paths and all old image
   digests. Check free space for the whole backup and migration scratch.
2. Run `docker compose down` with the **old** file and project. Never add
   `-v`. Confirm no other container or host process writes these volumes.
3. Take a consistent offline snapshot of all five volumes and downloads at
   the same point. Include database, WAL, SHM, locks, leases, queue, secrets,
   permissions and rollback copies. Verify a restore to new isolated volumes
   before proceeding. Keep every earlier backup.
4. Save the new Compose file alongside the old one. Keep the same project,
   paths, PUID and PGID. To switch between these two presets, stop the old
   project first, then replace the Compose file. Do not point the preset at
   an existing pilot, remote, legacy or hand-built installation. Those need
   a separate state and identity migration.
5. Pin the AIO manifest or **both** split manifests from one tested source
   revision in `.env`. Pull, start, inspect status and logs, repeat the known
   ID search and reconcile jobs and imports before resuming automation.

```dotenv
ANIBRIDGE_AIO_IMAGE=ghcr.io/zzackllack/anibridge-aio-preview@sha256:<index>
ANIBRIDGE_API_IMAGE=ghcr.io/zzackllack/anibridge-api-preview@sha256:<index>
ANIBRIDGE_WORKER_IMAGE=ghcr.io/zzackllack/anibridge-catalog-worker-preview@sha256:<index>
```

Use the multi-platform index digest shown by
`docker buildx imagetools inspect IMAGE:sha-COMMIT`. A tag can move.
On failure, stop the candidate, keep its state for diagnosis, restore the
complete pre-upgrade snapshot to separate volumes and select the old file
and digests. Confirm that the old reader opens the restored revision and
check the queue, client history and media before allowing another grab.
Running an older binary against migrated databases can lose jobs.

## Troubleshooting

- **Starting or failed** — check `docker compose ps -a` and
  `docker compose logs --tail 80`. In AIO use
  `docker compose exec anibridge supervisorctl status`. Fix permissions, free
  space or schema problems before recreating a service. Never delete locks
  or reset the ledger to get past a safety check.
- **Indexing or degraded** — compare discovery and mapping counts with
  readable releases. Wait for cooldowns and check DNS, outbound access and
  provider parser errors. A failed publication keeps the last validated
  revision. A readable old revision can be stale.
- **Pull denied** — check the package and commit, then confirm registry
  visibility. Only the owner can make a private package public. For private
  previews use Docker's credential store with read-only package access.
- **Storage pressure** — reserve space for WAL, staging, validation, backups,
  logs and image layers. Downloads, media processing and external snapshots
  require separate capacity. Stop writers and add capacity before upgrading.

### Storage planning and access

The managed budget is 30 decimal GB. The worker checks 18 GB of state and
9 GB of published data, including migration copies, staging and scratch.
It reserves 1 GB for runtime. Keep the remaining 2 GB for image layers,
rotated logs, configuration, API jobs and the queue. Monitor these with
`docker system df -v` and your host's disk alerts. The worker cannot enforce
a host-wide Docker quota. Keep at least 2 GB free on each mount at startup.
Allocate downloads and offline snapshots separately.

In AIO the API and collector share the configured identity. The private
reader uses a separate UID with group read access to the catalog. Keep
`/read` at mode 0750 and the other private volume roots at 0700. Use split
mode for separate API and collector mounts. AIO's Supervisor control socket
is root-only and is never published.
