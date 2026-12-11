# Lightweight Adapters

LineageLens supports four operating profiles:

- `base`: records are stored locally as an encrypted JSON file. No backend or services required.
- `lite`: two Docker containers (backend + proxy) with SQLite storage. No Postgres required.
- `plus`: shared backend with PostgreSQL, no Neo4j or vector search.
- `max`: full backend with PostgreSQL, Neo4j graph lineage, and vector search.

The lightweight adapter boundary is for tools that can identify an insertion event without depending on any editor API. Use it when you want to create provenance from a CLI, a script, a CI job, a manual reviewer flow, or any non-editor environment.

## Recommended Shape

The shared backend normalizer accepts both the full provenance record shape and a smaller event payload. At minimum, provide:

- `eventId`
- `timestampIso`
- `filePath`
- `fileUri`
- `languageId`
- `insertedText`

Helpful optional fields include:

- `workspaceHint`
- `gitBranch`
- `insertedChunks`
- `contextSnapshot`
- `captureStatus`
- `promptStatus`
- `requestUuid`
- `fullPromptMessages`
- `rawModelResponse`
- `rawModelResponseBase64`
- `agentContext`

If the payload only contains the inserted code diff, the backend will normalize it as file-diff provenance when there is no prompt or response evidence.

## Example JSON Payload (`POST /ingest`)

```json
{
  "eventId": "550e8400-e29b-41d4-a716-446655440000",
  "timestampIso": "2026-06-01T12:00:00Z",
  "filePath": "src/example.ts",
  "fileUri": "file:///workspace/src/example.ts",
  "languageId": "typescript",
  "insertedText": "const answer = 42;",
  "promptStatus": "not-captured",
  "captureStatus": "file_diff"
}
```

The backend normalizer accepts this shape directly without any editor-specific adapter code.

## Backend Behavior

In `plus` mode:

- Neo4j startup is optional.
- Search falls back to keyword matching when vector search is disabled.
- Ingest responses include warnings when graph lineage is unavailable.

In `max` mode:

- Neo4j lineage is initialized at startup.
- Vector search is enabled.
- The same ingest contract still works, but more features are available.
