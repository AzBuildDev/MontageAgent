[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Database,

    [Parameter(Mandatory = $true)]
    [string]$SourceDatabase,

    [Parameter(Mandatory = $true)]
    [string]$Selftest,

    [Parameter(Mandatory = $true)]
    [string]$OutputDirectory,

    [Parameter(Mandatory = $true)]
    [string]$MacReferenceRoot,

    [Parameter(Mandatory = $true)]
    [string]$ProjectId,

    [Parameter(Mandatory = $true)]
    [string]$ProjectName,

    [int]$DeliveryVersion = 2,

    [string]$OutputJson
)

$ErrorActionPreference = "Stop"
$WorkspaceRoot = Split-Path -Parent $PSScriptRoot
$BundledPython = Join-Path $WorkspaceRoot ".venv\python.exe"
if (Test-Path -LiteralPath $BundledPython -PathType Leaf) {
    $Python = $BundledPython
}
else {
    $Python = "python"
}

$Builder = Join-Path $PSScriptRoot "build_native_video_retrieval_delivery.py"
$Arguments = @(
    $Builder,
    $Database,
    "--source-database", $SourceDatabase,
    "--selftest", $Selftest,
    "--output-directory", $OutputDirectory,
    "--mac-reference-root", $MacReferenceRoot,
    "--project-id", $ProjectId,
    "--project-name", $ProjectName,
    "--delivery-version", $DeliveryVersion.ToString()
)
if ($OutputJson) {
    $Arguments += @("--output-json", $OutputJson)
}

& $Python @Arguments
if ($LASTEXITCODE -ne 0) {
    throw "Retrieval delivery builder failed with exit code $LASTEXITCODE"
}
