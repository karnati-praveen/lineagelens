# Continue

Capture level: **Full or editor-only**, depending on whether Continue routes requests through the LineageLens proxy.

- **Full capture** (prompt, model, edit, applied/rejected): when Continue routes through the LineageLens proxy using Anthropic (`tool_use`), OpenAI (`function_call`), or OpenAI-compatible endpoints (including **Ollama**, vLLM, llama.cpp, Together, Groq — handled via tool calls and fenced-code text fallback).
- **Editor-only capture** (file + lines, confidence ~0.35): when Continue talks directly to a provider without `apiBase` pointing at the proxy, or uses a proprietary non-proxied endpoint.

Capture method: Proxy (for full capture) or VS Code extension (for editor-only).

---

## Setup — Full capture via proxy

Use this path when Continue is configured with an Anthropic or OpenAI provider.

1. Start the proxy:
   ```bash
   bash lineagelens-scripts/quickstart-lite.sh
   ```

2. In Continue's `~/.continue/config.json`, set the provider's `apiBase` to the proxy:

   ```json
   {
     "models": [
       {
         "title": "Claude via LineageLens proxy",
         "provider": "anthropic",
         "model": "claude-opus-4-5",
         "apiBase": "http://localhost:8788"
       }
     ]
   }
   ```

   For OpenAI:
   ```json
   {
     "models": [
       {
         "title": "GPT-4o via LineageLens proxy",
         "provider": "openai",
         "model": "gpt-4o",
         "apiBase": "http://localhost:8788"
       }
     ]
   }
   ```

   For Ollama (OpenAI-compatible chat completions, captured with full fidelity via the proxy):
   ```json
   {
     "models": [
       {
         "title": "Llama via LineageLens proxy",
         "provider": "openai",
         "model": "llama3.2",
         "apiBase": "http://localhost:8788/v1"
       }
     ]
   }
   ```

3. Reload the Continue extension (or restart VS Code). New requests route through the proxy.

---

## Setup — Editor-only capture (fallback)

No proxy configuration needed. Install the LineageLens Base extension:

```
code --install-extension karnatipraveen.lineagelens-base
```

The extension captures any insertion of 4+ lines regardless of which AI backend Continue is using. Confidence is ~0.35 and prompt/model are not captured.

---

## What gets captured

| Field | Full capture | Editor-only |
|---|---|---|
| File path | Yes | Yes |
| Inserted lines | Yes | Yes |
| Prompt | Yes | No |
| Model | Yes | No |
| Applied/rejected | Yes | No |
| Confidence | 0.8–1.0 | ~0.35 |

---

## Verification

After a Continue session that wrote at least one file:

```bash
curl -s "http://localhost:8787/provenance?limit=5" \
  -H "Authorization: Bearer <your_token>" | jq '.[0] | {filePath, modelName, captureStatus}'
```

For full capture, expect `captureStatus: "full"`. For editor-only, expect `captureStatus: "file_diff"`.

---

## Known limitations

- **Provider must set `apiBase`:** The env var approach (`ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`) does not affect Continue because Continue manages its own HTTP client. The `apiBase` field in `config.json` is required.
- **Unproxied models fall back to editor-only:** If a Continue session switches between a proxy-routed model and an unproxied model (one without `apiBase` pointing to `http://localhost:8788`), captures for the unproxied model are editor-only while proxied models are captured in full.
