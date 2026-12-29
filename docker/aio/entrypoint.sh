#!/bin/sh
set -eu

export PUID="${PUID:-1000}" PGID="${PGID:-1000}"
python -m household.bootstrap aio

# Supervisor alone needs to switch identities. Its control socket and files
# stay root-only. Give the reader a distinct uid and a small runtime config.
export READER_UID=65534
if [ "$PUID" = "$READER_UID" ]; then export READER_UID=65533; fi
install -d -m 0700 /run/anibridge
install -d -m 0750 -o "$PUID" -g "$PGID" /run/reader
gosu "$PUID:$PGID" install -m 0640 /config/worker.json /config/metadata-token /run/reader/
exec /usr/bin/supervisord -n -c /etc/supervisor/supervisord.conf
