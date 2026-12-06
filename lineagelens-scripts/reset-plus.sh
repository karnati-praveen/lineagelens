#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_DIR="$([[ -d "$SCRIPT_DIR/lineagelens-deploy" ]] && echo "$SCRIPT_DIR/lineagelens-deploy" || echo "$(dirname "$SCRIPT_DIR")/lineagelens-deploy")"
[[ -d "$DEPLOY_DIR" ]] || { echo "ERROR: cannot find lineagelens-deploy." >&2; exit 1; }
command -v docker >/dev/null || { echo "Docker not found." >&2; exit 1; }
COMPOSE=$(docker compose version >/dev/null 2>&1 && echo "docker compose" || echo "docker-compose")
PROJECT_NAME="lineagelens-plus"; COMPOSE_FILE="$DEPLOY_DIR/docker-compose.plus.yml"; ENV_FILE="$DEPLOY_DIR/.env"
$COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" down -v --remove-orphans 2>/dev/null || true
for vol in $(docker volume ls --filter "name=${PROJECT_NAME}" -q 2>/dev/null || true); do
    docker volume rm "$vol" 2>/dev/null || true
done
rm -f "$ENV_FILE"
echo "LineageLens Plus reset complete. Run: bash quickstart.sh"
