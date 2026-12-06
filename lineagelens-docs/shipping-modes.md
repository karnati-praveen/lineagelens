# Shipping Modes

LineageLens ships four deployment packages built by `lineagelens-scripts/package-{base,lite,plus,max}.ps1` and `.github/workflows/release.yml`:

- **Base (`lineagelens-base-*.vsix`):** Standalone VS Code / Cursor / Windsurf extension (local encrypted store, offline Agent Trace & `.llcapsule` export, optional backend sync).
- **Lite (`lineagelens-lite-*.zip`):** Single-container SQLite backend + LLM proxy.
- **Plus (`lineagelens-plus-*.zip`):** PostgreSQL backend + proxy + MCP server + CI workflow templates.
- **Max (`lineagelens-max-*.zip`):** PostgreSQL + pgvector + Neo4j + proxy + MCP server + K8s/Helm.

See [`lineagelens-config/tiers.json`](../lineagelens-config/tiers.json) and [`tier-capabilities.md`](tier-capabilities.md) for the full tier matrix.
