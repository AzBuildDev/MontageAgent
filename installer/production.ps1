[CmdletBinding()]
param([Parameter(Mandatory=$true)][string]$Profile,[Parameter(Mandatory=$true)][string]$WorkRoot)
$ErrorActionPreference='Stop'
$p=Get-Content -LiteralPath $Profile -Raw -Encoding UTF8 | ConvertFrom-Json
foreach($key in @('PythonExe','FFmpeg','FFprobe','ModelCacheRoot','ModelBundleLock','ExpectedBundleSha256','EncoderDevice')){if(!$p.$key){throw ('Missing approved external runtime profile field: '+$key)}}
if($p.EncoderDevice -notin @('cpu','cuda')){throw 'EncoderDevice must be cpu or cuda; analysis remains CUDA'}
if($p.ExpectedBundleSha256 -notmatch '^[a-fA-F0-9]{64}$'){throw 'Invalid approved bundle SHA'}
$WorkRoot=[IO.Path]::GetFullPath($WorkRoot)
if(Test-Path -LiteralPath $WorkRoot){throw 'Fresh WorkRoot required; existing databases and media are not accepted'}
New-Item -ItemType Directory -Path $WorkRoot | Out-Null
$media=Join-Path $WorkRoot 'generated-media'
New-Item -ItemType Directory -Path $media | Out-Null
$env:NATIVE_VIDEO_FFMPEG_PATH=[IO.Path]::GetFullPath($p.FFmpeg)
$env:NATIVE_VIDEO_FFPROBE_PATH=[IO.Path]::GetFullPath($p.FFprobe)
$env:HF_HOME=[IO.Path]::GetFullPath($p.ModelCacheRoot)
$env:HF_HUB_OFFLINE='1';$env:TRANSFORMERS_OFFLINE='1';$env:PYTHONDONTWRITEBYTECODE='1'
foreach($i in 1..3){& $p.FFmpeg -nostdin -v error -f lavfi -i ('testsrc2=size=320x180:rate=12:duration='+$i) -c:v mpeg4 -q:v 5 (Join-Path $media ('generated-'+$i+'.mp4'));if($LASTEXITCODE -ne 0){throw 'Video generation failed'}}
$before=@(Get-ChildItem $media -File | ForEach-Object {(Get-FileHash $_.FullName).Hash})
$app=Split-Path -Parent $PSScriptRoot
$scripts=Join-Path $app 'scripts'
function Run-Python([string]$script,[string[]]$arguments){& $p.PythonExe (Join-Path $scripts $script) @arguments; if($LASTEXITCODE -ne 0){throw ('Production step failed: '+$script)}}
$v8=Join-Path $WorkRoot 'fresh-analysis.sqlite'
Run-Python 'native_video_pipeline.py' @('--backend','cuda','--input',$media,'--output',$v8,'--source-root-id','generated-acceptance','--primary-model','Qwen/Qwen3.5-9B','--primary-revision','c202236235762e1c871ad0ccb60c8ee5ba337b9a','--review-model','google/gemma-4-12B-it','--review-revision','707f0a3b8a3c7ad586ed01e27eafbad8a27dd0f7','--review-mode','fast','--max-edge','320','--max-videos','3')
$v9=Join-Path $WorkRoot 'fresh-v9.sqlite'
$receipt=Join-Path $WorkRoot 'EDITING_INDEX_SUMMARY.json'
Run-Python 'build_native_video_editing_index.py' @($v8,'--output-database',$v9,'--source-root-override',$media,'--output-json',$receipt)
$v2=Join-Path $WorkRoot 'fresh-retrieval-v2.sqlite'
$contract=Join-Path $WorkRoot 'RETRIEVAL_CONTRACT.json'
$build=Join-Path $WorkRoot 'V2_BUILD.json'
Run-Python 'build_native_video_retrieval_v2.py' @($v9,'--output-database',$v2,'--bundle-lock',$p.ModelBundleLock,'--expected-bundle-sha256',$p.ExpectedBundleSha256,'--review-mode','fast','--v9-acceptance-receipt',$receipt,'--source-root-override',$media,'--device',$p.EncoderDevice,'--output-json',$build,'--output-contract',$contract)
$dbBefore=(Get-FileHash $v2).Hash
$query=Join-Path $WorkRoot 'QUERY.json'
Run-Python 'search_native_video_retrieval_v2.py' @($v2,'--contract',$contract,'--model-bundle-lock',$p.ModelBundleLock,'--expected-bundle-sha256',$p.ExpectedBundleSha256,'--device',$p.EncoderDevice,'--query','colorful test pattern','--top-k','3','--output-json',$query)
$b=Get-Content $build -Raw | ConvertFrom-Json
$q=Get-Content $query -Raw | ConvertFrom-Json
if(!$b.production_accepted -or !$b.validation.production_vectors -or $q.result_count -lt 1){throw 'Real production-vector build or query evidence missing'}
if((Get-FileHash $v2).Hash -ne $dbBefore){throw 'Query changed index bytes'}
$after=@(Get-ChildItem $media -File | ForEach-Object {(Get-FileHash $_.FullName).Hash})
if(($before -join ',') -ne ($after -join ',')){throw 'Source media changed'}
& $p.PythonExe (Join-Path $PSScriptRoot 'read-index-counts.py') $v2 (Join-Path $WorkRoot 'ROW_COUNTS.json')
if($LASTEXITCODE -ne 0){throw 'Read-only row-count inspection failed'}
@{scope='real generated-media fast-mode CUDA analysis + production v2 vectors + read-only semantic query';profile_sha256=(Get-FileHash $Profile).Hash.ToLower();model_bundle_sha256=$p.ExpectedBundleSha256;generator='CUDA';encoder_device=$p.EncoderDevice;source_unchanged=$true;index_unchanged_on_readback=$true;semantic_inference_passed=$true;review_mode='fast';semantic_quality_approved=$false;mac_release_approval=$false;note='Fast is recall-only/index-limited; does not prove standard/conflict_review acceptance. VM provenance and runtime/license approval remain independent gates.'} | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $WorkRoot 'production-acceptance.json') -Encoding UTF8
