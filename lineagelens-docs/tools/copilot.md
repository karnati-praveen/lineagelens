# GitHub Copilot

- **Capture level:** Editor-only (`file_diff` for 4+ inserted lines, ~0.35 confidence; no prompt, model, or applied/rejected capture because Copilot routes via proprietary `api.githubcopilot.com`). `gh copilot` CLI and Windsurf proprietary backends share this limitation.
- **Setup:** `code --install-extension karnatipraveen.lineagelens-base`. Optional backend sync in VS Code Settings: `lineagelensBase.backendUrl`, `ingestToken`, `workspaceId`.
