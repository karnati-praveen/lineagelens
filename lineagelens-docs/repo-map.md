# LineageLens Repo Map

This file is a compact guide to the repository layout so contributors and agents can quickly understand where the code lives and what each folder is for.

## Top-Level View

```text
LineageLens/
  README.md                    # User-facing overview and operating modes
  package.json                 # Workspace tooling scripts (packaging, native backend helpers)
  lineagelens-backend/         # FastAPI backend application
  lineagelens-proxy/           # Universal Python LLM proxy (port 8788, CONNECT 8789)
  lineagelens-base-extension/  # Shipped VS Code extension (local capture, capsules, optional sync)
  lineagelens-mcp/             # MCP server exposing provenance to AI chat clients (10 tools)
  lineagelens-cli/             # Operator & blame CLI (start/stop/backup/upgrade/blame/report)
  lineagelens-verifier/        # Standalone offline Evidence Capsule verifier (`lineagelens-verify`)
  lineagelens-config/          # tiers.json — tier capability contract
  lineagelens-deploy/          # Docker Compose bundles and .env examples per tier
  lineagelens-k8s/             # Kubernetes manifests and Helm chart (Max)
  lineagelens-docs/            # Project documentation and CI workflow templates
  lineagelens-demo/            # Remotion product demo video project
  lineagelens-media/           # Icons, demo GIF, and static media assets
  lineagelens-scripts/         # Build, quickstart, reset, and release scripts (bash + PowerShell)
  lineagelens-releases/        # Packaged release output directory (artifacts gitignored)
```

## What Each Main Folder Does

### `lineagelens-base-extension/`
Shipped VS Code extension (`karnatipraveen.lineagelens-base`). Captures AI insertions in real time, stores them AES-256-GCM encrypted in VS Code global storage with a hash chain, renders CodeLens/gutter/timeline views, exports Agent Trace & `.llcapsule` Evidence Capsules, and optionally syncs `file_diff` captures to a LineageLens backend.

### `lineagelens-proxy/`
Universal LLM HTTP forward proxy and CONNECT tunnel (`proxy.py`, `adapters/`, `classifier.py`, `pricing.py`, `routing_cache.py`, `connect_tunnel.py`, `ingest.py`). Captures full prompts, models, tool calls, and edit accept/reject outcomes for Anthropic, OpenAI (Responses + Chat Completions / Llama / Ollama), and Gemini.

### `lineagelens-backend/`
FastAPI backend for ingesting, storing, searching, explaining, and aggregating provenance records:

```text
lineagelens-backend/
  app/
    main.py                 # FastAPI app startup, health, and middleware
    core/                   # Settings, security, encryption, attestation, license, rate limiting
    db/                     # SQLAlchemy models and session management
    schemas/                # Pydantic request/response schemas
    services/               # Ingest, search, insights, explanation, capsules, Neo4j
    api/routes/             # HTTP and WebSocket endpoints
  alembic/                  # Database migrations
  tests/                    # Backend unit and integration tests
  requirements.txt          # Runtime Python dependencies
  requirements-dev.txt      # Development/test dependencies
  Dockerfile                # Backend container build
  pytest.ini                # Pytest configuration
```

### `lineagelens-docs/`
All project documentation lives here:

- `lineagelens-docs/repo-map.md` — this file; compact guide to the repository layout.
- `lineagelens-docs/architecture.md` — full architecture overview with data flow diagrams.
- `lineagelens-docs/onboarding.md` — 15-minute quickstart for new users.
- `lineagelens-docs/api-reference.md` — HTTP API guide (auth, ingest, search, integrity, export, health).
- `lineagelens-docs/api-keys.md` — API key creation and authentication guide.
- `lineagelens-docs/blame.md` — `lineagelens blame` and `lineagelens report` reference.
- `lineagelens-docs/dynamic-routing.md` — proxy model classification and routing policies.
- `lineagelens-docs/troubleshooting.md` — common problems and fixes.
- `lineagelens-docs/tools/*` — per-tool setup guides (Claude Code, Codex CLI, Gemini CLI, Cursor, Copilot, Continue).
- `lineagelens-docs/ci-templates/` — customer-facing GitHub Actions workflow templates.
- `lineagelens-docs/lightweight-adapters.md` — editor-free ingest payload contract.
- `lineagelens-docs/native-backend.md` — native Python backend setup (no Docker Desktop required).
- `lineagelens-docs/shipping-modes.md` — release structure and packaging modes (base, lite, plus, max).
- `lineagelens-docs/tier-capabilities.md` — human-readable companion to `lineagelens-config/tiers.json`.
- `lineagelens-docs/SHIP_PRODUCTS_COMMANDS.md` — build and packaging commands.

## Key Runtime Flow

1. **Proxy path (Power Mode):** AI tools route HTTP traffic through `lineagelens-proxy/proxy.py` (`:8788`), which parses tool calls and POSTs full provenance records to `/ingest`.
2. **Extension path (Easy Mode):** `lineagelens-base-extension/src/capture.ts` detects 4+ line editor/disk insertions, stores them locally in `store.ts`, and optionally syncs them via `sync/outbox.ts`.
3. **Backend:** `lineagelens-backend/app/api/routes/ingest.py` normalizes records via `ingest_normalizer.py`, scores confidence and risk, appends to the hash chain (Plus/Max), and stores in SQLite or PostgreSQL (+ Neo4j in Max).
4. **Query & verification:** `lineagelens-cli` (`blame`/`report`), `lineagelens-mcp` (10 MCP tools), the web dashboard, and `lineagelens-verifier` (`lineagelens-verify`) read or verify the stored provenance and capsules.
