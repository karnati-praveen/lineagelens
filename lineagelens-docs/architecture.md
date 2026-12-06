# LineageLens Architecture

## Capture Paths

1. **Agent Hooks + `git notes` (Zero-Setup CLI):** `npx lineagelens-cli init` configures Claude Code, Codex CLI, and Gemini CLI hooks (`lineagelens hook`) to store `cursor/agent-trace` 0.1.0 entries in `refs/notes/agent-trace` (`post-commit`). `lineagelens pr-review` comments on PRs with AI-authored and unreviewed AI lines.
2. **Base IDE Extension (`lineagelens-base-extension/`):** Watches editor/disk insertions (4+ lines), scores local risk (`src/risk/rules.ts`), encrypts & hash-chains records in VS Code globalState (`store.ts`), and optionally syncs to a backend (`sync/outbox.ts`).
3. **Universal LLM Proxy (`lineagelens-proxy/`):** HTTP reverse proxy (`:8788`) + CONNECT tunnel (`:8789`) parsing Anthropic, OpenAI Responses/Chat (including Llama/Ollama/vLLM), and Gemini tool calls, plus dynamic model routing (`classifier.py`, `routing_cache.py`).

## Backend (`lineagelens-backend/`)

- **API & Auth (`app/api/routes/`, `app/core/security.py`):** FastAPI + JWT rotation (`token_version`) + `llk_` API keys + OIDC/SSO + workspace isolation + RBAC.
- **Ingest & Analysis (`app/services/`):** `ingest_normalizer.py` normalizes events, `confidence_service.py` computes 5-signal confidence, `risk_service.py` scores risk, `record_crypto.py` seals sensitive fields with per-record AES-256-GCM keys, and `integrity_service.py` appends to the per-workspace SHA-256 hash chain.
- **Storage (`app/db/`):** SQLite (Lite), PostgreSQL + pgvector (Plus/Max), and optional Neo4j graph lineage (`neo4j_service.py`, Max).
- **Verification (`lineagelens-verifier/`):** Offline CLI (`lineagelens-verify`) verifying Evidence Capsules (`.llcapsule`) against an out-of-band key registry, Ed25519 signatures, Merkle/witness receipts, and lifecycle tombstones.
