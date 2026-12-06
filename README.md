# LineageLens

<p align="center"><img src="lineagelens-media/demo.gif" alt="LineageLens demo" width="820"></p>

Self-hosted, MIT-licensed provenance tracking for AI-generated code — recording which model/tool generated each insertion, from which prompt, and whether a human accepted or reviewed it. [![License: MIT](https://img.shields.io/badge/license-MIT-green)](./LICENSE)

## Three Capture Paths

- **Agent hooks + `git notes` (zero infra):** `npx lineagelens-cli init` wires Claude Code, Codex CLI, and Gemini CLI hooks into `refs/notes/agent-trace` plus a PR review GitHub Action (`lineagelens blame`, `lineagelens pr-review --base main`, `lineagelens mark-reviewed HEAD`).
- **IDE extension (`karnatipraveen.lineagelens-base`):** Real-time local watcher for VS Code, Cursor, Windsurf, and Antigravity (`LL: Easy`, 4+ inserted lines, encrypted local store, `.llcapsule` export, optional backend sync).
- **Universal LLM proxy (`:8788`, CONNECT `:8789`):** Intercepts Anthropic `/v1/messages`, OpenAI Responses/Chat Completions (including Codex CLI, Ollama, vLLM, Llama), and Gemini `:generateContent`, resolving applied/rejected status via `tool_result`.

## Operating Modes & Quick Start

| Mode | Scope & Storage | Capture | Start Command |
|---|---|---|---|
| **Base** | Local IDE / offline | File + lines (`~0.35`) | `code --install-extension karnatipraveen.lineagelens-base` |
| **Lite** | Solo/small team, SQLite | Full via proxy | `bash lineagelens-scripts/quickstart-lite.sh` (or `.ps1`) |
| **Plus** | Teams, PostgreSQL, RBAC/CI gate | Full via proxy | `bash lineagelens-scripts/quickstart-plus.sh` |
| **Max** | Enterprise, PostgreSQL + Neo4j + SSO | Full via proxy | `bash lineagelens-scripts/quickstart-max.sh` |

See [`lineagelens-config/tiers.json`](lineagelens-config/tiers.json) and [`lineagelens-docs/tier-capabilities.md`](lineagelens-docs/tier-capabilities.md). After starting Lite/Plus/Max, open `http://localhost:8787/setup` (or `/dashboard`) and set `ANTHROPIC_BASE_URL=http://localhost:8788` / `OPENAI_BASE_URL=http://localhost:8788/v1`.

## Core Capabilities

- **Five-signal confidence & heuristic risk scoring** (`0.0–1.0` confidence breakdown; `0–100` heuristic risk — not a replacement for SAST).
- **Dynamic model routing**, **tamper-evident hash chains**, **dual-signed (HMAC + Ed25519) AI-BOMs**, **Agent Trace JSONL**, **10-tool MCP server**, **RBAC/SSO/retention/webhooks**, and offline **Evidence Capsule verification** (`lineagelens-verify`).
- **Docs:** [architecture.md](lineagelens-docs/architecture.md) · [onboarding.md](lineagelens-docs/onboarding.md) · [api-reference.md](lineagelens-docs/api-reference.md) · [deployment.md](lineagelens-docs/deployment.md) · [blame.md](lineagelens-docs/blame.md) · [troubleshooting.md](lineagelens-docs/troubleshooting.md) · [tools/](lineagelens-docs/tools/) · [CONTRIBUTING.md](.github/CONTRIBUTING.md) · [SECURITY.md](SECURITY.md)
