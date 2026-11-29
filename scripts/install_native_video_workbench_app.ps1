[CmdletBinding()]
param(
    [string]$ProjectDatabase = "",
    [int]$Port = 8765,
    [switch]$SkipShortcuts
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$LauncherRoot = Join-Path $ProjectRoot "launcher"
$DistributionRoot = Join-Path $ProjectRoot "dist\Native Video Workbench"
$Source = Join-Path $LauncherRoot "NativeVideoWorkbenchLauncher.cs"
$Icon = Join-Path $DistributionRoot "Native Video Workbench.ico"
$Executable = Join-Path $DistributionRoot "Native Video Workbench.exe"
$Config = Join-Path $DistributionRoot "native-video-workbench.ini"
$Compiler = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

if (-not (Test-Path -LiteralPath $Compiler)) {
    $Compiler = "C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"
}
if (-not (Test-Path -LiteralPath $Compiler)) {
    throw "Windows C# compiler was not found."
}
if (-not (Test-Path -LiteralPath $Source)) {
    throw "Launcher source was not found: $Source"
}
if ($Port -lt 1024 -or $Port -gt 65535) {
    throw "Port must be between 1024 and 65535."
}

if (-not $ProjectDatabase) {
    $ProjectDatabase = Get-ChildItem `
        -LiteralPath (Join-Path $ProjectRoot "results") `
        -Filter "project.sqlite" `
        -File `
        -Recurse |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1 -ExpandProperty FullName
}
if (-not $ProjectDatabase -or -not (Test-Path -LiteralPath $ProjectDatabase)) {
    throw "A valid project.sqlite is required."
}
$ProjectDatabase = (Resolve-Path -LiteralPath $ProjectDatabase).Path

New-Item -ItemType Directory -Path $DistributionRoot -Force | Out-Null
& (Join-Path $LauncherRoot "make_native_video_icon.ps1") -OutputPath $Icon

$CompilerArguments = @(
    "/nologo",
    "/target:winexe",
    "/platform:anycpu",
    "/optimize+",
    "/codepage:65001",
    "/win32icon:$Icon",
    "/reference:System.dll",
    "/reference:System.Core.dll",
    "/reference:System.Drawing.dll",
    "/reference:System.Windows.Forms.dll",
    "/out:$Executable",
    $Source
)
& $Compiler @CompilerArguments
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $Executable)) {
    throw "Native Video Workbench launcher compilation failed."
}

$ConfigContent = @(
    "# Native Video Workbench local launcher configuration",
    "ProjectRoot=$ProjectRoot",
    "ProjectDatabase=$ProjectDatabase",
    "Port=$Port"
)
[System.IO.File]::WriteAllLines(
    $Config,
    $ConfigContent,
    (New-Object System.Text.UTF8Encoding($false))
)

if (-not $SkipShortcuts) {
    $Shell = New-Object -ComObject WScript.Shell
    $Desktop = [Environment]::GetFolderPath("Desktop")
    $StartMenu = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"
    $WorkbenchName = (
        ([char]0x5DE5).ToString() +
        ([char]0x4F5C).ToString() +
        ([char]0x53F0).ToString()
    )
    $ShortcutName = "Native Video $WorkbenchName.lnk"
    foreach ($ShortcutPath in @(
        (Join-Path $Desktop $ShortcutName),
        (Join-Path $StartMenu $ShortcutName)
    )) {
        $ShortcutPath = [string]$ShortcutPath
        if (-not $ShortcutPath.EndsWith(
            ".lnk",
            [System.StringComparison]::OrdinalIgnoreCase
        )) {
            throw "Invalid shortcut path: <$ShortcutPath>"
        }
        $Shortcut = $Shell.CreateShortcut($ShortcutPath)
        $Shortcut.TargetPath = $Executable
        $Shortcut.WorkingDirectory = $ProjectRoot
        $Shortcut.Description = "Native Video local analysis workbench"
        $Shortcut.IconLocation = "$Icon,0"
        $Shortcut.WindowStyle = 1
        $Shortcut.Save()
    }
}

[pscustomobject]@{
    Executable = $Executable
    Config = $Config
    DesktopShortcut = if ($SkipShortcuts) {
        $null
    }
    else {
        Join-Path ([Environment]::GetFolderPath("Desktop")) $ShortcutName
    }
    StartMenuShortcut = if ($SkipShortcuts) {
        $null
    }
    else {
        Join-Path $env:APPDATA (
            "Microsoft\Windows\Start Menu\Programs\$ShortcutName"
        )
    }
}
