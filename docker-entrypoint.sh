#!/bin/sh
# Startet die App mit PUID/PGID statt als root.
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
export HOME=/tmp/noisedock-home

case "$PUID$PGID" in
    *[!0-9]*) echo "PUID und PGID müssen Zahlen sein" >&2; exit 1 ;;
esac

# Wurde der Container bereits mit "user:" gestartet, ist nichts umzuschalten.
if [ "$(id -u)" != "0" ]; then
    mkdir -p "$HOME"
    exec "$@"
fi

mkdir -p "$HOME" /tmp/noisedock
chown -R "$PUID:$PGID" "$HOME" /tmp/noisedock
# Nur eigene Verzeichnisse anpassen. Der Musikordner auf dem NAS bleibt unangetastet.
chown -R "$PUID:$PGID" "${CONFIG_DIR:-/data/config}" "${LOG_DIR:-/app/logs}" \
    || echo "Warnung: Rechte von Config- oder Log-Volume konnten nicht gesetzt werden" >&2

exec setpriv --reuid "$PUID" --regid "$PGID" --clear-groups "$@"
