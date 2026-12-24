# Restore

```bash
cd /opt/signoff-memory
docker compose down
mv data/memory data/memory.broken-$(date +%s)          # keep, never delete
git clone -q -b main backups/memory-<TS>.bundle data/memory     # full history restored
tar xzf backups/state-<TS>.tar.gz                        # config/agents.yaml + data/state/*
chown -R 10001:10001 data config
docker compose up -d                                     # search index is rebuilt on start
curl -fsS http://127.0.0.1:8780/health
```

Partial restore of one file: `docker compose exec memory python -m app.cli rollback <id> <commit>`
(creates a new version; history is never rewritten).

Also keep an off-site copy of `backups/`.
Restore drill: run the steps above into a scratch dir once after deploy.
