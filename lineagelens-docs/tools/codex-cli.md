# OpenAI Codex CLI

- **Capture level:** Full (prompt, model, edit, applied/rejected via `OPENAI_BASE_URL` proxy parsing `/v1/responses` `function_call`, `/v1/chat/completions`, `apply_patch` DSL, and `tool_result`).
- **Setup:** Start the proxy (`bash lineagelens-scripts/quickstart-lite.sh`), then `export OPENAI_BASE_URL=http://localhost:8788/v1`. Supports Azure OpenAI via `OPENAI_UPSTREAM_URL` (auth headers pass through untouched).
- **Verify:** `curl -s "http://localhost:8787/provenance?limit=5" -H "Authorization: Bearer <token>" | jq '.[0] | {filePath, modelName, captureStatus}'`.
