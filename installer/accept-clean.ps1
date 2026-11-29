[CmdletBinding()]
param([Parameter(Mandatory=$true)][string]$Msi,[Parameter(Mandatory=$true)][ValidatePattern('^[a-fA-F0-9]{64}$')][string]$ExpectedSha256,[Parameter(Mandatory=$true)][string]$WorkRoot,[Parameter(Mandatory=$true)][string]$VmProvenance,[switch]$DisposableVm)
$ErrorActionPreference='Stop'
if(!$DisposableVm){throw 'This legacy test requires a disposable Windows VM.'}
$provenance=Get-Content -LiteralPath $VmProvenance -Raw | ConvertFrom-Json
if(!$provenance.clean_snapshot_id -or $provenance.system_image_sha256 -notmatch '^[a-fA-F0-9]{64}$'){throw 'VM image SHA and clean snapshot provenance required'}
if((Get-FileHash -LiteralPath $Msi).Hash.ToLower() -ne $ExpectedSha256.ToLower()){throw 'MSI hash mismatch'}
$WorkRoot=[IO.Path]::GetFullPath($WorkRoot)
if(Test-Path -LiteralPath $WorkRoot){throw 'WorkRoot must not exist'}
New-Item -ItemType Directory -Path $WorkRoot | Out-Null
$install=Join-Path $env:LOCALAPPDATA 'WindowsRetrievalCandidate-1.2.0'
$data=Join-Path $env:LOCALAPPDATA 'WindowsRetrievalCandidateData'
if((Test-Path -LiteralPath $install) -or (Test-Path -LiteralPath $data) -or (Test-Path 'HKCU:/Software/WindowsRetrievalCandidate')){throw 'Candidate baseline not clean'}
$before=@{os=(Get-CimInstance Win32_OperatingSystem | Select-Object Caption,Version,BuildNumber);hypervisor=(Get-CimInstance Win32_ComputerSystem).HypervisorPresent;candidate_absent=$true;provenance_sha256=(Get-FileHash $VmProvenance).Hash.ToLower();warning='Snapshot/image provenance requires independent Mac verification; script assertion alone is not proof'}
$before | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $WorkRoot 'before.json') -Encoding UTF8
$installLog=Join-Path $WorkRoot 'install.private.log'
$p=Start-Process msiexec.exe -ArgumentList @('/i',('"'+[IO.Path]::GetFullPath($Msi)+'"'),'/qn','/norestart','/L*v',('"'+$installLog+'"')) -PassThru -Wait -WindowStyle Hidden
if($p.ExitCode -ne 0){throw 'MSI installation failed'}
$entry=Join-Path $install 'Windows Retrieval Candidate.exe'
$shortcut=Join-Path $env:APPDATA 'Microsoft/Windows/Start Menu/Programs/Windows Retrieval Candidate 1.2.0/Windows Retrieval v2 Candidate 1.2.0.lnk'
if(!(Test-Path -LiteralPath $entry) -or !(Test-Path -LiteralPath $shortcut)){throw 'Launch entry or shortcut missing'}
$runtime=Join-Path $WorkRoot 'runtime'
$p=Start-Process -FilePath $entry -ArgumentList @('--bootstrap',('"'+$runtime+'"')) -PassThru -Wait -WindowStyle Hidden
if($p.ExitCode -ne 0){throw 'Installed-entry bootstrap failed'}
$ffmpeg=(Get-ChildItem -LiteralPath $runtime -Filter ffmpeg.exe -Recurse | Select-Object -First 1).FullName
$ffprobe=(Get-ChildItem -LiteralPath $runtime -Filter ffprobe.exe -Recurse | Select-Object -First 1).FullName
$media=Join-Path $WorkRoot 'generated-media'
New-Item -ItemType Directory -Path $media | Out-Null
foreach($i in 1..3){$file=Join-Path $media ('generated-'+$i+'.mp4'); & $ffmpeg -nostdin -v error -f lavfi -i ('testsrc2=size=320x180:rate=12:duration='+$i) -c:v mpeg4 -q:v 5 $file; if($LASTEXITCODE -ne 0){throw 'Generated video failed'}}
$hashes=@(Get-ChildItem $media -File | ForEach-Object {(Get-FileHash $_.FullName).Hash})
$output=Join-Path $WorkRoot 'base-scan.json'
$p=Start-Process -FilePath $entry -ArgumentList @('--scan',('"'+$runtime+'"'),('"'+$media+'"'),('"'+$output+'"'),('"'+$ffprobe+'"')) -PassThru -Wait -WindowStyle Hidden
if($p.ExitCode -ne 0){throw 'Installed-entry scan failed'}
$scan=Get-Content $output -Raw -Encoding UTF8 | ConvertFrom-Json
if($scan.video_count -ne 3 -or !$scan.source_unchanged){throw 'Base scan readback mismatch'}
$preUninstall=@(Get-ChildItem $WorkRoot -File -Recurse | Where-Object Name -NotLike '*.log' | ForEach-Object {@{relative=$_.FullName.Substring($WorkRoot.Length+1);sha256=(Get-FileHash $_.FullName).Hash}})
$uninstallLog=Join-Path $WorkRoot 'uninstall.private.log'
$p=Start-Process msiexec.exe -ArgumentList @('/x','{A49DCD44-CAB8-4E65-937D-1E2E1C4C8200}','/qn','/norestart','/L*v',('"'+$uninstallLog+'"')) -PassThru -Wait -WindowStyle Hidden
if($p.ExitCode -ne 0){throw 'Uninstall failed'}
if((Test-Path -LiteralPath $entry) -or (Test-Path -LiteralPath $shortcut)){throw 'Candidate launch entry was not removed'}
foreach($f in $preUninstall){if((Get-FileHash -LiteralPath (Join-Path $WorkRoot $f.relative)).Hash -ne $f.sha256){throw 'Uninstall altered independent user files'}}
$after=@(Get-ChildItem $media -File | ForEach-Object {(Get-FileHash $_.FullName).Hash})
if(($hashes -join ',') -ne ($after -join ',')){throw 'Generated media changed'}
@{msi_sha256=$ExpectedSha256.ToLower();scope='registered install + actual installed entry + generated-media base scan + uninstall';base_scan_passed=$true;video_count=3;source_unchanged=$true;uninstall_boundary_passed=$true;clean_vm_provenance_requires_independent_verification=$true;semantic_inference_passed=$false;retrieval_v2_index_passed=$false;release_gate='BLOCKED: full production inference and Mac approval remain required';raw_logs='private local logs; do not publish'} | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $WorkRoot 'acceptance.json') -Encoding UTF8
exit 3
