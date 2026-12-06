# LineageLens Repo Map

- `lineagelens-backend/` — FastAPI app (`app/main.py`, `core/`, `db/`, `schemas/`, `services/`, `api/routes/`, `static/`), `alembic/`, `tests/`.
- `lineagelens-proxy/` — Universal LLM HTTP forward proxy (`:8788`) & CONNECT tunnel (`:8789`) (`proxy.py`, `adapters/`, `classifier.py`, `pricing.py`, `routing_cache.py`, `ingest.py`).
- `lineagelens-base-extension/` — VS Code extension (`karnatipraveen.lineagelens-base`): real-time capture, encrypted local store, hash chain, CodeLens/gutter/timeline, capsules, optional backend sync.
- `lineagelens-mcp/` — FastMCP server exposing 10 provenance tools.
- `lineagelens-cli/` — Operator & git-notes CLI (`init`, `hook`, `blame`, `report`, `pr-review`, `mark-reviewed`, container helpers).
- `lineagelens-verifier/` — Standalone offline `.llcapsule` verifier (`lineagelens-verify`).
- `lineagelens-config/` & `lineagelens-deploy/` — Tier capability contract (`tiers.json`) and Docker Compose bundles.
- `lineagelens-k8s/` — Kubernetes manifests and Helm chart (Max).
- `lineagelens-scripts/` & `lineagelens-docs/` — Quickstart/reset/packaging scripts, docs, and CI templates (`tools/`, `ci-templates/`, `architecture.md`, `api-reference.md`, `blame.md`, `deployment.md`, `onboarding.md`, `tier-capabilities.md`).
