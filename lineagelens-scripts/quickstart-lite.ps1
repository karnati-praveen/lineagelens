# LineageLens Lite - Quick Start (Windows PowerShell)
$ErrorActionPreference = "Stop"
function Write-Step { param([string]$N, [string]$T) Write-Host "`n[$N] $T" -ForegroundColor Cyan }
function Write-Die  { param([string]$T) Write-Host "`n  X  ERROR: $T`n" -ForegroundColor Red; exit 1 }

Write-Step "1/4" "Checking prerequisites"
$null = docker info 2>&1; if ($LASTEXITCODE -ne 0) { Write-Die "Docker Desktop is not running or not installed." }
$ComposeBin = "docker"; $ComposeArgs = @("compose")
$null = docker compose version 2>&1
if ($LASTEXITCODE -ne 0) {
    $null = docker-compose --version 2>&1
    if ($LASTEXITCODE -eq 0) { $ComposeBin = "docker-compose"; $ComposeArgs = @() } else { Write-Die "Docker Compose not found." }
}

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DeployDir = @((Join-Path $ScriptDir "lineagelens-deploy"), (Join-Path (Split-Path -Parent $ScriptDir) "lineagelens-deploy")) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $DeployDir) { Write-Die "Cannot find lineagelens-deploy." }
$EnvFile = Join-Path $DeployDir ".env"; $ComposeFile = Join-Path $DeployDir "docker-compose.lite.yml"; $DataDir = Join-Path $DeployDir "data"; $ProjectName = "lineagelens"; $BackendUrl = "http://localhost:8787"

Write-Step "2/4" "Setting up configuration"
if (-not (Test-Path $DataDir)) { New-Item -ItemType Directory -Force -Path $DataDir | Out-Null }
if (Test-Path $EnvFile) {
    if (-not ((Get-Content $EnvFile -Raw) -match "(?m)^JWT_SECRET_KEY=.+")) { Write-Die "JWT_SECRET_KEY missing in $EnvFile." }
} else {
    function New-RandomHex([int]$ByteCount) {
        $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create(); $bytes = New-Object byte[] $ByteCount
        $rng.GetBytes($bytes); $rng.Dispose(); return ($bytes | ForEach-Object { $_.ToString("x2") }) -join ""
    }
    $envContent = "JWT_SECRET_KEY=$(New-RandomHex 48)`r`nJWT_REFRESH_SECRET_KEY=$(New-RandomHex 48)`r`nPROXY_INGEST_TOKEN=$(New-RandomHex 32)`r`n# EXPLAIN_LLM_API_KEY=sk-...`r`n"
    [System.IO.File]::WriteAllText($EnvFile, $envContent, (New-Object System.Text.UTF8Encoding($false)))
}

Write-Step "3/4" "Starting LineageLens"
& $ComposeBin @ComposeArgs --project-name $ProjectName -f $ComposeFile --env-file $EnvFile up -d --build
if ($LASTEXITCODE -ne 0) { Write-Die "docker compose up failed." }
$Ready = $false
for ($w = 0; $w -lt 90; $w += 3) {
    Start-Sleep -Seconds 3
    try { if ((Invoke-WebRequest -Uri "$BackendUrl/health" -UseBasicParsing -TimeoutSec 5 -EA SilentlyContinue).StatusCode -eq 200) { $Ready = $true; break } } catch {}
}
if (-not $Ready) { & $ComposeBin @ComposeArgs --project-name $ProjectName -f $ComposeFile logs --tail 30; Write-Die "LineageLens did not respond within 90s." }

Write-Step "4/4" "Opening setup wizard"
Write-Host "  Setup: $BackendUrl/setup | DB: $DataDir\lineagelens.db" -ForegroundColor Green
Start-Process "$BackendUrl/setup"
