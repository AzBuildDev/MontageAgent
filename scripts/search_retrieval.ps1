param(
    [Parameter(Mandatory = $true)]
    [string]$Database,

    [Parameter(Mandatory = $true)]
    [string]$Contract,

    [Parameter(Mandatory = $true)]
    [string]$ModelBundleLock,

    [Parameter(Mandatory = $true)]
    [ValidateSet("cuda", "cpu", "mps")]
    [string]$Device,

    [Parameter(Mandatory = $true)]
    [string]$Query,

    [Parameter(Mandatory = $true)]
    [string]$ExpectedBundleSha256,

    [ValidateSet("float32", "float16", "bfloat16")]
    [string]$Dtype,

    [int]$TopK = 10,
    [string]$OutputJson
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$Python = Join-Path $ProjectRoot ".venv\python.exe"
if (-not (Test-Path -LiteralPath $Python)) {
    $Python = "python"
}

$ArgsList = @(
    (Join-Path $ProjectRoot "scripts\search_native_video_retrieval.py"),
    $Database,
    "--contract", $Contract,
    "--model-bundle-lock", $ModelBundleLock,
    "--device", $Device,
    "--query", $Query,
    "--top-k", $TopK,
    "--expected-bundle-sha256", $ExpectedBundleSha256
)
if ($Dtype) {
    $ArgsList += @("--dtype", $Dtype)
}
if ($OutputJson) {
    $ArgsList += @("--output-json", $OutputJson)
}

& $Python @ArgsList
exit $LASTEXITCODE
