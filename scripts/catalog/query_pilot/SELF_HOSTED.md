# Search-driven indexing on a single Linux host

For a new pull-only installation, use the [v3 household guide](../../../docs/src/guide/household.md). This source-based setup remains available for existing operators.

Use this optional setup for a private household catalog. Sonarr and Radarr
send Torznab searches to AniBridge. They keep their API keys and library
access. The existing worker collects provider data and checks canonical
mappings. AniBridge reads published releases from the metadata service.
The queue adds no public endpoint.

## Start a new installation

Use a clean checkout, Docker Compose and uv. Check the provider origins,
free disk space, subnet and ports first. This example starts real collection.
For existing state follow [the update procedure](WORKER_UPDATES.md). Never
run two collectors against one state directory.

From the repository root, create a new, empty configuration directory outside
Git. The example enables AniWorld and Serienstream. For Filmo movies also
pass `--filmo-origin https://filmo.to --movie-metadata radarr` to the helper
and export `PILOT_CATALOG_SITES=aniworld.to,s.to,filmo.to` before Compose.
That selects the keyless Radarr metadata service. See [SERVER.md](SERVER.md)
for additional providers and the alternative TMDb credential.

```sh
export PILOT_COMMIT=$(git rev-parse HEAD)
export PILOT_CONFIG_DIR="$HOME/anibridge-self-hosted-config"
export COMPOSE_PROJECT_NAME=anibridge-self-hosted
export COMPOSE_FILE=scripts/catalog/query_pilot/server.yaml:scripts/catalog/query_pilot/self-hosted.yaml
uv run --project apps/api --frozen python scripts/catalog/query_pilot/prepare_server.py \
  "$PILOT_CONFIG_DIR" --metadata-origin https://metadata.invalid
docker compose config --quiet
docker compose build
docker compose up -d collector metadata api
```

The placeholder origin is used only in the unused standalone `client.env`.
The API connects to `http://metadata:8080` on the private Compose network with
a mounted bearer token. The initialization service installs the private files
before startup. If you change worker origins, providers or source ID, keep the
matching `PILOT_*` values in [the overlay](self-hosted.yaml) in sync.

## Connect the first indexer

The API listens on host loopback port 18000. Use the Torznab URL
`http://127.0.0.1:18000/torznab` and API path `/api` for a client running
directly on that host. Container loopback points back to the client itself.
Use a trusted private network or authenticated HTTPS ingress for other
clients. Keep the metadata port (host loopback 18080) private.

**Sonarr can reject an empty feed during setup.** Wait for one real release in
an enabled category, then test the indexer again. You can ask for a known
episode before connecting Sonarr. Set TVDB_ID to a series ID on your enabled
providers and adjust the season and episode as needed.

```sh
curl --get http://127.0.0.1:18000/torznab/api \
  --data-urlencode t=tvsearch --data-urlencode "tvdbid=$TVDB_ID" \
  --data-urlencode season=1 --data-urlencode ep=1
```

Check for an RSS item. A title alone cannot be grabbed. Discovery must first
find the title and the worker needs enough evidence for the requested ID,
numbering and language. Inspect `docker compose logs --tail 50 collector metadata`
if the feed stays empty or unavailable. The example uses its own downloads
volume. Configure a shared download location with your importing client
before enabling downloads.

## What a miss does

- A usable hit returns immediately. Only specific first-page TV or movie
  misses can request work. RSS, broad searches and later pages never do.
- The API allows three waiting searches per process, up to 10 seconds from
  search start for publication and 15 seconds overall for catalog search.
  This includes the initial read. Set client and proxy timeouts above that
  budget. Waits can finish earlier on ambiguity, cooldown or saturation.
- The worker promotes a bounded set of known pages, under existing provider
  and metadata limits. A title hint can schedule work. Only accepted mappings
  and observed releases can satisfy an ID search. A season may be incomplete.
- Each completed provider can prompt a fresh read. If the search finishes
  first, try again later. Work can outlive the caller. There is no callback,
  automatic grab or guaranteed client retry. A failed read can still return
  unavailable. An empty response cannot establish permanent absence.
- A short retry keeps its place in the queue while other ready work proceeds.
  If a failed ID lookup cannot retry within the job lifetime, the queue frees
  the slot without caching a miss. The worker keeps the original retry deadline.
  Repeating the search cannot force an early mapping retry.

## State and limits

Leave `CATALOG_DEMAND_DIR` unset for remote catalogs and ordinary installations.
For local scheduling, mount the same dedicated writable local volume at an
existing absolute path in the API and collector daemon. The overlay uses
`/demand` (UID/GID 1000, mode 0700). Do not use a network share. Protect this
volume like search history. SQLite stores normalized titles, IDs and coordinates,
up to 32 pending jobs and 128 completed records. Pending work expires after
120 seconds. Completed requests have a five-minute cooldown while retained.
Expiry limits scheduling and does not guarantee deletion at that instant.

The metadata process uses the published catalog volume with write access for
leases. It has no queue or worker state. The API has neither catalog volume.
Worker state, published revisions, API data and downloads survive restarts.
Preserve them during upgrades. Never run `down -v` on retained state.
The collector, API and metadata memory limits are 2 GiB, 1 GiB and 512 MiB
respectively. These are caps, not measured requirements.
