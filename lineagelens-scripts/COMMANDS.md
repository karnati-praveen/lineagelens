# LineageLens Commands Reference

## Quickstart & Reset (Lite / Plus / Max)

```bash
# Start (first run opens http://localhost:8787/setup)
bash quickstart.sh

# Stop / Restart / Logs / Upgrade / Wipe
docker compose -f lineagelens-deploy/docker-compose.<tier>.yml down
docker compose -f lineagelens-deploy/docker-compose.<tier>.yml restart
docker compose -f lineagelens-deploy/docker-compose.<tier>.yml logs -f
docker compose -f lineagelens-deploy/docker-compose.<tier>.yml pull && docker compose -f lineagelens-deploy/docker-compose.<tier>.yml up -d
bash reset.sh
```

## CLI (`lineagelens`)

```bash
npx lineagelens-cli init                 # Wire agent hooks + git notes + PR review Action
lineagelens blame <file>                 # Per-line AI attribution (reads git notes automatically)
lineagelens report .                     # Repo-wide AI attribution report (--md / --json)
lineagelens pr-review --base main        # Flag AI-generated & unreviewed lines in a PR
lineagelens mark-reviewed HEAD           # Mark HEAD AI trace notes as human-reviewed
lineagelens start|stop|status|logs|backup|upgrade|rollback --mode plus|max
```

## Service URLs & Environment (`lineagelens-deploy/.env`)

| Resource | URL |
|---|---|
| Dashboard | http://localhost:8787/dashboard |
| Setup wizard | http://localhost:8787/setup |
| API docs | http://localhost:8787/docs |
| Health check | http://localhost:8787/health |
| LLM Proxy | http://localhost:8788 (CONNECT: 8789) |

Key env vars: `JWT_SECRET_KEY`, `JWT_REFRESH_SECRET_KEY`, `DATABASE_URL`, `BACKEND_MODE` (`solo` | `team` | `enterprise`), `PROXY_CONNECT_TOKEN`.
