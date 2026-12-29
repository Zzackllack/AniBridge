#!/usr/bin/env bash
# Offline role-startup smoke for the AniBridge preview images.
#
# Usage: scripts/ci/household_smoke.sh <component> <image>
#
# Each component runs the same household bootstrap/launch commands as its
# Compose service with fresh disposable Docker volumes and no network. The
# image reference may be a local tag or an immutable registry digest.
set -euo pipefail

component="${1:-}"
image="${2:-}"
if [[ -z "$component" || -z "$image" ]]; then
  echo "usage: $0 <api|catalog-worker|aio> <image>" >&2
  exit 64
fi
case "$component" in
  api|catalog-worker|aio) ;;
  *)
    echo "unknown component: $component" >&2
    exit 64
    ;;
esac

timeout_aio=90
timeout_role=45
timeout_stop=90

prefix="anibridge-smoke-${component}-$$-$RANDOM-$RANDOM"
containers=()
volumes=()

cleanup() {
  local status=$?
  if [[ $status -ne 0 ]]; then
    for container in "${containers[@]:-}"; do
      if [[ -n "$container" ]]; then
        echo "--- logs: $container ---" >&2
        docker logs --tail 80 "$container" >&2 2>&1 || true
      fi
    done
  fi
  for container in "${containers[@]:-}"; do
    if [[ -n "$container" ]]; then
      docker rm -f "$container" >/dev/null 2>&1 || true
    fi
  done
  for volume in "${volumes[@]:-}"; do
    if [[ -n "$volume" ]]; then
      docker volume rm "$volume" >/dev/null 2>&1 || true
    fi
  done
  return "$status"
}
trap cleanup EXIT

create_volume() {
  local name="$1"
  docker volume create "$name" >/dev/null
  volumes+=("$name")
}

vol_config="${prefix}-config"
vol_data="${prefix}-data"
vol_downloads="${prefix}-downloads"
vol_state="${prefix}-state"
vol_read="${prefix}-read"
vol_demand="${prefix}-demand"
create_volume "$vol_config"
create_volume "$vol_data"
create_volume "$vol_downloads"
create_volume "$vol_state"
create_volume "$vol_read"
create_volume "$vol_demand"

container_running() {
  local container="$1"
  [[ "$(docker inspect -f '{{.State.Running}}' "$container" 2>/dev/null || true)" == "true" ]]
}

probe_http() {
  local container="$1"
  local url="$2"
  local expected="$3"
  docker exec "$container" python -c '
import sys
import urllib.error
import urllib.request

try:
    body = b"{}" if sys.argv[2] == "401" else None
    response = urllib.request.urlopen(sys.argv[1], data=body, timeout=1)
    code = response.status
except urllib.error.HTTPError as error:
    code = error.code
except Exception:
    sys.exit(1)
sys.exit(0 if code == int(sys.argv[2]) else 1)
' "$url" "$expected" >/dev/null 2>&1
}

wait_for_http() {
  local container="$1"
  local description="$2"
  local timeout="$3"
  local url="$4"
  local expected="$5"
  local deadline=$((SECONDS + timeout))
  while (( SECONDS < deadline )); do
    if ! container_running "$container"; then
      echo "$description: container exited before serving HTTP" >&2
      return 1
    fi
    if probe_http "$container" "$url" "$expected"; then
      return 0
    fi
    sleep 1
  done
  echo "$description: timed out waiting for $url (HTTP $expected)" >&2
  return 1
}

bootstrap_split() {
  # Mirrors the one-shot split initializer service: root bootstrap, then
  # unprivileged role containers over the same fresh volumes.
  docker run --rm --network none --cpus 2 --memory 1g --memory-swap 1g \
    --pids-limit 96 --user 0:0 --entrypoint python \
    -e PUID=1000 -e PGID=1000 -e TZ=Europe/Berlin \
    -v "$vol_config:/config" \
    -v "$vol_data:/data" \
    -v "$vol_downloads:/downloads" \
    -v "$vol_state:/state" \
    -v "$vol_read:/read" \
    -v "$vol_demand:/demand" \
    "$image" -m household.bootstrap split
}

stop_container() {
  local container="$1"
  docker stop --time "$timeout_stop" "$container" >/dev/null
  [[ "$(docker inspect -f '{{.State.Running}}' "$container")" == "false" ]]
}

smoke_aio() {
  local name="${prefix}-aio"
  containers+=("$name")
  docker run -d --name "$name" --network none \
    --cpus 2 --memory 2g --memory-swap 2g --pids-limit 192 \
    -e PUID=1000 -e PGID=1000 -e TZ=Europe/Berlin \
    -v "$vol_config:/config" \
    -v "$vol_data:/data" \
    -v "$vol_downloads:/downloads" \
    -v "$vol_state:/state" \
    -v "$vol_read:/read" \
    -v "$vol_demand:/demand" \
    "$image" >/dev/null

  local deadline=$((SECONDS + timeout_aio))
  until docker exec "$name" python -m household.status --health >/dev/null 2>&1; do
    if ! container_running "$name"; then
      echo "AIO container exited during startup" >&2
      return 1
    fi
    if (( SECONDS >= deadline )); then
      echo "AIO did not become healthy within ${timeout_aio}s" >&2
      docker exec "$name" python -m household.status --health || true
      docker exec "$name" supervisorctl -c /etc/supervisor/supervisord.conf status || true
      return 1
    fi
    sleep 1
  done

  # Health above also proves the three supervised roles are RUNNING and the
  # private reader rejects unauthenticated requests. Check the public surfaces
  # explicitly as well.
  probe_http "$name" "http://127.0.0.1:8000/health" 200
  probe_http "$name" "http://127.0.0.1:8080/catalog/v1/query" 401
  for role in api metadata collector; do
    status_output=$(docker exec "$name" supervisorctl -c /etc/supervisor/supervisord.conf status "$role")
    grep -qE "^${role}[[:space:]]+RUNNING([[:space:]]|$)" <<< "$status_output"
  done
  # Let the offline collector run briefly; provider failure must not restart-loop.
  sleep 3
  container_running "$name"
  stop_container "$name"
}

smoke_api() {
  bootstrap_split
  local name="${prefix}-api"
  containers+=("$name")
  docker run -d --name "$name" --network none \
    --cpus 2 --memory 1g --memory-swap 1g --pids-limit 96 \
    --user 1000:1000 --entrypoint python \
    -e PUID=1000 -e PGID=1000 -e TZ=Europe/Berlin \
    -v "$vol_config:/config:ro" \
    -v "$vol_data:/data" \
    -v "$vol_downloads:/downloads" \
    -v "$vol_demand:/demand" \
    "$image" -m household.launch api split >/dev/null
  wait_for_http "$name" "split API" "$timeout_role" "http://127.0.0.1:8000/health" 200
  stop_container "$name"
}

smoke_worker() {
  bootstrap_split

  local metadata="${prefix}-metadata"
  local collector="${prefix}-collector"
  containers+=("$metadata" "$collector")
  docker run -d --name "$metadata" --network none \
    --cpus 2 --memory 512m --memory-swap 512m --pids-limit 96 \
    --user 1000:1000 --entrypoint python \
    -e PUID=1000 -e PGID=1000 -e TZ=Europe/Berlin \
    -v "$vol_config:/config:ro" \
    -v "$vol_read:/read" \
    "$image" -m household.launch metadata split >/dev/null
  docker run -d --name "$collector" --network none \
    --cpus 2 --memory 2g --memory-swap 2g --pids-limit 96 \
    --user 1000:1000 --entrypoint python \
    -e PUID=1000 -e PGID=1000 -e TZ=Europe/Berlin \
    -v "$vol_config:/config:ro" \
    -v "$vol_state:/state" \
    -v "$vol_read:/read" \
    -v "$vol_demand:/demand" \
    "$image" -m household.launch collector split >/dev/null

  wait_for_http "$metadata" "split metadata reader" "$timeout_role" \
    "http://127.0.0.1:8080/catalog/v1/query" 401
  # Provider access is intentionally unreachable. The collector must remain
  # alive with bounded failures rather than exiting or restart-looping.
  sleep 3
  container_running "$collector"
  stop_container "$metadata"
  stop_container "$collector"
}

case "$component" in
  aio) smoke_aio ;;
  api) smoke_api ;;
  catalog-worker) smoke_worker ;;
esac
