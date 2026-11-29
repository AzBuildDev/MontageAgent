[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$BundleRoot,

    [Parameter(Mandatory = $true)]
    [string]$ModelId,

    [Parameter(Mandatory = $true)]
    [string]$ModelRevision,

    [Parameter(Mandatory = $true)]
    [string[]]$ProcessorPath
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$BundledPython = Join-Path $ProjectRoot ".venv\python.exe"
if (Test-Path -LiteralPath $BundledPython -PathType Leaf) {
    $Python = $BundledPython
}
else {
    $Python = "python"
}

$Arguments = @(
    (Join-Path $PSScriptRoot "lock_retrieval_model_bundle.py"),
    $BundleRoot,
    "--model-id", $ModelId,
    "--model-revision", $ModelRevision
)
foreach ($Path in $ProcessorPath) {
    $Arguments += @("--processor-path", $Path)
}

& $Python @Arguments
if ($LASTEXITCODE -ne 0) {
    throw "Retrieval model bundle locking failed with exit code $LASTEXITCODE"
}
