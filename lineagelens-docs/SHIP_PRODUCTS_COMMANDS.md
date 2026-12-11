# Ship Commands

Exact commands to build and ship each LineageLens tier from the repo root.

## 1. Common verification

Run these before shipping any mode:

```powershell
# Base extension
Push-Location lineagelens-base-extension
npm ci
npm run typecheck
npm run build
npm test
Pop-Location

# CLI
Push-Location lineagelens-cli
npm ci
npm test
Pop-Location

# Backend + Proxy + MCP (with Python venv active)
npm run native:test
```

## 2. LineageLens Base

Packages the `karnatipraveen.lineagelens-base` VS Code extension as a `.vsix`:

```powershell
npm run ship:base
```

Direct script alternative:

```powershell
powershell -ExecutionPolicy Bypass -File .\lineagelens-scripts\package-base.ps1
```

Output:
- `lineagelens-releases\base\lineagelens-base-<version>.vsix`

## 3. LineageLens Lite

```powershell
docker compose -f .\lineagelens-deploy\docker-compose.lite.yml config
npm run ship:lite
```

Direct script alternative:

```powershell
powershell -ExecutionPolicy Bypass -File .\lineagelens-scripts\package-lite.ps1
```

Output:
- `lineagelens-releases\lite\lineagelens-lite-<version>.zip`

## 4. LineageLens Plus

```powershell
Copy-Item .\lineagelens-deploy\.env.plus.example .\lineagelens-deploy\.env
docker compose -f .\lineagelens-deploy\docker-compose.plus.yml --env-file .\lineagelens-deploy\.env config
npm run ship:plus
```

Direct script alternative:

```powershell
powershell -ExecutionPolicy Bypass -File .\lineagelens-scripts\package-plus.ps1
```

Bring LineageLens Plus up locally:

```powershell
docker compose -f .\lineagelens-deploy\docker-compose.plus.yml --env-file .\lineagelens-deploy\.env up -d
Invoke-RestMethod http://127.0.0.1:8787/health
```

Output:
- `lineagelens-releases\plus\lineagelens-plus-<version>.zip`

## 5. LineageLens Max

```powershell
Copy-Item .\lineagelens-deploy\.env.max.example .\lineagelens-deploy\.env
docker compose -f .\lineagelens-deploy\docker-compose.max.yml --env-file .\lineagelens-deploy\.env config
npm run ship:max
```

Direct script alternative:

```powershell
powershell -ExecutionPolicy Bypass -File .\lineagelens-scripts\package-max.ps1
```

Bring LineageLens Max up locally:

```powershell
docker compose -f .\lineagelens-deploy\docker-compose.max.yml --env-file .\lineagelens-deploy\.env up -d
Invoke-RestMethod http://127.0.0.1:8787/health
```

Output:
- `lineagelens-releases\max\lineagelens-max-<version>.zip`

## 6. Optional publish step

To publish the Base extension to the VS Code Marketplace:

```powershell
Push-Location lineagelens-base-extension
npx @vscode/vsce publish
Pop-Location
```

## 7. Health expectations

Expected `GET /health` mode values (non-production loopback):

- LineageLens Lite: `"productMode": "lite"`, `"backendMode": "solo"`
- LineageLens Plus: `"productMode": "plus"`, `"backendMode": "team"`
- LineageLens Max: `"productMode": "max"`, `"backendMode": "enterprise"`
