[CmdletBinding()]
param(
    [string]$OutputDirectory = ""
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$LauncherRoot = Join-Path $ProjectRoot "launcher"
if (-not $OutputDirectory) {
    $OutputDirectory = Join-Path $ProjectRoot "dist\Native Video Semantic"
}
$OutputDirectory = [System.IO.Path]::GetFullPath($OutputDirectory)
$Source = Join-Path $LauncherRoot "NativeVideoSemanticApp.cs"
$Manifest = Join-Path $LauncherRoot "native-video-semantic-app.manifest"
$ConfigTemplate = Join-Path $ProjectRoot "config\native-video-semantic.ini.template"
$Icon = Join-Path $OutputDirectory "Native Video Semantic.ico"
$Executable = Join-Path $OutputDirectory "Native Video Semantic.exe"
$Config = Join-Path $OutputDirectory "native-video-semantic.ini"
$Compiler = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

if (-not (Test-Path -LiteralPath $Compiler)) {
    throw ".NET Framework 4.8 x64 C# compiler was not found: $Compiler"
}
foreach ($RequiredFile in @($Source, $Manifest, $ConfigTemplate)) {
    if (-not (Test-Path -LiteralPath $RequiredFile)) {
        throw "Required native app source was not found: $RequiredFile"
    }
}

New-Item -ItemType Directory -Path $OutputDirectory -Force | Out-Null
& (Join-Path $LauncherRoot "make_native_video_icon.ps1") -OutputPath $Icon
if (-not (Test-Path -LiteralPath $Config)) {
    Copy-Item -LiteralPath $ConfigTemplate -Destination $Config
}

$CompilerArguments = @(
    "/nologo",
    "/target:winexe",
    "/platform:x64",
    "/optimize+",
    "/checked+",
    "/codepage:65001",
    "/win32manifest:$Manifest",
    "/win32icon:$Icon",
    "/reference:System.dll",
    "/reference:System.Core.dll",
    "/reference:System.Drawing.dll",
    "/reference:System.Web.Extensions.dll",
    "/reference:System.Windows.Forms.dll",
    "/out:$Executable",
    $Source
)
& $Compiler @CompilerArguments
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $Executable)) {
    throw "Native Video Semantic app compilation failed."
}

$Architecture = [System.Reflection.AssemblyName]::GetAssemblyName($Executable).ProcessorArchitecture
$Bytes = [System.IO.File]::ReadAllBytes($Executable)
$Machine = 0
if ($Bytes.Length -ge 64) {
    $PeOffset = [System.BitConverter]::ToInt32($Bytes, 60)
    if ($PeOffset -ge 0 -and $PeOffset + 6 -le $Bytes.Length -and
        $Bytes[$PeOffset] -eq 0x50 -and $Bytes[$PeOffset + 1] -eq 0x45 -and
        $Bytes[$PeOffset + 2] -eq 0 -and $Bytes[$PeOffset + 3] -eq 0) {
        $Machine = [System.BitConverter]::ToUInt16($Bytes, $PeOffset + 4)
    }
}
# On some Windows/.NET combinations AssemblyName reports ProcessorArchitecture
# as None for a valid PE32+ x64 image.  Confirm the PE machine field instead of
# rejecting the executable after a successful compile.
if ($Architecture -eq [System.Reflection.ProcessorArchitecture]::None -and $Machine -eq 0x8664) {
    $Architecture = [System.Reflection.ProcessorArchitecture]::Amd64
}
if ($Architecture -ne [System.Reflection.ProcessorArchitecture]::Amd64 -or $Machine -ne 0x8664) {
    throw "Native app is not x64: $Architecture"
}

[pscustomobject]@{
    Executable = $Executable
    Icon = $Icon
    Config = $Config
    Architecture = [string]$Architecture
}
