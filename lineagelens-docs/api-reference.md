# LineageLens API Reference

Export the full OpenAPI schema anytime: `python lineagelens-scripts/export-openapi.py` (or visit `/docs` when `APP_ENV != production`).

## Authentication

- All endpoints except `/health`, `/setup`, `/auth/login`, `/auth/register`, `/auth/sso/callback`, `/invite-accept`, `/leads`, and `/connect/redeem` require `Authorization: Bearer <jwt>` or `X-API-Key: llk_...`.
- Proxy `/ingest` uses `PROXY_STATIC_TOKEN` (`Authorization: Bearer <token>` or `X-Ingest-Token`).

## Core Endpoints

| Group | Key Endpoints | Tier |
|---|---|---|
| **Auth / Setup** | `POST /setup`, `POST /auth/register`, `POST /auth/login`, `POST /auth/refresh`, `POST /auth/logout`, `POST /auth/change-password`, `POST /auth/invite`, `POST /auth/accept-invite` | Lite+ / Plus+ |
| **Ingest** | `POST /ingest`, `POST /ingest/batch`, `WS /ws/capture` | Lite+ |
| **Search & Query** | `POST /search`, `GET /search/facets`, `GET /search/suggest`, `GET /provenance`, `GET /provenance/{uuid}`, `DELETE /provenance/{uuid}`, `POST /provenance/{uuid}/redact` | Lite+ |
| **Explain & Risk** | `POST /explain`, `POST /diff/file/{path}`, `POST /github/check`, `GET /developers`, `POST /insights/dashboard` | Lite+ / Plus+ |
| **Reviews & Collab** | `GET/POST /reviews`, `POST /human-review`, `GET/POST/DELETE /provenance/{uuid}/tags`, `/comments`, `/saved-queries`, `POST /bulk/{delete,tag,export,flag,review}` | Plus+ |
| **Export & Trace** | `GET /export/{json,csv,parquet,audit,agent-trace}`, `POST /import/agent-trace`, `GET/POST /scheduled-reports` | Lite+ / Plus+ |
| **Trust & Integrity** | `GET /integrity/verify`, `POST /integrity/notarize`, `POST /integrity/aibom`, `POST /attestations`, `POST /capsules`, `POST /witness/anchor`, `POST /continuity-drills/run`, `GET/POST /key-registry` | Plus+ |
| **Governance & Recall** | `GET/POST /incidents`, `GET/POST /recall`, `GET /exposure/{id}`, `GET/POST /policies`, `GET/POST /webhooks`, `GET /audit`, `POST /retention/run`, `POST /license/scan`, `POST /agent-actions` | Plus+ / Max |
| **Admin & SSO** | `GET/POST /team`, `GET/POST /workspaces`, `GET/POST /api-keys`, `GET/POST /connect/codes`, `POST /connect/redeem`, `GET/POST /sso/providers`, `GET /auth/sso/login`, `GET /auth/sso/callback` | Plus+ / Max |
| **Lineage & Health** | `GET /lineage/{file,record}`, `GET /health` | Max / All |
