#!/usr/bin/env bash
# Cold AIO acceptance with real isolated Sonarr/Radarr/Prowlarr and generated media.
# Every run uses a fresh Compose project and removes only that project's volumes.
#
# Usage:
#   scripts/acceptance/household-aio-clients.sh IMAGE [tv|movie|first-use|all]
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
image=${1:?pass a local AIO image or digest}
choice=${2:-tv}

run_scenario() {
  local scenario=$1
  local hook provider_order providers settings control_args=()
  case "$scenario" in
    tv)
      hook=hook; provider_order=Vidoza; providers='["aniworld.to"]'
      control_args=(episode 123 1 1)
      ;;
    movie)
      hook=filmo; provider_order=Byse; providers='["filmo.to"]'
      control_args=(movie 999002)
      ;;
    first-use)
      hook=hook; provider_order=Vidoza; providers='["aniworld.to"]'
      ;;
    *)
      echo "unknown scenario: $scenario" >&2
      exit 64
      ;;
  esac
  settings=$(printf '{"providers":%s,"languages":["de-dub","en-dub","de-sub","en-sub"],"streaming":"no","secure_cookies":false,"indexing_profile":"lightweight"}' "$providers")

  export PUID=1000 PGID=1000
  export ANIBRIDGE_AIO_IMAGE="$image"
  export HOUSEHOLD_AIO_ROOT="$root"
  export HOUSEHOLD_AIO_SCENARIO="$scenario"
  export HOUSEHOLD_AIO_DOWNLOAD_HOOK="$hook"
  export HOUSEHOLD_AIO_PROVIDER_ORDER="$provider_order"
  export COMPOSE_PROJECT_NAME
  COMPOSE_PROJECT_NAME="ab-aio-${scenario//-/_}-$(date +%s)-$$-$RANDOM"
  export COMPOSE_FILE="$root/docker/compose.aio.yaml:$root/scripts/acceptance/household-aio-clients.yaml"

  cleanup() {
    local status=$?
    if (( status != 0 )); then
      echo "failed project: $COMPOSE_PROJECT_NAME" >&2
      docker compose ps -a >&2 || true
      if [[ ${HOUSEHOLD_AIO_KEEP:-0} == 1 ]]; then
        echo "retained isolated project for diagnosis: $COMPOSE_PROJECT_NAME" >&2
        return "$status"
      fi
    fi
    docker compose down --volumes --remove-orphans --timeout 90 >/dev/null 2>&1 || true
    return "$status"
  }
  trap cleanup EXIT

  echo "project=$COMPOSE_PROJECT_NAME scenario=$scenario image=$image"
  docker compose config --quiet
  docker compose run --rm --no-deps -T \
    -e PYTHONPATH=/opt -e HOUSEHOLD_AIO_FIXTURE= \
    --entrypoint python anibridge -m household.bootstrap aio >/dev/null
  printf '%s\n' "$settings" | docker compose run --rm --no-deps -T \
    -e PYTHONPATH=/opt -e HOUSEHOLD_AIO_FIXTURE= \
    --entrypoint python anibridge -m household.configure apply
  docker compose run --rm --no-deps fixture-init

  case "$scenario" in
    tv) docker compose run --rm --no-deps generate-tv ;;
    movie) docker compose run --rm --no-deps generate-movie ;;
  esac

  case "$scenario" in
    movie)
      docker compose up -d --no-build --pull never anibridge radarr prowlarr
      ;;
    tv|first-use)
      docker compose up -d --no-build --pull never anibridge sonarr prowlarr
      ;;
  esac

  local aio_mounts
  aio_mounts=$(docker inspect "$(docker compose ps -q anibridge)" \
    --format '{{range .Mounts}}{{println .Destination}}{{end}}')
  echo "AIO mounts: $(echo "$aio_mounts" | tr '\n' ' ')"
  if grep -Eq '^/(library|auth|.*arr-config)(/|$)' <<<"$aio_mounts"; then
    echo "unexpected AIO access to client storage:" >&2
    echo "$aio_mounts" >&2
    exit 1
  fi

  local ready=0
  for _ in $(seq 1 90); do
    if docker compose exec -T anibridge python -m household.status --health >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 1
  done
  if (( ready == 0 )); then
    docker compose exec -T anibridge python -m household.status --health || true
    echo "AIO health check did not become ready" >&2
    exit 1
  fi

  if (( ${#control_args[@]} > 0 )); then
    local prepared=0 output
    for _ in $(seq 1 20); do
      if output=$(docker compose exec -T anibridge python -m household.prepare "${control_args[@]}" 2>&1); then
        echo "$output"
        prepared=1
        break
      fi
      echo "$output" >&2
      sleep 2
    done
    if (( prepared == 0 )); then
      echo "control title was not prepared" >&2
      exit 1
    fi
  fi

  docker compose run --rm --no-deps tester \
    /driver/main.py --scenario "$scenario"
  docker compose restart anibridge
  docker compose run --rm --no-deps tester \
    /driver/main.py --scenario "$scenario" --verify-restart
}

case "$choice" in
  tv|movie|first-use)
    run_scenario "$choice"
    ;;
  all)
    for scenario in tv movie first-use; do
      ( run_scenario "$scenario" )
    done
    ;;
  *)
    echo "usage: $0 IMAGE [tv|movie|first-use|all]" >&2
    exit 64
    ;;
esac
