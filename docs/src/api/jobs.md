---
title: Jobs & Events
outline: false
---

# Jobs & Events

The direct download and job-event endpoints are available in legacy mode.
Query mode uses durable local jobs exposed through the
qBittorrent shim, plus optional `/api/v1/jobs/*` management endpoints. Both paths
download media locally.

## Legacy Job API

AniBridge exposes a simple job model with progress tracking and SSE.

## Operations

<ApiOperations :tags="['Jobs']" hide-branding />

## Enqueue Example

```http
POST /downloader/download
Content-Type: application/json

{
  "slug": "naruto",
  "season": 1,
  "episode": 1,
  "language": "German Dub"
}
```

Accepted fields are `link`, `slug`, `season`, `episode`, `provider`, `language`,
and `title_hint`. `provider` is a direct-host preference (default `VOE`) and
`language` defaults to `German Dub`. This endpoint bypasses search and creates a
legacy job. Use the qBittorrent shim to submit query-mode jobs.

## SSE Notes

`/jobs/{job_id}/events` emits `data: { ... }\n\n` as the job updates.

## Query Mode Jobs

Query mode is driven by the qBittorrent shim (`/api/v2/torrents/add`,
`/torrents/info`, `/sync/maindata`, and related routes). Jobs are durable local
records; progress is reported from 0 to 1 and reaches completion only after the
final file is published.

After a client moves the file into its library, the job still reports completion.
The content path and file listing become empty once the source is gone. Removing
one of several equivalent torrent hashes leaves the other hashes and their job
available. Removing the last hash cancels the job and waits for its executor to
release the files before cleanup. Adding a hash with a pending removal returns
HTTP 409 until that removal settles.

Optional local management endpoints:

- `GET /api/v1/jobs/{job_id}`
- `POST /api/v1/jobs/{job_id}/retry` with an empty JSON object and `If-Match`
- `POST /api/v1/jobs/{job_id}/cancel` with an empty JSON object and `If-Match`

These routes exist only in query mode. They require
`Authorization: Bearer <MANAGEMENT_API_TOKEN>` and return 503 when no management
token is configured. Legacy mode returns 404 because the router is absent.
See [qBittorrent Shim](/api/qbittorrent#management-api).
