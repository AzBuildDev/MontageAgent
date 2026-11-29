[CmdletBinding()]
param(
    [string]$Database = "",
    [string]$Contract = "",
    [string]$ModelBundleLock = "",
    [string]$ExpectedBundleSha256 = "",
    [ValidateSet("cuda", "cpu")]
    [string]$Device = "cuda",
    [string]$DataRoot = "",
    [string]$FFplayExe = "",
    [string]$ModelCacheRoot = "",
    [switch]$SkipShortcuts
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$DistributionRoot = Join-Path $ProjectRoot "dist\Native Video Semantic"
$Executable = Join-Path $DistributionRoot "Native Video Semantic.exe"
$Icon = Join-Path $DistributionRoot "Native Video Semantic.ico"
$Config = Join-Path $DistributionRoot "native-video-semantic.ini"
$PythonExe = Join-Path $ProjectRoot ".venv\python.exe"

if (-not (Test-Path -LiteralPath $PythonExe)) {
    throw "Pinned local Python runtime was not found: $PythonExe"
}
if (-not (Test-Path -LiteralPath (Join-Path $ProjectRoot "scripts\native_video_desktop_bridge.py"))) {
    throw "Native desktop bridge was not found."
}

if (-not $Database) {
    throw "Pass -Database with the accepted immutable Retrieval v1 database."
}
if (-not $Database -or -not (Test-Path -LiteralPath $Database)) {
    throw "An accepted Retrieval v1 database is required."
}
$Database = (Resolve-Path -LiteralPath $Database).Path

if (-not $Contract) {
    $Contract = Join-Path (Split-Path -Parent $Database) "RETRIEVAL_CONTRACT.json"
}
if (-not (Test-Path -LiteralPath $Contract)) {
    throw "Retrieval contract was not found: $Contract"
}
$Contract = (Resolve-Path -LiteralPath $Contract).Path

if (-not $ModelBundleLock) {
    throw "Pass -ModelBundleLock with the approved local model bundle lock."
}
if (-not (Test-Path -LiteralPath $ModelBundleLock)) {
    throw "Approved model bundle lock was not found: $ModelBundleLock"
}
$ModelBundleLock = (Resolve-Path -LiteralPath $ModelBundleLock).Path
$BundleLockPayload = Get-Content -LiteralPath $ModelBundleLock -Raw -Encoding UTF8 | ConvertFrom-Json
if (-not $ExpectedBundleSha256) {
    $ExpectedBundleSha256 = [string]$BundleLockPayload.bundle_sha256
}
if ($ExpectedBundleSha256 -notmatch '^[0-9a-fA-F]{64}$') {
    throw "ExpectedBundleSha256 must be a 64-character SHA-256 value."
}
if (-not [string]::Equals($ExpectedBundleSha256, [string]$BundleLockPayload.bundle_sha256, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw "ExpectedBundleSha256 does not match the approved model bundle lock."
}
$BundleVerifier = Join-Path $ProjectRoot "scripts\verify_retrieval_model_bundle.py"
if (-not (Test-Path -LiteralPath $BundleVerifier -PathType Leaf)) {
    throw "Retrieval model bundle verifier was not found: $BundleVerifier"
}
& $PythonExe $BundleVerifier `
    --bundle-lock $ModelBundleLock `
    --contract $Contract `
    --expected-bundle-sha256 $ExpectedBundleSha256.ToLowerInvariant()
if ($LASTEXITCODE -ne 0) {
    throw "Configured ModelBundleLock is not a complete bundle matching the Retrieval v1/v2 contract."
}

if (-not $DataRoot) {
    $DataRoot = Join-Path ([Environment]::GetFolderPath("LocalApplicationData")) "Native Video Semantic"
}
$DataRoot = [System.IO.Path]::GetFullPath($DataRoot)
New-Item -ItemType Directory -Path $DataRoot -Force | Out-Null

if (-not $FFplayExe) {
    $FFplayCommand = Get-Command ffplay.exe -ErrorAction SilentlyContinue
    if ($FFplayCommand) {
        $FFplayExe = [string]$FFplayCommand.Source
    }
}
if ($FFplayExe) {
    if (-not (Test-Path -LiteralPath $FFplayExe)) {
        throw "Configured ffplay executable was not found: $FFplayExe"
    }
    $FFplayExe = (Resolve-Path -LiteralPath $FFplayExe).Path
}

if ($ModelCacheRoot) {
    if (-not (Test-Path -LiteralPath $ModelCacheRoot -PathType Container)) {
        throw "Configured model cache root was not found: $ModelCacheRoot"
    }
    $ModelCacheRoot = (Resolve-Path -LiteralPath $ModelCacheRoot).Path
}

& (Join-Path $ProjectRoot "scripts\build_native_video_semantic_app.ps1") -OutputDirectory $DistributionRoot | Out-Null

function Assert-IniValue([string]$Name, [string]$Value) {
    if ($Value -match "[\r\n]") {
        throw "$Name contains a line break and cannot be written to INI."
    }
}
foreach ($Pair in @{
    ProjectRoot = $ProjectRoot
    PythonExe = $PythonExe
    Database = $Database
    Contract = $Contract
    ModelBundleLock = $ModelBundleLock
    ExpectedBundleSha256 = $ExpectedBundleSha256.ToLowerInvariant()
    Device = $Device
    DataRoot = $DataRoot
    FFplayExe = $FFplayExe
    ModelCacheRoot = $ModelCacheRoot
}.GetEnumerator()) {
    Assert-IniValue ([string]$Pair.Key) ([string]$Pair.Value)
}

$ConfigContent = @(
    "; Native Video Semantic - local-only native desktop configuration",
    "[NativeVideoSemantic]",
    "ProjectRoot=$ProjectRoot",
    "PythonExe=$PythonExe",
    "Database=$Database",
    "Contract=$Contract",
    "ModelBundleLock=$ModelBundleLock",
    "ExpectedBundleSha256=$($ExpectedBundleSha256.ToLowerInvariant())",
    "Device=$Device",
    "DataRoot=$DataRoot",
    "FFplayExe=$FFplayExe",
    "ModelCacheRoot=$ModelCacheRoot"
)
$TemporaryConfig = "$Config.new-$([Guid]::NewGuid().ToString('N'))"
[System.IO.File]::WriteAllLines($TemporaryConfig, $ConfigContent, (New-Object System.Text.UTF8Encoding($false)))
Move-Item -LiteralPath $TemporaryConfig -Destination $Config -Force

$DesktopShortcut = $null
$StartMenuShortcut = $null
if (-not $SkipShortcuts) {
    $Shell = New-Object -ComObject WScript.Shell
    $ShortcutBaseName = -join @(
        [char]0x672C, [char]0x5730, [char]0x89C6,
        [char]0x9891, [char]0x8BED, [char]0x4E49
    )
    $ShortcutName = "$ShortcutBaseName.lnk"
    $DesktopShortcut = Join-Path ([Environment]::GetFolderPath("Desktop")) $ShortcutName
    $StartMenuShortcut = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\$ShortcutName"
    foreach ($ShortcutPath in @($DesktopShortcut, $StartMenuShortcut)) {
        $Shortcut = $Shell.CreateShortcut([string]$ShortcutPath)
        $Shortcut.TargetPath = $Executable
        $Shortcut.WorkingDirectory = $ProjectRoot
        $Shortcut.Description = "Local video semantic analysis and retrieval"
        $Shortcut.IconLocation = "$Icon,0"
        $Shortcut.WindowStyle = 1
        $Shortcut.Save()
    }
    $LegacyBaseName = "Native Video " + (-join @(
        [char]0x5DE5, [char]0x4F5C, [char]0x53F0
    ))
    $LegacyShortcutName = "$LegacyBaseName.lnk"
    foreach ($LegacyDirectory in @(
        [Environment]::GetFolderPath("Desktop"),
        (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs")
    )) {
        $LegacyShortcut = Join-Path $LegacyDirectory $LegacyShortcutName
        if (Test-Path -LiteralPath $LegacyShortcut) {
            Remove-Item -LiteralPath $LegacyShortcut -Force
        }
    }
}

[pscustomobject]@{
    Executable = $Executable
    Config = $Config
    Database = $Database
    DesktopShortcut = $DesktopShortcut
    StartMenuShortcut = $StartMenuShortcut
}
