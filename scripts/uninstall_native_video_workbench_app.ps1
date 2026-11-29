[CmdletBinding()]
param(
    [switch]$RemovePackagedLauncher
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$WorkbenchName = (
    ([char]0x5DE5).ToString() +
    ([char]0x4F5C).ToString() +
    ([char]0x53F0).ToString()
)
$ShortcutName = "Native Video $WorkbenchName.lnk"
$DesktopShortcut = Join-Path (
    [Environment]::GetFolderPath("Desktop")
) $ShortcutName
$StartMenuShortcut = Join-Path $env:APPDATA (
    "Microsoft\Windows\Start Menu\Programs\$ShortcutName"
)

foreach ($Shortcut in @($DesktopShortcut, $StartMenuShortcut)) {
    if (Test-Path -LiteralPath $Shortcut) {
        Remove-Item -LiteralPath $Shortcut -Force
    }
}

if ($RemovePackagedLauncher) {
    $DistributionRoot = Join-Path $ProjectRoot "dist\Native Video Workbench"
    if (Test-Path -LiteralPath $DistributionRoot) {
        $ResolvedRoot = (Resolve-Path -LiteralPath $DistributionRoot).Path
        $ExpectedParent = (Join-Path $ProjectRoot "dist")
        if ((Split-Path -Parent $ResolvedRoot) -ne $ExpectedParent) {
            throw "Refusing to remove an unexpected launcher directory."
        }
        Remove-Item -LiteralPath $ResolvedRoot -Recurse -Force
    }
}

[pscustomobject]@{
    DesktopShortcutRemoved = -not (Test-Path -LiteralPath $DesktopShortcut)
    StartMenuShortcutRemoved = -not (Test-Path -LiteralPath $StartMenuShortcut)
    PackagedLauncherRemoved = if ($RemovePackagedLauncher) {
        -not (Test-Path -LiteralPath (
            Join-Path $ProjectRoot "dist\Native Video Workbench"
        ))
    }
    else {
        $false
    }
}
