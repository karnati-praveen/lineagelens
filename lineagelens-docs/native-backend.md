# Native Python Backend

Run LineageLens Plus or Max without Docker Desktop (requires Python 3.11+, PostgreSQL 16 + pgvector for Plus, plus Neo4j 5 for Max).

1. Create/activate `.venv` at repo root and install `lineagelens-backend/requirements.txt`.
2. Copy `lineagelens-deploy/.env.plus.example` (or `.env.max.example`) to `lineagelens-backend/.env` and configure DB credentials.
3. Run `npm run native:plus`, `npm run native:max`, or `npm run native:test`.
