# Claude Code

- **Capture level:** Full (prompt, model, edit, applied/rejected via `ANTHROPIC_BASE_URL` proxy parsing `tool_use` / `tool_result` for `Edit`, `Write`, `MultiEdit`, `NotebookEdit`).
- **Setup:** Start the proxy (`bash lineagelens-scripts/quickstart-lite.sh`) and run `export ANTHROPIC_BASE_URL=http://localhost:8788` in the shell where `claude` runs. (Or use Easy Mode extension for file-diff capture at ~0.35 confidence.)
- **Verify:** `curl -s "http://localhost:8787/provenance?limit=5" -H "Authorization: Bearer <token>" | jq '.[0] | {filePath, modelName, captureStatus}'` (or `/lineagelens:recent-captures` via MCP).
- **Notes:** Direct forward proxy on `:8788` (`HTTPS_PROXY` tunnel unnecessary); buffers full SSE response before parsing tool blocks; requires upstream `api.anthropic.com` (or `UPSTREAM_URL`).
