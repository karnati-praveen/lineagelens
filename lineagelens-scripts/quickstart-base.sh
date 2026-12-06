#!/usr/bin/env bash
set -euo pipefail
if command -v code >/dev/null 2>&1; then CODE=code
elif command -v code-insiders >/dev/null 2>&1; then CODE=code-insiders
else echo "VS Code CLI not found. Install via Ctrl+P -> ext install karnatipraveen.lineagelens-base"; exit 0; fi
VSIX="${1:-}"
if [[ -n "$VSIX" ]]; then
    [[ -f "$VSIX" ]] || { echo "ERROR: File not found: $VSIX" >&2; exit 1; }
    "$CODE" --install-extension "$VSIX"
else
    "$CODE" --install-extension karnatipraveen.lineagelens-base
fi
echo "LineageLens Base installed! Reload VS Code to activate."
