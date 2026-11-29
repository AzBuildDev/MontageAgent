param(
    [Parameter(Mandatory = $true)]
    [string]$Database,

    [Parameter(Mandatory = $true)]
    [string]$Contract,

    [Parameter(Mandatory = $true)]
    [string]$Canaries,

    [Parameter(Mandatory = $true)]
    [string]$ModelBundleLock,

    [Parameter(Mandatory = $true)]
    [ValidateSet("cuda", "cpu", "mps")]
    [string]$Device,

    [Parameter(Mandatory = $true)]
    [string]$OutputJson,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedBundleSha256,

    [ValidateSet("float32", "float16", "bfloat16")]
    [string]$Dtype
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $ProjectRoot ".venv\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    $Python = "python"
}

$ArgsList = @(
    (Join-Path $ProjectRoot "scripts\run_native_video_retrieval_selftest.py"),
    $Database,
    "--contract", $Contract,
    "--canaries", $Canaries,
    "--model-bundle-lock", $ModelBundleLock,
    "--device", $Device,
    "--output-json", $OutputJson,
    "--expected-bundle-sha256", $ExpectedBundleSha256
)
if ($Dtype) {
    $ArgsList += @("--dtype", $Dtype)
}

& $Python @ArgsList
exit $LASTEXITCODE
