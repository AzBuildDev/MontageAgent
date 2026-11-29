[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$OutputPath
)

$ErrorActionPreference = "Stop"
Add-Type -AssemblyName System.Drawing
Add-Type @"
using System;
using System.Runtime.InteropServices;
public static class NativeVideoIconHandle {
    [DllImport("user32.dll", CharSet = CharSet.Auto)]
    public static extern bool DestroyIcon(IntPtr handle);
}
"@

$resolvedParent = Split-Path -Parent $OutputPath
if (-not (Test-Path -LiteralPath $resolvedParent)) {
    New-Item -ItemType Directory -Path $resolvedParent -Force | Out-Null
}

$bitmap = New-Object System.Drawing.Bitmap 64, 64
$graphics = [System.Drawing.Graphics]::FromImage($bitmap)
$graphics.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::AntiAlias
$background = New-Object System.Drawing.SolidBrush (
    [System.Drawing.Color]::FromArgb(255, 24, 27, 32)
)
$accent = New-Object System.Drawing.SolidBrush (
    [System.Drawing.Color]::FromArgb(255, 47, 128, 237)
)
$foreground = New-Object System.Drawing.SolidBrush (
    [System.Drawing.Color]::FromArgb(255, 245, 247, 250)
)

try {
    $graphics.FillRectangle($background, 0, 0, 64, 64)
    $graphics.FillEllipse($accent, 7, 7, 50, 50)
    $triangle = @(
        (New-Object System.Drawing.PointF 27, 20),
        (New-Object System.Drawing.PointF 27, 44),
        (New-Object System.Drawing.PointF 46, 32)
    )
    $graphics.FillPolygon($foreground, $triangle)

    $handle = $bitmap.GetHicon()
    try {
        $icon = [System.Drawing.Icon]::FromHandle($handle)
        $stream = [System.IO.File]::Create($OutputPath)
        try {
            $icon.Save($stream)
        }
        finally {
            $stream.Dispose()
            $icon.Dispose()
        }
    }
    finally {
        [NativeVideoIconHandle]::DestroyIcon($handle) | Out-Null
    }
}
finally {
    $foreground.Dispose()
    $accent.Dispose()
    $background.Dispose()
    $graphics.Dispose()
    $bitmap.Dispose()
}
