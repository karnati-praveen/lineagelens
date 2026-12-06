# Continue

- **Capture level:** Full via proxy (Anthropic, OpenAI, or Ollama/vLLM/Together/Groq `/v1` via tool calls or fenced-code fallback); editor-only (~0.35 confidence) via `karnatipraveen.lineagelens-base` VS Code extension.
- **Setup (Proxy):** Set `"apiBase": "http://localhost:8788"` (or `"http://localhost:8788/v1"` for OpenAI-compatible/Ollama) in `~/.continue/config.json` and reload VS Code.
- **Verify:** `curl -s "http://localhost:8787/provenance?limit=5" -H "Authorization: Bearer <token>" | jq '.[0] | {filePath, modelName, captureStatus}'`.
