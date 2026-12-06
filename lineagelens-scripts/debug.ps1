[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$deployDir = @((Join-Path $scriptDir 'lineagelens-deploy'), (Join-Path (Split-Path -Parent $scriptDir) 'lineagelens-deploy')) | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $deployDir) { throw 'Cannot find lineagelens-deploy directory.' }
$envFile = Join-Path $deployDir '.env'; $backendUrl = 'http://localhost:8787'; $failedSteps = New-Object System.Collections.Generic.List[string]
if (Test-Path (Join-Path $deployDir 'docker-compose.plus.yml')) { $bundleMode = 'team'; $composeFile = Join-Path $deployDir 'docker-compose.plus.yml'; $projectName = 'lineagelens-plus' }
elseif (Test-Path (Join-Path $deployDir 'docker-compose.max.yml')) { $bundleMode = 'enterprise'; $composeFile = Join-Path $deployDir 'docker-compose.max.yml'; $projectName = 'lineagelens-max' }
else { throw "Could not detect Plus or Max bundle under $deployDir." }
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw 'Docker is not available.' }
try { & docker compose version | Out-Null; $script:useComposeV2 = $true } catch { if (Get-Command docker-compose -ErrorAction SilentlyContinue) { $script:useComposeV2 = $false } else { throw 'Docker Compose is not available.' } }

function Invoke-Compose { param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Arguments) if ($script:useComposeV2) { & docker compose --project-name $projectName -f $composeFile --env-file $envFile @Arguments } else { & 'docker-compose' --project-name $projectName -f $composeFile --env-file $envFile @Arguments } }
function Invoke-NativeCommand { param([scriptblock]$Command) & $Command; if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw "Command exited with $LASTEXITCODE" } }
function Invoke-Check {
    param([string]$Label, [scriptblock]$Action)
    Write-Host "`n==> $Label" -ForegroundColor Cyan
    try { & $Action; Write-Host "  PASS $Label" -ForegroundColor Green }
    catch { $script:failedSteps.Add($Label) | Out-Null; Write-Host "  FAIL $Label`n    $_" -ForegroundColor Red }
}
function Test-Health {
    param([string]$ServiceName, [int]$TimeoutSeconds)
    for ($e = 0; $e -le $TimeoutSeconds; $e += 3) {
        $cid = Invoke-Compose ps -q $ServiceName 2>$null
        if ($cid) {
            try { $h = docker inspect --format '{{.State.Health.Status}}' $cid 2>$null } catch { $h = 'unknown' }
            if ($h -eq 'healthy') { return $true }
        }
        Start-Sleep -Seconds 3
    }
    return $false
}

Write-Host "`nLineageLens $bundleMode bundle debug" -ForegroundColor White
Invoke-Check 'bundle files' { if (-not (Test-Path $composeFile)) { throw "Missing $composeFile" }; if (-not (Test-Path $envFile)) { throw "Missing $envFile" } }
Invoke-Check 'prerequisites' { if (-not (Get-Command docker -EA SilentlyContinue)) { throw 'docker not found' }; if (-not (Get-Command curl -EA SilentlyContinue)) { throw 'curl not found' }; if (-not (Get-Command python -EA SilentlyContinue) -and -not (Get-Command py -EA SilentlyContinue)) { throw 'python not found' } }
Invoke-Check 'required env keys' {
    $req = @('POSTGRES_PASSWORD', 'JWT_SECRET_KEY', 'JWT_REFRESH_SECRET_KEY') + ($(if ($bundleMode -eq 'enterprise') { @('NEO4J_PASSWORD') } else { @() }))
    $miss = $req | Where-Object { -not (Select-String -Path $envFile -Pattern "^$([regex]::Escape($_))=" -Quiet) }
    if ($miss) { throw "Missing env keys: $($miss -join ', ')" }
}
Invoke-Check 'compose config' { Invoke-NativeCommand { Invoke-Compose config } }
Invoke-Check 'start database services' { Invoke-NativeCommand { if ($bundleMode -eq 'team') { Invoke-Compose up -d --build postgres } else { Invoke-Compose up -d --build postgres neo4j } } }
Invoke-Check 'postgres healthy' { if (-not (Test-Health -ServiceName 'postgres' -TimeoutSeconds 60)) { throw 'postgres did not become healthy' } }
if ($bundleMode -eq 'enterprise') { Invoke-Check 'neo4j healthy' { if (-not (Test-Health -ServiceName 'neo4j' -TimeoutSeconds 120)) { throw 'neo4j did not become healthy' } } }
foreach ($cmd in @('heads', 'current', 'upgrade head')) { Invoke-Check "alembic $cmd" { Invoke-NativeCommand { Invoke-Compose run --rm --no-deps --build backend alembic @($cmd.Split(' ')) } } }
Invoke-Check 'start backend' { Invoke-NativeCommand { Invoke-Compose up -d --build backend } }
Invoke-Check 'backend healthy' {
    $ok = $false
    for ($i = 0; $i -lt 20; $i++) { try { Invoke-RestMethod -Uri "$backendUrl/health" -TimeoutSec 5 | Out-Null; $ok = $true; break } catch { Start-Sleep -Seconds 3 } }
    if (-not $ok) { throw 'backend health check failed' }
}
if ($failedSteps.Count -gt 0) {
    foreach ($svc in ($(if ($bundleMode -eq 'enterprise') { @('postgres', 'neo4j', 'backend') } else { @('postgres', 'backend') }))) {
        Write-Host "`n  recent logs for ${svc}:" -ForegroundColor DarkYellow; try { Invoke-Compose logs --tail 20 $svc } catch {}
    }
    Write-Host "`nFailed checks:" -ForegroundColor Red; $failedSteps | ForEach-Object { Write-Output "  - $_" }; exit 1
}
Write-Host "`nAll checks passed." -ForegroundColor Green; exit 0
