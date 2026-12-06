#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DEPLOY_DIR="$([[ -d "$SCRIPT_DIR/lineagelens-deploy" ]] && echo "$SCRIPT_DIR/lineagelens-deploy" || echo "$(dirname "$SCRIPT_DIR")/lineagelens-deploy")"
DB_FILE="$DEPLOY_DIR/data/lineagelens.db"
[[ -f "$DB_FILE" ]] || { echo "No database found at $DB_FILE; nothing to clear."; exit 0; }
read -r -p "Delete database at $DB_FILE? All data will be lost. [y/N] " confirm
if [[ "$confirm" =~ ^[Yy]$ ]]; then
    docker compose --project-name lineagelens -f "$DEPLOY_DIR/docker-compose.lite.yml" down 2>/dev/null || true
    rm -f "$DB_FILE"
    echo "Database cleared. Run: bash quickstart.sh"
else
    echo "Cancelled."
fi
