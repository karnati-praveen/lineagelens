# Contributing to LineageLens

- [Bug report](ISSUE_TEMPLATE/bug_report.yml) · [Feature request](ISSUE_TEMPLATE/feature_request.yml) · [Security issues](../SECURITY.md) (do not file public issues)

## Workflow & Dev Setup

1. Fork and branch (`git checkout -b your-feature`), keep PRs focused, and run component tests before pushing:
   - **Extension:** `cd lineagelens-base-extension && npm ci && npm run typecheck && npm run build && npm test`
   - **Backend:** `cd lineagelens-backend && pip install -r requirements.txt -r requirements-dev.txt && pip install -e ../lineagelens-verifier && alembic upgrade head && pytest tests/`
   - **Proxy:** `cd lineagelens-proxy && pip install -r requirements.txt -r requirements-dev.txt && pytest -q`
   - **CLI & MCP:** `cd lineagelens-cli && npm ci && npm test`; `cd lineagelens-mcp && pip install -r lineagelens-mcp-requirements.txt && pytest -q`
2. Style: standard `tsconfig.json` for TS; `black` / `ruff` for Python. Proxy adapters live in `lineagelens-proxy/adapters/` with tests in `test_adapter_conformance.py`.
3. Out of scope right now: SaaS hosting layer, auth rewrite, unapproved UI redesigns, or new DB engines beyond SQLite / PostgreSQL / Neo4j. MIT License.
