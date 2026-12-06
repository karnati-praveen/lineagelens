# Deployment Guide

## 1. Zero-Server (Recommended Start)
```bash
npx lineagelens-cli init
```
Captures prompt + model via agent hooks into `git notes` (`refs/notes/agent-trace`) and adds `.github/workflows/lineagelens-pr-review.yml`.

## 2. Docker Compose (Lite / Plus / Max)
```bash
bash lineagelens-scripts/quickstart-lite.sh   # SQLite + proxy
bash lineagelens-scripts/quickstart-plus.sh   # PostgreSQL + proxy
bash lineagelens-scripts/quickstart-max.sh    # PostgreSQL + pgvector + Neo4j + proxy
```
Compose files and `.env.*.example` live in `lineagelens-deploy/`.

## 3. Native Python Backend (No Docker)
```powershell
npm run native:plus   # or native:max
```
Requires Python 3.11+, `pip install -r lineagelens-backend/requirements.txt`, and `JWT_SECRET_KEY` / `JWT_REFRESH_SECRET_KEY`.

## 4. Kubernetes / Helm (Max)
Manifests and Helm chart live in `lineagelens-k8s/` (`base/` Kustomize + `helm/`). Set `DATABASE_URL`, `JWT_SECRET_KEY`, `JWT_REFRESH_SECRET_KEY`, `PROXY_INGEST_TOKEN`, and `PROXY_CONNECT_TOKEN` in Secrets before applying.
