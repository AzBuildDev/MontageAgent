[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$InputRoot,

    [Parameter(Mandatory = $true)]
    [string]$OutputDatabase,

    [ValidateSet("fast", "balanced", "high")]
    [string]$Detail = "balanced",

    [ValidateSet("fast", "standard", "conflict_review")]
    [string]$ReviewMode = "standard",

    # Private compatibility switch for the historical in-process bridge API.
    # It is intentionally separate from ReviewMode so the user-facing mode
    # enum remains exactly the three selectable modes above.
    [switch]$LegacyFull,

    [string]$MediaFile,

    [string]$SelectionManifest,

    [ValidatePattern('^[0-9a-fA-F]{64}$')]
    [string]$SelectionManifestSha256,

    [int]$MaxVideos,

    [string]$SourceRootId,

    [int]$MaxCohortVideos = 10,

    [long]$MaxCohortCacheBytes = 8589934592,

    [int]$MaxDiscoveredVideos = 10000,

    [int]$ExpectedCount,

    [string]$ModelCacheRoot,

    [switch]$Resume
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent $PSScriptRoot
$PythonExe = Join-Path $ProjectRoot ".venv\python.exe"
$ManifestPath = Join-Path $ProjectRoot "config\windows_runtime.json"
$Manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json

if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Project Python is missing: $PythonExe"
}
if (-not (Test-Path -LiteralPath $InputRoot -PathType Container)) {
    throw "Input root does not exist: $InputRoot"
}
if ($MaxVideos -lt 0) {
    throw "MaxVideos cannot be negative"
}
if ($MediaFile -and $SelectionManifest) {
    throw "MediaFile and SelectionManifest are mutually exclusive"
}
if ($MaxVideos -gt 0 -and $SelectionManifest) {
    throw "MaxVideos and SelectionManifest are mutually exclusive"
}
if ($SelectionManifest -and -not (Test-Path -LiteralPath $SelectionManifest -PathType Leaf)) {
    throw "Selection manifest does not exist: $SelectionManifest"
}
if ($SelectionManifest -and -not $SelectionManifestSha256) {
    throw "SelectionManifestSha256 is required with SelectionManifest"
}
if ($SelectionManifestSha256 -and -not $SelectionManifest) {
    throw "SelectionManifest is required with SelectionManifestSha256"
}
if ($MaxDiscoveredVideos -le 0) {
    throw "MaxDiscoveredVideos must be positive"
}
if ($ExpectedCount -lt 0) {
    throw "ExpectedCount cannot be negative"
}
if ($LegacyFull -and $PSBoundParameters.ContainsKey("ReviewMode")) {
    throw "LegacyFull cannot be combined with ReviewMode"
}

$MaxEdge = [int]$Manifest.detail_max_edges.$Detail
$HasExplicitModelCacheRoot = [bool]$ModelCacheRoot
if ($ModelCacheRoot) {
    if (-not (Test-Path -LiteralPath $ModelCacheRoot -PathType Container)) {
        throw "Model cache root does not exist: $ModelCacheRoot"
    }
    $ModelCacheRoot = (Resolve-Path -LiteralPath $ModelCacheRoot).Path
} else {
    # Preserve the historical direct-script behavior when no cache root is
    # supplied by an installed desktop bridge.
    $ModelCacheRoot = Join-Path $ProjectRoot "models"
}
$env:HF_HOME = $ModelCacheRoot
if ($HasExplicitModelCacheRoot) {
    $env:HF_HUB_CACHE = Join-Path $ModelCacheRoot "hub"
    $env:TRANSFORMERS_CACHE = $null
}
$env:HF_HUB_OFFLINE = "1"
$env:TRANSFORMERS_OFFLINE = "1"
$env:NATIVE_VIDEO_QUANTIZATION = "4bit"
$env:NATIVE_VIDEO_QWEN_MAX_VIDEO_PIXELS = [string]$Manifest.qwen_video_max_pixels
$env:PYTHONUTF8 = "1"
$env:TOKENIZERS_PARALLELISM = "false"
$env:PATH = "$(Join-Path $ProjectRoot '.venv');$(Join-Path $ProjectRoot '.venv\Library\bin');$env:PATH"

$Arguments = @(
    (Join-Path $ProjectRoot "scripts\native_video_pipeline.py"),
    "--backend", "cuda",
    "--input", $InputRoot,
    "--output", $OutputDatabase,
    "--primary-model", [string]$Manifest.primary_model.id,
    "--primary-revision", [string]$Manifest.primary_model.revision,
    "--review-model", [string]$Manifest.review_model.id,
    "--review-revision", [string]$Manifest.review_model.revision,
    "--fps", [string]$Manifest.fps,
    "--chunk-seconds", [string]$Manifest.chunk_seconds,
    "--overlap-seconds", [string]$Manifest.overlap_seconds,
    "--max-edge", [string]$MaxEdge,
    "--max-tokens", [string]$Manifest.max_tokens,
    "--temperature", "0",
    "--thinking-mode", "disabled",
    "--max-cohort-videos", [string]$MaxCohortVideos,
    "--max-cohort-cache-bytes", [string]$MaxCohortCacheBytes,
    "--max-discovered-videos", [string]$MaxDiscoveredVideos
)
if ($LegacyFull) {
    $Arguments += "--legacy-full"
} else {
    $Arguments += @("--review-mode", $ReviewMode)
}
if ($SourceRootId) {
    $Arguments += @("--source-root-id", $SourceRootId)
}
if ($MediaFile) {
    $Arguments += @("--media-file", $MediaFile)
}
if ($SelectionManifest) {
    $Arguments += @(
        "--selection-manifest", $SelectionManifest,
        "--selection-manifest-sha256", $SelectionManifestSha256.ToLowerInvariant()
    )
}
if ($MaxVideos -gt 0) {
    $Arguments += @("--max-videos", [string]$MaxVideos)
}
if ($Resume) {
    $Arguments += "--resume"
}

$EffectiveReviewMode = if ($LegacyFull) { "legacy_full" } else { $ReviewMode }
Write-Host ("Running native-video v8: detail={0}, review_mode={1}, max_edge={2}" -f $Detail, $EffectiveReviewMode, $MaxEdge)
Write-Host ("Input: {0}" -f $InputRoot)
Write-Host ("Output: {0}" -f $OutputDatabase)
& $PythonExe @Arguments
if ($LASTEXITCODE -ne 0) {
    throw "native-video pipeline failed with exit code $LASTEXITCODE"
}
$AuditArguments = @(
    (Join-Path $ProjectRoot "scripts\audit_native_video_db.py"),
    $OutputDatabase
)
if ($ExpectedCount -gt 0) {
    $AuditArguments += @("--expected-count", [string]$ExpectedCount)
}
& $PythonExe @AuditArguments
if ($LASTEXITCODE -ne 0) {
    throw "database audit failed with exit code $LASTEXITCODE"
}
