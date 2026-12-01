#!/bin/sh
# Hosts like Fly.io mount the data volume owned by root. Fix ownership, then drop to the app user
# so the server never runs as root.
set -e
if [ "$(id -u)" = "0" ]; then
  mkdir -p "$(dirname "${CAMPUSREC_DB:-/app/data/campusrec.db}")"
  chown -R app:app "$(dirname "${CAMPUSREC_DB:-/app/data/campusrec.db}")"
  exec setpriv --reuid=app --regid=app --init-groups -- "$@"
fi
exec "$@"
