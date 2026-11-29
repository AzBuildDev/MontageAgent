[CmdletBinding()]
param([string]$RuntimeRoot = '', [switch]$IncludeMediaTools)
$ErrorActionPreference='Stop'
$ProgressPreference='SilentlyContinue'
if(!$RuntimeRoot){$RuntimeRoot=Join-Path $env:LOCALAPPDATA 'WindowsRetrievalCandidateData\runtime-1.2.0'}
$RuntimeRoot=[IO.Path]::GetFullPath($RuntimeRoot)
if(Test-Path -LiteralPath (Join-Path $RuntimeRoot 'READY.json')){Write-Output $RuntimeRoot; exit 0}
if(Test-Path -LiteralPath $RuntimeRoot){throw 'Incomplete runtime already exists. Choose a new empty RuntimeRoot; no existing files will be overwritten.'}
New-Item -ItemType Directory -Path $RuntimeRoot | Out-Null
$cache=Join-Path $RuntimeRoot 'downloads'
New-Item -ItemType Directory -Path $cache | Out-Null
function Get-Verified($url,$hash,$target){
 if(([uri]$url).Scheme -ne 'https'){throw 'HTTPS required'}
 $cached=if($env:WINDOWS_RETRIEVAL_DOWNLOAD_CACHE){Join-Path $env:WINDOWS_RETRIEVAL_DOWNLOAD_CACHE ([IO.Path]::GetFileName($target))}else{$null}
 if($cached -and (Test-Path -LiteralPath $cached)){Copy-Item -LiteralPath $cached -Destination $target}else{Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $target}
 if((Get-FileHash -LiteralPath $target -Algorithm SHA256).Hash.ToLowerInvariant() -ne $hash){throw 'Download SHA-256 mismatch'}
}
$pythonZip=Join-Path $cache 'python-3.12.10-embed-amd64.zip'
Get-Verified 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip' '4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3' $pythonZip
$py=Join-Path $RuntimeRoot 'python'
Expand-Archive -LiteralPath $pythonZip -DestinationPath $py
$site=Join-Path $py 'site-packages'
New-Item -ItemType Directory -Path $site | Out-Null
$lock=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'base-wheels.lock.json') -Raw -Encoding UTF8 | ConvertFrom-Json
foreach($p in $lock){
 if(([uri]$p.url).Host -ne 'files.pythonhosted.org'){throw 'Unexpected wheel publisher host'}
 $wheel=Join-Path $cache $p.filename
 Get-Verified $p.url $p.sha256 $wheel
 Add-Type -AssemblyName System.IO.Compression.FileSystem
 [IO.Compression.ZipFile]::ExtractToDirectory($wheel,$site)
}
# The explicit application root replaces reliance on the working directory or host Python.
$appRoot=Split-Path -Parent $PSScriptRoot
@('python312.zip','.', 'site-packages',$appRoot) | Set-Content -LiteralPath (Join-Path $py 'python312._pth') -Encoding ASCII
if($IncludeMediaTools){
 $media=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'media-tool.lock.json') -Raw | ConvertFrom-Json
 $zip=Join-Path $cache $media.filename
 Get-Verified $media.url $media.sha256 $zip
 Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $RuntimeRoot 'media-tools')
}
& (Join-Path $py 'python.exe') -B -c 'import jsonschema; import scripts.native_video_pipeline'
if($LASTEXITCODE -ne 0){throw 'Runtime import validation failed'}
@{version='1.2.0';python='3.12.10';scope='base-scan-only; no production semantic model runtime';media_tools=[bool]$IncludeMediaTools} | ConvertTo-Json | Set-Content (Join-Path $RuntimeRoot 'READY.json') -Encoding UTF8
Write-Output $RuntimeRoot



