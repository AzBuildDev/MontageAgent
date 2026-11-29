param(
    [Parameter(Mandatory = $true)]
    [string]$Database,

    [Parameter(Mandatory = $true)]
    [string]$OutputDatabase,

    [string]$OutputDir,
    [string]$SourceRootOverride,
    [switch]$Resume,
    [string]$OutputJson
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $ProjectRoot ".venv\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    $Python = "python"
}

$ArgsList = @(
    (Join-Path $ProjectRoot "scripts\build_native_video_editing_index.py"),
    $Database,
    "--output-database",
    $OutputDatabase
)
if ($OutputDir) {
    $ArgsList += @("--output-dir", $OutputDir)
}
if ($SourceRootOverride) {
    $ArgsList += @("--source-root-override", $SourceRootOverride)
}
if ($Resume) {
    $ArgsList += "--resume"
}
if ($OutputJson) {
    $ArgsList += @("--output-json", $OutputJson)
}

& $Python @ArgsList
exit $LASTEXITCODE
