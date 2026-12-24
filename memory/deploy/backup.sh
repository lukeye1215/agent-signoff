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
FILES=(config/agents.yaml)
for f in data/state/oauth.sqlite3 data/state/owner.json data/state/audit.jsonl; do
  if [ -e "$f" ]; then FILES+=("$f"); fi      # the OAuth files exist only after they are first used
done
# tar also complains when a file only grew while it was read, so check the result: every file must be in the archive
tar czf "$OUT/state-$TS.tar.gz" "${FILES[@]}" || true
[ "$(tar tzf "$OUT/state-$TS.tar.gz" | wc -l)" -eq "${#FILES[@]}" ] || { echo "backup FAILED: state files missing" >&2; exit 1; }
chmod 600 "$OUT"/*-"$TS".*
find "$OUT" -type f -mtime +14 -delete
echo "backup ok: $OUT/memory-$TS.bundle"
