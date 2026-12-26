#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Convenience wrapper for the read-only PoE2 FloorWatch debug & agentic CLI.
.EXAMPLE
    .\floorwatch.ps1 doctor
    .\floorwatch.ps1 feed --min-tier 1 --json --compact
    .\floorwatch.ps1 inspect 41a69d0f --rescore
#>
$ErrorActionPreference = 'Stop'
$PythonExe = Join-Path $PSScriptRoot 'backend\.venv\Scripts\python.exe'
$CliScript = Join-Path $PSScriptRoot 'backend\cli.py'

if (-not (Test-Path -LiteralPath $PythonExe)) {
    Write-Error "FloorWatch venv Python not found at $PythonExe"
    exit 1
}

& $PythonExe $CliScript @args
exit $LASTEXITCODE
