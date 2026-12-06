# API Keys

Create scoped workspace API keys (`llk_...`) via Dashboard → **Admin → API Keys** or `POST /api-keys` (admin only).
Pass via `X-API-Key: llk_...` or `Authorization: Bearer llk_...`. Keys enforce `ApiKey.scopes`, `expires_at`, `revoked_at`, and owner `UserAccount.is_active`.
Use read-only keys for CI/CLI queries (`lineagelens blame`, `lineagelens report`) and `ingest` keys for outbox sync.
