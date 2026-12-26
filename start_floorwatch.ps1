# One-click launcher for poe2-floorwatch (Windows PowerShell 5.1)
param(
    [int]$MaxAttempts = 30,
    [int]$PollDelayMs = 500,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"

$RootDir = $PSScriptRoot
$BaseUrl = "http://127.0.0.1:8787"
$HealthUrl = "$BaseUrl/api/health"
$PythonExe = Join-Path $RootDir "backend\.venv\Scripts\python.exe"
$RunScript = Join-Path $RootDir "backend\run.py"

function Test-FloorwatchHealth {
    try {
        $resp = Invoke-WebRequest -Uri $HealthUrl -UseBasicParsing -TimeoutSec 2
        if ($resp.StatusCode -eq 200) {
            return $true
        }
        return $false
    } catch {
        return $false
    }
}

$isRunning = Test-FloorwatchHealth

if (-not $isRunning) {
    if (-not (Test-Path $PythonExe)) {
        Write-Error "Virtualenv Python not found at: $PythonExe"
        exit 1
    }
    if (-not (Test-Path $RunScript)) {
        Write-Error "Backend entrypoint not found at: $RunScript"
        exit 1
    }

    Write-Host "Starting poe2-floorwatch backend..."
    Start-Process -FilePath $PythonExe -ArgumentList @($RunScript) -WorkingDirectory $RootDir -WindowStyle Minimized | Out-Null

    $ready = $false
    for ($i = 1; $i -le $MaxAttempts; $i++) {
        Start-Sleep -Milliseconds $PollDelayMs
        if (Test-FloorwatchHealth) {
            $ready = $true
            break
        }
    }

    if (-not $ready) {
        Write-Error "poe2-floorwatch backend did not respond at $HealthUrl after $MaxAttempts attempts."
        exit 1
    }
    Write-Host "poe2-floorwatch backend is ready at $BaseUrl"
} else {
    Write-Host "poe2-floorwatch backend is already running at $BaseUrl"
}

if (-not $NoBrowser) {
    Start-Process $BaseUrl
}
