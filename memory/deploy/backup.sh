#!/usr/bin/env bash
# Daily backup on the server (cron). Consistent git bundle of the memory repo + config + state.
# Usage: deploy/backup.sh [/opt/signoff-memory]      Retention: 14 days.
set -euo pipefail
APP=${1:-/opt/signoff-memory}
OUT=$APP/backups
mkdir -p "$OUT"; chmod 700 "$OUT"
TS=$(date +%Y%m%d-%H%M%S)
cd "$APP"
# git bundle is consistent even while the server writes (git takes its own locks)
docker compose exec -T memory git -C /data/memory bundle create - --all > "$OUT/memory-$TS.bundle"
docker compose exec -T memory git -C /data/memory bundle verify - < "$OUT/memory-$TS.bundle" >/dev/null 2>&1 \
  || git bundle verify "$OUT/memory-$TS.bundle" >/dev/null
# config (token hashes, ACL) + state (oauth grants, owner pw hash, audit). Index is rebuildable, skipped.
tar czf "$OUT/state-$TS.tar.gz" config/agents.yaml data/state/oauth.sqlite3 data/state/owner.json data/state/audit.jsonl 2>/dev/null || true
chmod 600 "$OUT"/*-"$TS".*
find "$OUT" -type f -mtime +14 -delete
echo "backup ok: $OUT/memory-$TS.bundle"
