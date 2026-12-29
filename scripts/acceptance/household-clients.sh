#!/usr/bin/env bash
# Existing preseeded client exercises, with client credentials isolated in tester.
# Run from the repo root with local anibridge-query-{api,worker}:TAG images.
set -euo pipefail
PILOT_COMMIT=${1:?pass the tag of the two local images}
export PILOT_COMMIT
kind=${2:?choose tv or movie}
case "$kind" in
  tv) client=sonarr; script=run.py; set -- --numbering-move ;;
  movie) client=radarr; script=run_filmo.py; set -- ;;
  *) exit 64 ;;
esac
pilot=scripts/catalog/query_pilot
overlays=scripts/acceptance
export COMPOSE_PROJECT_NAME
COMPOSE_PROJECT_NAME="ab-m1-$kind-$(date +%s)-$$"
auth=$(uv run --project apps/api --frozen python "$pilot/acceptance/prepare_filmo_auth.py")
export TV_ACCEPTANCE_ENV_FILE="$auth/api.env" TV_ACCEPTANCE_AUTH_FILE="$auth/qbit.json" TEST_AUTH_FILE="$auth/qbit.json"
export FILMO_ACCEPTANCE_ENV_FILE="$auth/api.env" FILMO_ACCEPTANCE_AUTH_FILE="$auth/qbit.json"
export COMPOSE_FILE="$pilot/compose.yaml:$pilot/clients.yaml:$pilot/acceptance.yaml"
if [[ $kind = tv ]]; then
  COMPOSE_FILE="$COMPOSE_FILE:$pilot/acceptance-numbering.yaml:$overlays/household-clients.yaml"
else
  COMPOSE_FILE="$COMPOSE_FILE:$pilot/acceptance-filmo.yaml:$overlays/household-clients.yaml:$overlays/household-movie.yaml"
fi
cleanup() {
  docker compose down || true
  rm -f "$auth/api.env" "$auth/qbit.json"
  rmdir "$auth"
}
trap cleanup EXIT
docker compose config --quiet
docker compose run --rm --no-deps permissions
docker compose up -d --no-build catalog api "$client" prowlarr
mounts=$(docker inspect "$(docker compose ps -q api)" --format '{{range .Mounts}}{{println .Destination}}{{end}}')
if grep -Eq '^/(library|auth|.*arr-config)' <<<"$mounts"; then
  echo 'Unexpected API access to client storage' >&2
  exit 1
fi
docker compose run --rm --no-deps tester "/pilot/acceptance/$script" "$@"
docker compose restart api
docker compose run --rm --no-deps tester "/pilot/acceptance/$script" --verify-restart
