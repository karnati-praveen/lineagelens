#!/usr/bin/env bash
set -euo pipefail
die() { echo "ERROR: $*" >&2; exit 1; }
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$([[ -d "$SCRIPT_DIR/lineagelens-deploy" ]] && echo "$SCRIPT_DIR/lineagelens-deploy" || echo "$(dirname "$SCRIPT_DIR")/lineagelens-deploy")"
[[ -d "$DEPLOY_DIR" ]] || die "Cannot find lineagelens-deploy next to $SCRIPT_DIR or its parent."
for bin in docker openssl curl python3; do command -v "$bin" >/dev/null || die "$bin not found."; done
COMPOSE=$(docker compose version >/dev/null 2>&1 && echo "docker compose" || echo "docker-compose")
ENV_FILE="$DEPLOY_DIR/.env"; COMPOSE_FILE="$DEPLOY_DIR/docker-compose.plus.yml"; PROJECT_NAME="lineagelens-plus"; BACKEND_URL="http://localhost:8787"
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" down --remove-orphans >/dev/null 2>&1 || true
for PORT in 5432 8787 8788; do
    CIDS=$(docker ps -q --filter "publish=$PORT" 2>/dev/null || true)
    [[ -z "$CIDS" ]] || die "Port $PORT already in use by container(s): $CIDS"
done
if [[ ! -f "$ENV_FILE" ]]; then
    for VOL in "${PROJECT_NAME}_postgres_team_data" "lineagelens-plus_postgres_team_data"; do
        docker volume ls -q 2>/dev/null | grep -qx "$VOL" && docker volume rm "$VOL" >/dev/null 2>&1 || true
    done
    cat > "$ENV_FILE" <<EOF
POSTGRES_PASSWORD=$(openssl rand -hex 32)
JWT_SECRET_KEY=$(openssl rand -hex 48)
JWT_REFRESH_SECRET_KEY=$(openssl rand -hex 48)
PROXY_INGEST_TOKEN=$(openssl rand -hex 32)
EXPLAIN_LLM_API_KEY=
EOF
else
    for k in POSTGRES_PASSWORD JWT_SECRET_KEY JWT_REFRESH_SECRET_KEY; do
        grep -qE "^${k}=.+" "$ENV_FILE" || die "Missing $k in $ENV_FILE; run reset.sh first."
    done
fi
grep -qE "^PROXY_INGEST_TOKEN=.+" "$ENV_FILE" || echo "PROXY_INGEST_TOKEN=$(openssl rand -hex 32)" >> "$ENV_FILE"
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d postgres
for ((w=0; w<60; w+=3)); do
    $COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" exec -T postgres pg_isready -U postgres -d provenance >/dev/null 2>&1 && break
    sleep 3
done
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" exec -T postgres pg_isready -U postgres -d provenance >/dev/null 2>&1 || die "Postgres failed to start."
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" build backend proxy
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" run --rm --no-deps backend alembic upgrade head
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d
for ((w=0; w<60; w+=3)); do
    [[ "$(curl -s -o /dev/null -w "%{http_code}" "$BACKEND_URL/health" 2>/dev/null || echo 000)" = "200" ]] && break
    sleep 3
done
curl -sf "$BACKEND_URL/health" | python3 -m json.tool || die "Backend failed health check."
echo "LineageLens Plus ready! Dashboard: $BACKEND_URL/dashboard | Proxy: http://localhost:8788"
