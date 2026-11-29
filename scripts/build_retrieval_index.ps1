param(
    [Parameter(Mandatory = $true)]
    [string]$Database,

    [Parameter(Mandatory = $true)]
    [string]$OutputDatabase,

    [switch]$Resume,
    [switch]$FakeVectorsForTesting,
    [int]$FakeEmbeddingDim = 8,
    [string]$OutputJson
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $ProjectRoot ".venv\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    $Python = "python"
}

$ArgsList = @(
    (Join-Path $ProjectRoot "scripts\build_native_video_retrieval_index.py"),
    $Database,
    "--output-database",
    $OutputDatabase
)
if ($Resume) {
    $ArgsList += "--resume"
}
if ($FakeVectorsForTesting) {
    $ArgsList += "--fake-vectors-for-testing"
}
if ($FakeEmbeddingDim -ne 8) {
    $ArgsList += @("--fake-embedding-dim", $FakeEmbeddingDim)
}
if ($OutputJson) {
    $ArgsList += @("--output-json", $OutputJson)
}

& $Python @ArgsList
exit $LASTEXITCODE
