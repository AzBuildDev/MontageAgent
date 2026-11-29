param(
    [Parameter(Mandatory = $true)]
    [string]$Database,

    [Parameter(Mandatory = $true)]
    [string]$OutputDatabase,

    [Parameter(Mandatory = $true)]
    [string]$BundleLock,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedBundleSha256,

    [string]$SourceRootOverride,
    [string]$Device = "cuda",
    [string]$Dtype,
    [switch]$Resume,
    [string]$OutputJson,
    [string]$OutputContract
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $ProjectRoot ".venv\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    $Python = "python"
}

$ArgsList = @(
    (Join-Path $ProjectRoot "scripts\build_native_video_retrieval_production.py"),
    $Database,
    "--output-database",
    $OutputDatabase,
    "--bundle-lock",
    $BundleLock,
    "--expected-bundle-sha256",
    $ExpectedBundleSha256,
    "--device",
    $Device
)
if ($SourceRootOverride) {
    $ArgsList += @("--source-root-override", $SourceRootOverride)
}
if ($Dtype) {
    $ArgsList += @("--dtype", $Dtype)
}
if ($Resume) {
    $ArgsList += "--resume"
}
if ($OutputJson) {
    $ArgsList += @("--output-json", $OutputJson)
}
if ($OutputContract) {
    $ArgsList += @("--output-contract", $OutputContract)
}

& $Python @ArgsList
exit $LASTEXITCODE
