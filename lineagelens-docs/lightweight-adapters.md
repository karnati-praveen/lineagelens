# Lightweight Adapters Contract

Editor-free or hook-based producers send JSON events to `POST /ingest` (or `POST /ingest/batch`).
Required fields: `filePath` (string) and `insertedCode` (or `insertedText`).
Recommended fields: `uuid`, `timestampIso`, `workspaceId`, `modelName`, `promptMessages`, `cursorLine`, `captureStatus` (`full` | `metadata_only` | `tunnel_only` | `file_diff`), and `source` (`toolName`, `adapterName`, `sessionId`, `evidence`).
`ingest_normalizer.py` normalizes legacy/snake/camel payloads into `lineagelens.provenance-event.v1`.
