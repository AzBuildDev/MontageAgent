param([Parameter(Mandatory=$true)][string]$RuntimeRoot,[Parameter(Mandatory=$true)][string]$Media,[Parameter(Mandatory=$true)][string]$Output,[Parameter(Mandatory=$true)][string]$FFprobe)
$ErrorActionPreference='Stop'
if(!(Test-Path -LiteralPath (Join-Path $RuntimeRoot 'READY.json'))){throw 'Bootstrap required'}
$env:NATIVE_VIDEO_FFPROBE_PATH=[IO.Path]::GetFullPath($FFprobe)
& (Join-Path $RuntimeRoot 'python/python.exe') -B (Join-Path $PSScriptRoot 'scan.py') --media $Media --output $Output
exit $LASTEXITCODE
