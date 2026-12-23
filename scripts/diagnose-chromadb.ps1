# diagnose-chromadb.ps1
# Runs scripts/diagnose_chromadb.py inside the image against the live data volume
# (defaults: docker\defaults.env, rag-mcp:latest and rag-mcp-data). Safe to run while the MCP server / Kiro is
# using the same volume (read-only checks; the per-collection probe runs in
# throwaway subprocesses so a crash there doesn't affect your running server).
#
# Usage:
#   .\scripts\diagnose-chromadb.ps1                                   # full scan, all projects
#   .\scripts\diagnose-chromadb.ps1 -Project project_A
#   .\scripts\diagnose-chromadb.ps1 -SkipProbe                        # fast, skips count/query checks
#   .\scripts\diagnose-chromadb.ps1 -Volume my-rag-data -Image my-rag:latest  # another volume / image

param(
    [string]$Project = "",
    [switch]$SkipProbe,
    [string]$Volume = "",   # empty = DATA_VOLUME from docker\defaults.env
    [string]$Image = ""     # empty = IMAGE_NAME:IMAGE_TAG from docker\defaults.env
)

# Default image and data volume names: docker\defaults.env (KEY=VALUE lines).
function Read-DeploymentDefaults([string]$path) {
    $values = @{}
    if (-not (Test-Path $path)) {
        Write-Error "Deployment names not found: $path"
        exit 1
    }
    foreach ($line in Get-Content $path) {
        if ($line -match '^\s*#' -or $line -notmatch '=') { continue }
        $key, $value = $line -split '=', 2
        $values[$key.Trim()] = $value.Trim()
    }
    return $values
}

$defaults = Read-DeploymentDefaults (Join-Path $PSScriptRoot "..\docker\defaults.env")
if (-not $Volume) { $Volume = $defaults['DATA_VOLUME'] }
if (-not $Image)  { $Image = "$($defaults['IMAGE_NAME']):$($defaults['IMAGE_TAG'])" }

$scriptDir = $PSScriptRoot
$scriptPath = Join-Path $scriptDir "diagnose_chromadb.py"

if (-not (Test-Path $scriptPath)) {
    Write-Error "diagnose_chromadb.py not found next to this script at $scriptPath"
    exit 1
}

$dockerArgs = @(
    "run", "--rm",
    "-v", "${Volume}:/app/data",
    "-v", "${scriptPath}:/tmp/diagnose_chromadb.py:ro",
    $Image,
    "python", "/tmp/diagnose_chromadb.py"
)

if ($Project) {
    $dockerArgs += @("--project", $Project)
}
if ($SkipProbe) {
    $dockerArgs += "--skip-probe"
}

Write-Host "[diagnose] Running against volume '$Volume' using image '$Image'..."
& docker @dockerArgs
$exitCode = $LASTEXITCODE

if ($exitCode -eq 0) {
    Write-Host "`n[diagnose] Done - no issues found." -ForegroundColor Green
} else {
    Write-Host "`n[diagnose] Done - issues were found, see output above." -ForegroundColor Yellow
}

exit $exitCode
