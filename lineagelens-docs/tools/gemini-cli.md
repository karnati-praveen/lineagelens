# Gemini CLI

- **Capture level:** Full (prompt, model, edit, applied/rejected via `/v1beta/` and `:generateContent` `functionCall`/`functionResponse` parsing; plain-text edits fall back to extension `file_diff` at ~0.35 confidence).
- **Setup:** Start proxy, then `export GOOGLE_API_BASE_URL=http://localhost:8788` (or `HTTPS_PROXY=http://localhost:8789` with `PROXY_CA_CERT_PATH`/`PROXY_CA_KEY_PATH` trusted for TLS MITM).
- **Verify:** `curl -s "http://localhost:8787/provenance?limit=5" -H "Authorization: Bearer <token>" | jq '.[0] | {filePath, modelName, captureStatus}'`.
