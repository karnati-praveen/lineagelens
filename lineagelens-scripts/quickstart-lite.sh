#!/usr/bin/env bash
set -euo pipefail
die() { echo "ERROR: $*" >&2; exit 1; }
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$([[ -d "$SCRIPT_DIR/lineagelens-deploy" ]] && echo "$SCRIPT_DIR/lineagelens-deploy" || echo "$(dirname "$SCRIPT_DIR")/lineagelens-deploy")"
[[ -d "$DEPLOY_DIR" ]] || die "Cannot find lineagelens-deploy next to $SCRIPT_DIR or its parent."
command -v docker >/dev/null || die "Docker not found."
COMPOSE=$(docker compose version >/dev/null 2>&1 && echo "docker compose" || echo "docker-compose")
ENV_FILE="$DEPLOY_DIR/.env"; COMPOSE_FILE="$DEPLOY_DIR/docker-compose.lite.yml"; DATA_DIR="$DEPLOY_DIR/data"; PROJECT_NAME="lineagelens"; BACKEND_URL="http://localhost:8787"
CIDS=$(docker ps -q --filter "publish=8787" 2>/dev/null || true)
[[ -z "$CIDS" ]] || die "Port 8787 already in use by container(s): $CIDS"
mkdir -p "$DATA_DIR"; chmod 777 "$DATA_DIR"
gen_hex() { openssl rand -hex "$1" 2>/dev/null || python3 -c "import secrets; print(secrets.token_hex($1))"; }
if [[ -f "$ENV_FILE" ]]; then
    grep -qE "^JWT_SECRET_KEY=.+" "$ENV_FILE" || die "JWT_SECRET_KEY missing in $ENV_FILE."
else
    cat > "$ENV_FILE" <<EOF
JWT_SECRET_KEY=$(gen_hex 48)
JWT_REFRESH_SECRET_KEY=$(gen_hex 48)
PROXY_INGEST_TOKEN=$(gen_hex 32)
# EXPLAIN_LLM_API_KEY=sk-...
EOF
fi
grep -qE "^PROXY_INGEST_TOKEN=.+" "$ENV_FILE" || echo "PROXY_INGEST_TOKEN=$(gen_hex 32)" >> "$ENV_FILE"
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d --build
for ((w=0; w<90; w+=3)); do
    [[ "$(curl -s -o /dev/null -w "%{http_code}" "$BACKEND_URL/health" 2>/dev/null || echo 000)" = "200" ]] && break
    sleep 3
done
[[ "$(curl -s -o /dev/null -w "%{http_code}" "$BACKEND_URL/health" 2>/dev/null || echo 000)" = "200" ]] || {
    $COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" logs --tail 30
    die "LineageLens did not respond within 90s."
}
echo "LineageLens Lite ready! Open $BACKEND_URL/setup in your browser."
echo "DB: $DATA_DIR/lineagelens.db | Stop: $COMPOSE --project-name $PROJECT_NAME -f $COMPOSE_FILE down"
(command -v xdg-open >/dev/null && xdg-open "$BACKEND_URL/setup" >/dev/null 2>&1 &) || (command -v open >/dev/null && open "$BACKEND_URL/setup" >/dev/null 2>&1 &) || true
