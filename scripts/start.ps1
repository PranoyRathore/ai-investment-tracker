# Starts the system: checks that Postgres answers, applies any new migrations, then starts
# the ingestion worker and the web app in their own windows.
#
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\start.ps1 -NoWorker
#
# Windows Task Scheduler can run this at login.

param(
    [switch]$NoWorker,
    [switch]$NoApi,
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"
Set-Location $root

$service = Get-Service -Name "postgresql-x64-18" -ErrorAction SilentlyContinue
if ($null -eq $service) {
    Write-Warning "The postgresql-x64-18 service wasn't found; assuming Postgres runs elsewhere."
} elseif ($service.Status -ne "Running") {
    Write-Host "Starting the postgresql-x64-18 service..."
    Start-Service -Name "postgresql-x64-18"
}

Write-Host "Checking that Postgres answers and applying migrations..."
& $python -m agentic_ai.database.connection
if ($LASTEXITCODE -ne 0) {
    Write-Error "Postgres didn't answer or a migration failed. Check DATABASE_URL in .env and the service."
}

if (-not $NoWorker) {
    Write-Host "Starting the ingestion worker (logs\ingestion.log)..."
    Start-Process -FilePath $python -ArgumentList "-m", "agentic_ai.ingestion.watch" -WorkingDirectory $root
}

if (-not $NoApi) {
    Write-Host "Starting the web app at http://localhost:$Port ..."
    Start-Process -FilePath $python -ArgumentList "-m", "uvicorn", "agentic_ai.api.main:app", "--port", "$Port" -WorkingDirectory $root
}
