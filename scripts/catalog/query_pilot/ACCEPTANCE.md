# Generated-media Sonarr acceptance

Run real Sonarr/Prowlarr and the production AniBridge job path on an isolated
Docker project with generated media. The test-only input hook supplies provider,
player and media responses; it must never enter normal images/installations.
This proves the generated workflow, not provider extraction/import/playback,
whole-catalog accuracy or sustained capacity.

## Run

Use the existing overlays from repository root, after disk admission. Never
combine them with developer `data/`, a VPN dev stack or retained live volumes.
The fixture generates a bounded video/audio test pattern; Sonarr can fetch its
fixed external metadata/artwork, so that dependency must be available.

```sh
export PILOT_COMMIT=$(git rev-parse HEAD)
export COMPOSE_FILE=scripts/catalog/query_pilot/compose.yaml:scripts/catalog/query_pilot/clients.yaml:scripts/catalog/query_pilot/acceptance.yaml
docker compose -p anibridge-query-acceptance config --quiet
docker compose -p anibridge-query-acceptance build
docker compose -p anibridge-query-acceptance up -d catalog api sonarr prowlarr
timeout 12m docker compose -p anibridge-query-acceptance exec -T --user 1000 api \
  python /pilot/acceptance/run.py
docker compose -p anibridge-query-acceptance exec -T api \
  cat /data/acceptance-result.json
```

The runner exercises query → Torznab → Sonarr grab → durable production job →
resolution/download/remux/probe → verified output → Sonarr library import.
No helper may fabricate completion, copy the expected result into the library,
weaken identity checks or acquire real provider media to rescue a failed test.

Required assertions include initially empty queues/library, real client tests,
one intended grab/attempt, intermediate byte progress in both AniBridge and
Sonarr, verified video/audio output, and imported library bytes matching the
published file. A complete streamed response is required; HTTP 200 headers alone
do not establish success. Failed/blocked jobs or failed imports fail the run.

## Restart and second provider

After a passing run, restart only this disposable API and check the completed
job, one attempt, library digest and availability over the runner's finite window:

```sh
docker compose -p anibridge-query-acceptance restart api
docker compose -p anibridge-query-acceptance exec -T --user 1000 api \
  python /pilot/acceptance/run.py --verify-restart
```

For Serienstream, append `scripts/catalog/query_pilot/acceptance-sto.yaml` to
`COMPOSE_FILE` and use the separate `anibridge-query-sto-acceptance` project.
Run the same build/start/acceptance/result/restart checks with that project name.
Keep provider results separate; one passing fixture is not whole-provider proof.

## Retention and limits

Retain results privately under ignored `internal/local/` or an external archive.
Stop the disposable project even after failure:

```sh
docker compose -p anibridge-query-acceptance down
```

Only after retiring that project's needed results, use its same project and
overlays with `down -v --remove-orphans`. Never remove unrelated retained volumes.
The library and downloads are separate volumes; container/client resource limits
come from the reviewed overlays. Do not point them at a real media library.

## Authenticated Sonarr numbering and Move

Use a fresh AniWorld project. The seed exchanges the first two episode
assignments. The runner checks both magnets, rejects an unauthenticated queue
read and verifies that Sonarr's S01E01 grab resolves native episode 2. Only the
English player leads to the generated media. Automatic completed-download
handling is off for this scenario. An explicit `DownloadedEpisodesScan` with
`importMode=Move` must remove the source and preserve the receipt digest.

```sh
export PILOT_COMMIT=$(git rev-parse HEAD)
pilot=scripts/catalog/query_pilot
auth=$(uv run --project apps/api --frozen python "$pilot/acceptance/prepare_filmo_auth.py")
export TV_ACCEPTANCE_ENV_FILE="$auth/api.env" TV_ACCEPTANCE_AUTH_FILE="$auth/qbit.json"
export COMPOSE_FILE="$pilot/compose.yaml:$pilot/clients.yaml:$pilot/acceptance.yaml:$pilot/acceptance-numbering.yaml"
project="anibridge-numbering-$(date +%s)"
docker compose -p "$project" config --quiet
docker compose -p "$project" build catalog api
docker compose -p "$project" up -d catalog api sonarr prowlarr
timeout 12m docker compose -p "$project" exec -T --user 1000 api python /pilot/acceptance/run.py --numbering-move
docker compose -p "$project" restart api
timeout 2m docker compose -p "$project" exec -T --user 1000 api python /pilot/acceptance/run.py --verify-restart
docker compose -p "$project" exec -T api cat /data/acceptance-result.json
docker compose -p "$project" down
rm -- "$TV_ACCEPTANCE_ENV_FILE" "$TV_ACCEPTANCE_AUTH_FILE"
rmdir "$auth"
```

On failure, retain private diagnostics and run the same shutdown and credential
cleanup steps. After restart the runner re-adds the same hash and checks one
completed attempt, `pausedUP`, an empty file list, and a matching library file
over six seconds. The base scenario instead exercises automatic import with
the source retained. Neither run establishes long-term duplicate prevention,
absolute numbering, real provider playback, or complete coverage of issue #175.

## Filmo movie acceptance (Radarr)

This separate disposable project exercises Filmo movie variants through real
Prowlarr and Radarr, the authenticated qBittorrent adapter, durable job
resolution and output import. Radarr's movie metadata lookup is live; the Filmo page,
Byse wrapper and 6,001-second audio/video file are generated fixtures. No
provider media is acquired. The source contains two tagged audio tones
(`eng`/`deu`) and no embedded subtitles. A separate generated German VTT enters
through Byse metadata and must become a German SubRip stream in the output;
the tags do not establish spoken language. The runner checks distinct source
hashes, source quality, intermediate bytes in
AniBridge and Radarr, a completed output moved from `/downloads` to
`/library` using Radarr's explicit `DownloadedMoviesScan` command with
`importMode: Move`, and one durable attempt after API restart. The runner
disables Radarr's automatic completed-download handling for this scenario; it
does not claim that automatic handling moves the source.

Generate fresh private credentials. The helper prints only its directory; it
never prints credential values. Its mode-0700 directory contains a mode-0600
Compose environment file and a qBittorrent JSON file readable only through the
explicit container file mount. Keep the directory outside Git and remove it
after the disposable project is stopped.

```sh
FILMO_AUTH_DIR="$(uv run --project apps/api --frozen python scripts/catalog/query_pilot/acceptance/prepare_filmo_auth.py)"
export FILMO_ACCEPTANCE_ENV_FILE="$FILMO_AUTH_DIR/api.env"
export FILMO_ACCEPTANCE_AUTH_FILE="$FILMO_AUTH_DIR/qbit.json"
export PILOT_COMMIT=$(git rev-parse HEAD)
export COMPOSE_FILE=scripts/catalog/query_pilot/compose.yaml:scripts/catalog/query_pilot/clients.yaml:scripts/catalog/query_pilot/acceptance.yaml:scripts/catalog/query_pilot/acceptance-filmo.yaml
if [ -n "${FILMO_ACCEPTANCE_RUNTIME_OVERRIDE:-}" ]; then
  export COMPOSE_FILE="${COMPOSE_FILE}:${FILMO_ACCEPTANCE_RUNTIME_OVERRIDE}"
fi
docker compose -p anibridge-filmo-acceptance config --quiet
docker compose -p anibridge-filmo-acceptance build catalog api
docker compose -p anibridge-filmo-acceptance up -d catalog api radarr prowlarr
timeout 12m docker compose -p anibridge-filmo-acceptance exec -T --user 1000 api \
  python /pilot/acceptance/run_filmo.py
docker compose -p anibridge-filmo-acceptance exec -T api \
  cat /data/acceptance-filmo-result.json
docker compose -p anibridge-filmo-acceptance restart api
timeout 1m docker compose -p anibridge-filmo-acceptance exec -T --user 1000 api \
  python /pilot/acceptance/run_filmo.py --verify-restart
```

The overlay uses isolated named volumes, bounded container resources, a pinned
Radarr image and fixture-only Filmo/player/media routing. The Radarr lookup for
TMDB 10331 requires external metadata access. The commands above build candidate
API and worker images from the current checkout. A source-only run against
already prepared images can optionally set `FILMO_ACCEPTANCE_RUNTIME_OVERRIDE`
to a reviewed local Compose override; the snippet appends it to `COMPOSE_FILE`.
This mounts candidate source over cached images and does not validate the built
images. Stop the project after recording the result:

```sh
docker compose -p anibridge-filmo-acceptance down
rm -rf "$FILMO_AUTH_DIR"
```

Only remove that project's volumes after retaining any needed private result.
Passing this single generated movie proves the tested request and import path;
it does not prove live Filmo availability, general movie metadata accuracy,
playback or sustained capacity.

### Optional separated-audio HLS scenario

This optional scenario extends the generated Filmo acceptance with a local HLS
master playlist: one synthetic video rendition and separate synthetic English
and German tone renditions. The base MP4 scenario remains the default. The
existing external generated German caption is still included; no live provider
or media URLs are admitted. The generated input is test media, not speech.

The generator remuxes the bounded synthetic MP4 into HLS without changing its
video or audio bytes. The test transport serves only the generated master,
three media playlists, generated segments and caption. It reports each
segment's actual filesystem `Content-Length`; the runner requires the video
segment's `HEAD` preflight before `GET`. Intermediate progress must carry
AniBridge's estimated-size marker and be visible in Radarr's queue.

Prepare credentials and isolated volumes as described above, then append the
optional overlay to the Filmo acceptance Compose files:

```sh
export COMPOSE_FILE=scripts/catalog/query_pilot/compose.yaml:scripts/catalog/query_pilot/clients.yaml:scripts/catalog/query_pilot/acceptance.yaml:scripts/catalog/query_pilot/acceptance-filmo.yaml:scripts/catalog/query_pilot/acceptance-filmo-hls.yaml
docker compose -p anibridge-filmo-hls-20261108 config --quiet
docker compose -p anibridge-filmo-hls-20261108 build catalog api
docker compose -p anibridge-filmo-hls-20261108 up -d catalog api radarr prowlarr
timeout 12m docker compose -p anibridge-filmo-hls-20261108 exec -T --user 1000 api \
  python /pilot/acceptance/run_filmo.py
docker compose -p anibridge-filmo-hls-20261108 exec -T api \
  cat /data/acceptance-filmo-result.json
```

The API image must contain the HLS estimated-size and initial segment `HEAD`
handling under evaluation. Inspect the result's `hls_mode`,
`hls_video_head_preflight`, `intermediate_api`, `intermediate_radarr` and
`fixture_stages` fields. Stop the isolated project after recording the result:

```sh
docker compose -p anibridge-filmo-hls-20261108 down
```

Only retire this project's volumes after preserving any needed private result.
This is generated-media acceptance evidence; it does not establish live
provider extraction or playback behavior.
