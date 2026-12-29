#!/usr/bin/env bash
# Disposable, networkless Linux Docker exercise. Never mount an operator volume.
set -euo pipefail

image=${1:?pass the locally built AIO image or a pulled digest}
mounts=(-v /data -v /state -v /read -v /demand -v /downloads -v /config)
id=$(docker run --network none --cpus 2 --memory 2g --pids-limit 192 \
  -e PUID=1234 -e PGID=1234 "${mounts[@]}" -d "$image")
cleanup() {
  if [[ $? -ne 0 ]]; then docker logs --tail 60 "$id" >&2; fi
  docker rm -fv "$id" >/dev/null
}
trap cleanup EXIT
inside() { docker exec --user 1234:1234 "$id" "$@"; }
wait_ready() {
  local deadline=$((SECONDS + 65))
  until docker exec "$id" python -m household.status --health >/dev/null 2>&1; do
    if (( SECONDS >= deadline )); then
      docker exec "$id" supervisorctl status || true
      return 1
    fi
    sleep 1
  done
}
identity() {
  inside sha256sum /config/metadata-token /config/settings.json /data/credentials.json
}
wait_ready
initial=$(identity)
docker exec --user 65534:1234 "$id" python -c '
import os
for path in ("/data", "/state", "/config", "/demand", "/run/anibridge"):
    assert not os.access(path, os.X_OK), path
assert os.access("/read", os.R_OK)
assert not os.access("/read", os.W_OK)
'
# Both writers must reject a duplicate before entering migration or recovery.
for role in api collector; do
  if result=$(inside timeout 6 python -m household.launch "$role" aio 2>&1); then
    echo "second $role unexpectedly succeeded" >&2
    exit 1
  fi
  [[ "$result" == *"already owned"* ]]
done
for role in api metadata collector; do
  pid=$(docker exec "$id" supervisorctl pid "$role")
  [[ "$pid" =~ ^[1-9][0-9]*$ ]]
  uid=1234
  if [[ $role == metadata ]]; then uid=65534; fi
  docker exec "$id" python -c "import os; assert os.stat('/proc/$pid').st_uid == $uid; os.kill($pid, 9)"
  sleep 1
  wait_ready
  test "$(docker exec "$id" supervisorctl pid "$role")" != "$pid"
  echo "$role recovered after SIGKILL"
done
# Pause the consumer so it cannot settle our queued request during shutdown.
docker exec "$id" supervisorctl stop collector
key=$(inside python -c '
from pathlib import Path
import time
from catalog_core import demand, query
print(demand.submit(Path("/demand"), "aniworld.to",
      query.parse(dict(t="tvsearch", tvdbid="123", season="1", ep="1")), int(time.time())))
')
[[ "$key" =~ ^[0-9a-f]{32}$ ]]
docker restart -t 90 "$id" >/dev/null
wait_ready
test "$initial" = "$(identity)"
inside python -c '
from pathlib import Path
from catalog_core import demand
import sqlite3, sys, time
assert demand.status(Path("/demand"), sys.argv[1], int(time.time())) != "expired"
with sqlite3.connect("file:/data/anibridge_jobs.db?mode=ro", uri=True) as db:
    assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
' "$key"
docker stop -t 90 "$id" >/dev/null
test "$(docker inspect -f '{{.State.ExitCode}}' "$id")" = 0
echo 'Restart preserved configuration, credentials, queue and jobs database integrity'
