# LineageLens Onboarding Guide

Track AI-generated code insertions with model, prompt, developer, and risk score (0–100; >=80 flagged high risk).

- **Hooks + Git Notes (zero infra):** Run `npx lineagelens-cli init` in a repo to wire Claude Code, Codex CLI, and Gemini CLI hooks into `refs/notes/agent-trace` and add a PR review workflow.
- **Easy Mode (extension only):** Install `karnatipraveen.lineagelens-base` in VS Code (`LL: Easy`). Captures file diffs (4+ lines, confidence ~0.35); optionally configure `lineagelensBase.backendUrl`, `ingestToken`, `workspaceId` to stream to a backend.
- **Power Mode (proxy + backend):** Run quickstart (`Lite` SQLite, `Plus` PostgreSQL, or `Max` PostgreSQL + Neo4j) and set `ANTHROPIC_BASE_URL=http://localhost:8788` / `OPENAI_BASE_URL=http://localhost:8788/v1`. Extension auto-switches to `LL: Power` (full capture, confidence 0.8–1.0).
- **Dashboard (`http://localhost:8787/dashboard`):** Overview, Timeline, Graph (Max), Live Feed, Search, Developers, Reviews, Team, Export.
