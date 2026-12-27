# API Contracts

## Base URLs

- Local default: `http://localhost:8000`
- Docker mapping configured via `docker/compose.yaml` (port 8000)

## Health Endpoint (`/health`)

- Method: GET
- Response: JSON with `status`, `database`, `scheduler`, `download_dir`, `version`, `runtime`

## Torznab Namespace (`/torznab/api`)

- Supports `t=caps`, `t=search`, `t=tvsearch`, `t=movie`, `t=movie-search`.
- Returns XML responses conforming to Torznab spec.
- Accepts `apikey` when configured (`INDEXER_API_KEY`).
- `tvsearch` accepts `tvdbid`, `tmdbid` and `imdbid`. Only legacy mode accepts
  `rid` and `tvmazeid`. Query mode checks local episode corrections against
  published assignments on the same catalog revision before filtering.
- `tvsearch` supports both episode mode (`season` + `ep`) and season mode
  (`season` without `ep`, or `ep<=0`) with per-episode item emission.
- Season mode defaults to fast execution (`TORZNAB_SEASON_SEARCH_MODE=fast`)
  to avoid live per-episode quality probes and reduce Sonarr timeouts.
- Legacy mode uses `title_resolver` and `EpisodeAvailability` cache for slug matching.
- For AniWorld specials/extras, applies metadata-backed alias/source
  mapping so Sonarr numbering can differ from AniWorld season-zero
  ordering. Stored film anchors retain `/filme/film-N`.

Provider outages preserve usable sibling search rows. When
`X-AniBridge-Catalog-Partial=true` is present, `total` counts only successful
providers and is a lower bound for the complete provider set. Clients that ignore
these diagnostics can stop paging early; search does not turn one unavailable
provider into an outage of every provider.

## qBittorrent Shim (`/api/v2/*`)

- `/auth/login` issues a signed `SID` scoped to the mounted `/api/v2` path
  when credentials are configured. Signed mode ignores a leftover root-scoped
  `SID=anibridge` from compatibility mode.
- Categories: `/torrents/categories` returns configured categories (default `AniBridge`).
- Torrents: `/torrents/add`, `/torrents/delete`, `/torrents/info` mimic qBittorrent responses.
- Sync: `/sync/maindata` exposes job states for Sonarr integration.
- Transfer: `/transfer/info`, `/transfer/speedLimitsMode`, etc., return safe defaults.
- Deletion endpoint optionally removes files when `DELETE_FILES_ON_TORRENT_DELETE` is true.
- Query-mode transfer percentages use exact totals or labelled yt-dlp estimates
  (`anibridge_size_estimated`). Unknown future-track sizes stay unknown. Transfer
  completion remains gated on verified publication, with the final file size.
- Verified publication stays completed after import moves or TTL cleanup.
  Missing source files clear `content_path` and set `anibridge_output_missing=true`
  without changing the completed qBittorrent state to `missingFiles`. Availability
  is separate from transfer success and does not prove a client imported the file.
  The same applies to historical `missing_output` failures written by old recovery
  code; reads leave the ledger and timestamps untouched. Genuine transfer failures
  still report `error`; repeating a transfer requires explicit retry/removal.
  Legacy sync uses the shared info projection.

## Legacy Downloader (`/downloader/download`)

- Legacy mode mounts direct download and `/jobs/*` endpoints for the thread-pool scheduler.
- Query mode uses durable job routes through qBittorrent and optional authenticated management.
- Query-mode alias deletion is durable. Last-alias removal waits for the executor,
  and admission returns HTTP 409 while a removal for that hash remains pending.
- Importing via Move preserves completion and clears the content path when the
  source file disappears.

## Response Models

- Many endpoints return `PlainTextResponse` (`Ok.`) to mirror qBittorrent semantics.
- JSON responses use Pydantic models or inline dictionaries defined per module.

## Error Handling

- Exceptions logged via Loguru.
- API returns structured errors aligned with qBittorrent/Torznab expectations.
- `apps/api/app/api/qbittorrent/common.py` provides shared error helpers.
