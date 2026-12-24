#!/usr/bin/env bash
# Daily backup (cron). Consistent SQLite snapshot via the backup API, 14-day retention.
set -euo pipefail
APP=${1:-/opt/signoff-tasks}
cd "$APP"
mkdir -p backups && chmod 700 backups
F=$(docker compose exec -T taskos python -m taskos.cli backup --out /data/backups | tail -1 | awk '{print $1}')
mv "data/backups/$(basename "$F")" backups/
chmod 600 backups/*.tar.gz
find backups -name 'taskos-*.tar.gz' -mtime +14 -delete
echo "backup ok: $APP/backups/$(basename "$F")"
