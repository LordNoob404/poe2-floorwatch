# Sign PoE2 FloorWatch Firefox extension as unlisted via Mozilla AMO (Windows PowerShell 5.1)
param(
    [string]$EnvFile = "C:\Users\Lord\.config\poe2-floorwatch\amo.env",
    [string]$SourceDir = (Join-Path $PSScriptRoot "extension"),
    [string]$ArtifactsDir = (Join-Path $PSScriptRoot "web-ext-artifacts"),
    [int]$ApprovalTimeoutMs = 180000,
    [switch]$LintOnly
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $SourceDir)) {
    Write-Error "Extension source directory not found: $SourceDir"
    exit 1
}

Write-Host "Running web-ext lint..."
npx --yes web-ext lint --source-dir $SourceDir --ignore-files "tests/**"
if ($LASTEXITCODE -ne 0) {
    Write-Error "web-ext lint failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}

if ($LintOnly) {
    Write-Host "Lint passed (-LintOnly specified; skipping signing)."
    exit 0
}

if (-not (Test-Path $EnvFile)) {
    Write-Error "AMO credentials file not found: $EnvFile"
    exit 1
}

$creds = @{}
foreach ($line in Get-Content -Path $EnvFile -Encoding UTF8) {
    $trimmed = $line.Trim()
    if (-not $trimmed -or $trimmed.StartsWith("#")) {
        continue
    }
    $eq = $trimmed.IndexOf("=")
    if ($eq -gt 0) {
        $k = $trimmed.Substring(0, $eq).Trim()
        $v = $trimmed.Substring($eq + 1).Trim()
        $creds[$k] = $v
    }
}

if (-not $creds["AMO_JWT_ISSUER"] -or -not $creds["AMO_JWT_SECRET"]) {
    Write-Error "AMO_JWT_ISSUER or AMO_JWT_SECRET missing in $EnvFile"
    exit 1
}

New-Item -ItemType Directory -Force -Path $ArtifactsDir | Out-Null

$prevKey = $env:WEB_EXT_API_KEY
$prevSecret = $env:WEB_EXT_API_SECRET
try {
    $env:WEB_EXT_API_KEY = $creds["AMO_JWT_ISSUER"]
    $env:WEB_EXT_API_SECRET = $creds["AMO_JWT_SECRET"]

    Write-Host "Submitting extension for unlisted AMO signing..."
    npx --yes web-ext sign `
        --channel=unlisted `
        --source-dir $SourceDir `
        --artifacts-dir $ArtifactsDir `
        --ignore-files "tests/**" `
        --approval-timeout $ApprovalTimeoutMs
    $signExit = $LASTEXITCODE
} finally {
    $env:WEB_EXT_API_KEY = $prevKey
    $env:WEB_EXT_API_SECRET = $prevSecret
}

if ($signExit -ne 0) {
    exit $signExit
}

$xpis = Get-ChildItem -Path $ArtifactsDir -Filter "*.xpi" | Sort-Object LastWriteTime -Descending
if ($xpis) {
    Write-Host "Signed artifact ready: $($xpis[0].FullName)"
}
