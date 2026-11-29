[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet(
        "Create", "Preflight", "Enqueue", "Run", "Pause", "Resume",
        "Cancel", "Status", "Quality", "Deliver", "Serve"
    )]
    [string]$Action,

    [string]$ProjectDirectory,
    [string]$ProjectDatabase,
    [string]$Name,
    [string]$MediaRoot,
    [string]$SemanticDatabase,
    [string]$OutputRoot,
    [ValidateSet("fast", "balanced", "high")]
    [string]$Detail = "balanced",
    [int]$MaxVideos,
    [switch]$FullDecode,
    [int]$Port = 8765
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $ProjectRoot ".venv\python.exe"
if (-not (Test-Path -LiteralPath $PythonExe)) {
    $PythonExe = (Get-Command python -ErrorAction Stop).Source
}
$Controller = Join-Path $PSScriptRoot "native_video_production.py"

if ($Action -eq "Create") {
    foreach ($Required in @("ProjectDirectory", "Name", "MediaRoot", "SemanticDatabase")) {
        if (-not (Get-Variable -Name $Required -ValueOnly)) {
            throw "$Required is required for Create"
        }
    }
    $Arguments = @(
        $Controller, "create",
        "--project-directory", $ProjectDirectory,
        "--name", $Name,
        "--media-root", $MediaRoot,
        "--semantic-database", $SemanticDatabase,
        "--semantic-database-mode", "auto",
        "--detail-profile", $Detail
    )
    if ($OutputRoot) {
        $Arguments += @("--output-root", $OutputRoot)
    }
} else {
    if (-not $ProjectDatabase) {
        throw "ProjectDatabase is required for $Action"
    }
    switch ($Action) {
        "Preflight" {
            $Arguments = @($Controller, "preflight", "--project-db", $ProjectDatabase)
            if ($FullDecode) { $Arguments += "--full-decode" }
            if ($MaxVideos -gt 0) { $Arguments += @("--max-videos", [string]$MaxVideos) }
        }
        "Enqueue" {
            $Arguments = @($Controller, "enqueue", "--project-db", $ProjectDatabase)
        }
        "Run" {
            $Arguments = @($Controller, "run-queue", "--project-db", $ProjectDatabase)
        }
        "Pause" {
            $Arguments = @($Controller, "control", "--project-db", $ProjectDatabase, "--state", "paused")
        }
        "Resume" {
            $Arguments = @($Controller, "control", "--project-db", $ProjectDatabase, "--state", "running")
        }
        "Cancel" {
            $Arguments = @($Controller, "control", "--project-db", $ProjectDatabase, "--state", "cancelled")
        }
        "Status" {
            $Arguments = @($Controller, "status", "--project-db", $ProjectDatabase)
        }
        "Quality" {
            $Arguments = @($Controller, "quality", "--project-db", $ProjectDatabase)
        }
        "Deliver" {
            $Arguments = @($Controller, "deliver", "--project-db", $ProjectDatabase)
        }
        "Serve" {
            & $PythonExe (Join-Path $PSScriptRoot "native_video_workbench.py") `
                --project-db $ProjectDatabase --port $Port
            exit $LASTEXITCODE
        }
    }
}

& $PythonExe @Arguments
exit $LASTEXITCODE
