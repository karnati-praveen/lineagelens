#!/usr/bin/env bash
set -euo pipefail
if [[ "$OSTYPE" == "msys" || "$OSTYPE" == "cygwin" || -n "${APPDATA:-}" ]]; then
    STORAGE_DIR="${APPDATA}/Code/User/globalStorage/karnatipraveen.lineagelens-base"
elif [[ "$OSTYPE" == "darwin"* ]]; then
    STORAGE_DIR="$HOME/Library/Application Support/Code/User/globalStorage/karnatipraveen.lineagelens-base"
else
    STORAGE_DIR="$HOME/.config/Code/User/globalStorage/karnatipraveen.lineagelens-base"
fi
CAPTURES_FILE="$STORAGE_DIR/captures.json"
[[ -f "$CAPTURES_FILE" ]] || { echo "No captures found at $CAPTURES_FILE."; exit 0; }
read -r -p "Delete all captures at $CAPTURES_FILE? [y/N] " confirm
[[ "$confirm" =~ ^[Yy]$ ]] && { rm -f "$CAPTURES_FILE"; echo "All captures cleared. Reload VS Code."; } || echo "Cancelled."
