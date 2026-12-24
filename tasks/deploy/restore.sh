#!/usr/bin/env bash
# Restore from a backup archive. Keeps the current data as data.before-restore-<ts> (never deleted).
# Usage: deploy/restore.sh /opt/signoff-tasks/backups/taskos-YYYYmmdd-HHMMSS.tar.gz [/opt/signoff-tasks]
set -euo pipefail
ARCHIVE=$1; APP=${2:-/opt/signoff-tasks}
cd "$APP"
TS=$(date +%Y%m%d-%H%M%S)
docker compose stop taskos
cp -a data "data.before-restore-$TS"
cp -a config "config.before-restore-$TS"
TMP=$(mktemp -d); tar xzf "$ARCHIVE" -C "$TMP"
install -m 600 "$TMP/taskos.sqlite3" data/taskos.sqlite3
rm -f data/taskos.sqlite3-wal data/taskos.sqlite3-shm
mkdir -p data/state
[ -f "$TMP/state/oauth.sqlite3" ] && install -m 600 "$TMP/state/oauth.sqlite3" data/state/oauth.sqlite3
[ -f "$TMP/state/owner.json" ] && install -m 600 "$TMP/state/owner.json" data/state/owner.json
[ -f "$TMP/agents.yaml" ] && install -m 600 "$TMP/agents.yaml" config/agents.yaml
rm -rf "$TMP"
chown -R 10002:10002 data config
docker compose start taskos
for i in $(seq 1 30); do curl -fsS http://127.0.0.1:8781/ready >/dev/null 2>&1 && break; sleep 1; done
curl -fsS http://127.0.0.1:8781/ready && echo && echo "restored from $ARCHIVE (previous data kept in data.before-restore-$TS)"
