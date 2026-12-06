# LineageLens Operations Runbook

## Rolling Upgrades (Plus / Max)

```bash
# Plus (swap plus -> max and lineagelens-plus -> lineagelens-max for Max, which restarts Neo4j last)
docker compose --project-name lineagelens-plus -f lineagelens-deploy/docker-compose.plus.yml --env-file lineagelens-deploy/.env pull
docker compose --project-name lineagelens-plus -f lineagelens-deploy/docker-compose.plus.yml --env-file lineagelens-deploy/.env up -d --force-recreate
docker exec lineagelens-plus-backend sh -c 'cd /app && alembic upgrade head'
curl -sf http://localhost:8787/health | python3 -m json.tool
```

## Backup & Restore

- **Postgres dump/restore:**
  `docker exec lineagelens-plus-postgres pg_dump -U postgres -d provenance --format=custom > provenance.dump`
  Restore: stop backend, run `docker exec -i lineagelens-plus-postgres pg_restore -U postgres -d provenance --clean --if-exists < provenance.dump`, restart backend.
- **Neo4j (Max):** stop `neo4j`, archive `/data` via `alpine` container (`--volumes-from lineagelens-max-neo4j`), restart `neo4j`.
- **Orphaned Neo4j records (`lineage_node_id IS NULL`):** query in Postgres, fetch `/provenance/{uuid}`, and re-POST to `/ingest` (deduplication skips Postgres insert and retries Neo4j); set `LINEAGE_STRICT_MODE=true` to fail closed on startup when Neo4j is down.

## Operations Notes

- **Multi-replica rate limiting:** set `REDIS_URL=redis://redis:6379/0` (single-replica default uses `InMemoryRateLimiter`, configured via `RATE_LIMIT_ENABLED`, `RATE_LIMIT_MAX_REQUESTS=120`, `RATE_LIMIT_WINDOW_SECONDS=60`).
- **Continuity drill (`POST /continuity-drills?workspace_id=...`):** runs capsule export, offline verification, key rotation, embedding fallback, and vendor-key fallback (`overallStatus`: `green`/`amber`/`red`). Periodically verify an exported `.zip` on an airgapped machine with `lineagelens-verify <capsule>.zip`.
- **Proxy env vars** (Docker Compose maps `PROXY_*` -> raw names): `UPSTREAM_URL`, `BACKEND_URL`, `BACKEND_INGEST_TOKEN`, `PROXY_WORKSPACE_ID`, `PROXY_PORT` (`8788`), `PROXY_CONNECT_PORT` (`8789`), `PROXY_HOST`, `PROXY_CONNECT_TOKEN`, `PROXY_MAX_BODY_BYTES` (`2000000`), `PROXY_REDACT_PATTERNS`, `PROXY_CA_CERT_PATH`, `PROXY_CA_KEY_PATH`.
