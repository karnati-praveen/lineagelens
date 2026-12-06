#!/usr/bin/env bash
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$([[ -d "$SCRIPT_DIR/lineagelens-deploy" ]] && echo "$SCRIPT_DIR/lineagelens-deploy" || echo "$(dirname "$SCRIPT_DIR")/lineagelens-deploy")"
[[ -d "$DEPLOY_DIR" ]] || { echo "ERROR: cannot find lineagelens-deploy next to $SCRIPT_DIR or its parent" >&2; exit 1; }
ENV_FILE="$DEPLOY_DIR/.env"; BACKEND_URL="http://localhost:8787"; FAILED_STEPS=()
if [[ -f "$DEPLOY_DIR/docker-compose.plus.yml" ]]; then
    BUNDLE_MODE="team"; COMPOSE_FILE="$DEPLOY_DIR/docker-compose.plus.yml"; PROJECT_NAME="lineagelens-plus"
elif [[ -f "$DEPLOY_DIR/docker-compose.max.yml" ]]; then
    BUNDLE_MODE="enterprise"; COMPOSE_FILE="$DEPLOY_DIR/docker-compose.max.yml"; PROJECT_NAME="lineagelens-max"
else echo "ERROR: could not detect Plus or Max bundle under $DEPLOY_DIR" >&2; exit 1; fi
COMPOSE=$(docker compose version >/dev/null 2>&1 && echo "docker compose" || echo "docker-compose")
compose() { $COMPOSE --project-name "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"; }
pass() { echo "  PASS $1"; }; fail() { echo "  FAIL $1"; FAILED_STEPS+=("$1"); }
run_check() { local l="$1"; shift; echo "  $ $*"; "$@" && pass "$l" || fail "$l"; }
wait_for_health() {
    local svc="$1" max="$2" t=0 st="missing"
    while [[ "$t" -le "$max" ]]; do
        local cid; cid="$(compose ps -q "$svc" 2>/dev/null || true)"
        [[ -n "$cid" ]] && st="$(docker inspect --format '{{.State.Health.Status}}' "$cid" 2>/dev/null || echo unknown)" || st="missing"
        [[ "$st" = "healthy" ]] && return 0
        sleep 3; t=$((t + 3))
    done
    echo "  last health: $svc -> $st"; return 1
}

run_check "detected $BUNDLE_MODE bundle" test -f "$COMPOSE_FILE"
run_check "environment file exists" test -f "$ENV_FILE"
for cmd_name in docker curl python3; do run_check "$cmd_name available" command -v "$cmd_name"; done
if [[ -f "$ENV_FILE" ]]; then
    req=(POSTGRES_PASSWORD JWT_SECRET_KEY JWT_REFRESH_SECRET_KEY)
    [[ "$BUNDLE_MODE" = "enterprise" ]] && req+=(NEO4J_PASSWORD)
    missing=()
    for k in "${req[@]}"; do grep -q "^${k}=" "$ENV_FILE" || missing+=("$k"); done
    [[ ${#missing[@]} -eq 0 ]] && pass "required env keys present" || fail "missing env keys: ${missing[*]}"
fi
run_check "compose config parses" compose config
if [[ "$BUNDLE_MODE" = "team" ]]; then
    run_check "start postgres" compose up -d --build postgres
    run_check "postgres becomes healthy" wait_for_health postgres 60
else
    run_check "start postgres and neo4j" compose up -d --build postgres neo4j
    run_check "postgres becomes healthy" wait_for_health postgres 60
    run_check "neo4j becomes healthy" wait_for_health neo4j 120
fi
run_check "alembic heads" compose run --rm --no-deps backend alembic heads
run_check "alembic current" compose run --rm --no-deps backend alembic current
run_check "alembic upgrade head" compose run --rm --no-deps backend alembic upgrade head
run_check "start backend" compose up -d backend
run_check "backend becomes healthy" bash -lc "for i in {1..20}; do curl -fsS '$BACKEND_URL/health' >/dev/null && exit 0; sleep 3; done; exit 1"
if [[ ${#FAILED_STEPS[@]} -eq 0 ]]; then echo "All checks passed."; exit 0; fi
compose logs --tail 20 || true
printf 'Failed checks:\n'; printf '  - %s\n' "${FAILED_STEPS[@]}"; exit 1
