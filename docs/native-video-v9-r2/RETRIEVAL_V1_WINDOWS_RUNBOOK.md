<!-- Review packaging change: absolute dummy paths replaced with relative examples. -->
# Native Video Retrieval v1 — Build43 Windows 运行手册

状态：<strong>实现已就绪，真实模型执行仍受用户批准门约束</strong>  
冻结契约：<code>native-video-retrieval-contract-1</code>  
适用工作区：<code>&lt;workspace-root&gt;</code>  
基线：Build43 handoff 中已验收、关闭的 Native Video v9-r2 SQLite

本手册是操作说明，不是跨端权威。若本手册与
<code>RETRIEVAL_V1_FROZEN_CONTRACT.md</code>、<code>RETRIEVAL_V1_SCHEMA.sql</code>
或两个 JSON Schema 冲突，以冻结文件为准。

## 0. 当前批准门

截至 2026-08-11，代码、结构测试和离线运行路径已经完成，但还没有用户对真实模型
下载作出明确批准。因此：

- 不得下载模型权重；
- 不得运行真实 image/text embedding；
- 不得把结构性假向量库当作 production build；
- 不得生成或宣称 accepted Retrieval delivery。

当前推荐但尚未批准的精确候选为：

| 项目 | 固定值 |
|---|---|
| model ID | <code>google/siglip2-base-patch16-224</code> |
| immutable revision | <code>75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2</code> |
| license | Apache-2.0 |
| embedding dimension | 768 |
| 完整仓库逻辑大小 | 1,539,458,338 B |
| 精确下载 allowlist | 1,539,453,393 B |
| 主权重 | <code>model.safetensors</code>，1,500,800,904 B |
| 主权重元数据 SHA-256 | <code>612923381c76ec5a9bed335d1c48827e3f2e506ac31b044b63b2031fadee6a0b</code> |

多语言候选依据来自 SigLIP 2 原论文：同一 image/text 双塔使用 256k 词表的
multilingual Gemma tokenizer，并在覆盖 109 种语言的 WebLI image-text 数据上训练；
论文也报告多语言检索基准结果。这只足以把它列为中英文候选，**不等于本项目已经
证明中文召回**。批准后仍必须用本项目同一已知画面的中文和英文 canary 实测，任一
语言失败都不能生成 accepted build 或 delivery。

Mac text-encoder 候选运行方案是：使用与 Windows 完全相同的七文件 bundle、revision
和 processor 摘要，以 <code>transformers==5.14.1</code>、
<code>sentencepiece==0.2.2</code>、<code>safetensors==0.8.0</code> 加载同一
SigLIP2 text tower；CPU float32 是基线，Apple Silicon MPS 只是可选加速，且不需要
FAISS。Mac 应安装与其平台匹配并单独固定的 PyTorch wheel，而不是 Windows 的
<code>+cu130</code> wheel。这个方案在真实 bundle 获批和 Mac 实机验证前只属于运行
选项，不能描述为已经通过跨端质量验收。

候选依据：

- <https://arxiv.org/abs/2502.14786>
- <https://huggingface.co/google/siglip2-base-patch16-224/tree/75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2>

只有用户明确批准上述 model ID、revision、license、精确下载大小和 768 维方案后，
才能取得该 revision 的七个 allowlist 文件并继续第 3 节。批准其他模型时，必须先
重新冻结该模型的精确 revision、文件 allowlist、许可、大小、维度和中英文本编码
方案；不得沿用上表的值。

## 1. 固定输入与权威摘要

在 PowerShell 中设置本次运行变量。所有输出都使用新路径；不要把输出放进 handoff、
模型 bundle 或已存在的 delivery。

~~~powershell
Set-Location -LiteralPath "<workspace-root>"

$Workspace = "<workspace-root>"
$Handoff = Join-Path $Workspace "handoff\Windows-Retrieval-v1"
$SourceDb = Join-Path $Handoff "accepted-v9-r2-base\semantic-index-v9-r2-editing.sqlite"
$MacReference = Join-Path $Handoff "retrieval-v1\mac-acceptance-reference"
$RunRoot = Join-Path $Workspace "results\retrieval-v1-build43-production-v001"
~~~

Build43 固定值：

| 对象 | SHA-256 |
|---|---|
| accepted v9-r2 输入库 | <code>f5bce9447c0d7c0eaaba5f265b54f73bb84e310ccd89e2a1e54f31f1b520642d</code> |
| v9-r2 基础表逻辑内容 | <code>5c589bd996c8e3bb9a7c9cfc57f435f6b7a9646f34187d582366b7931bd226ab</code> |
| 281 个 Qwen/Gemma runs 的 parsed-output 聚合 | <code>049ad44207bc8ee6fdfacad19e7be74928a9e43187621afcb15522b999a0cbe5</code> |
| <code>DATABASE_SCHEMA.sql</code> | <code>eb166328fd7892b3e74443275817d2f1a545ff2b87ec8594f0e29a0e6f60973e</code> |
| <code>DATABASE_DICTIONARY.md</code> | <code>fe980738ab582852ac3506e3022a20a4cf772c750d03b4fc9e7db71c263bf7c6</code> |
| <code>RETRIEVAL_V1_SCHEMA.sql</code> | <code>caf7b82da7a31430e674dfafa1aaec93ccd6f7e4c9ef87a5239daca9b2b7fb20</code> |
| <code>RETRIEVAL_V1_FROZEN_CONTRACT.md</code> | <code>03a8977ae043a6a8f9ee4182a9b6f17a70f52cb479c042ef8095edf33d2f5510</code> |
| <code>retrieval_contract.schema.json</code> | <code>d5f9989c35881693bc8edaf380b36e186270bd40c5fcc40c41f6cc2c8bb6f64c</code> |
| <code>retrieval_selftest.schema.json</code> | <code>f0619f693248410652b16db8de3b5efbec928e863d4b104f7031ea27cfba9afe</code> |

Delivery builder 还固定核对以下 Build43 Mac reference 脚本：

| 脚本 | SHA-256 |
|---|---|
| <code>native_video_retrieval_v1_validate.py</code> | <code>029bec1c60bdb1950af66b0a28c2b7a3ec723c9e2037ab1efd408bff61b88f63</code> |
| <code>native_video_v9_import.py</code> | <code>fdcdb69927cc3c7aec962db10ca56179c88116e25bc9d75a3fc3ef216e0ef2c1</code> |
| <code>native_video_v9_readonly.py</code> | <code>14b0a2f974e3feb773396b7f7e268617159d0758817f2675c555a44106741e46</code> |
| <code>contract_schema.py</code> | <code>182daa94b3dd79e10ea81d0eaf805055110b485efedbaf4697e349dfb2dd9ffd</code> |

至少先核对输入库和六个本地 authority 文件：

~~~powershell
Get-FileHash -Algorithm SHA256 -LiteralPath @(
    $SourceDb,
    (Join-Path $Workspace "docs\native-video-v9-r2\DATABASE_SCHEMA.sql"),
    (Join-Path $Workspace "docs\native-video-v9-r2\DATABASE_DICTIONARY.md"),
    (Join-Path $Workspace "docs\native-video-v9-r2\RETRIEVAL_V1_SCHEMA.sql"),
    (Join-Path $Workspace "docs\native-video-v9-r2\RETRIEVAL_V1_FROZEN_CONTRACT.md"),
    (Join-Path $Workspace "contracts\retrieval_contract.schema.json"),
    (Join-Path $Workspace "contracts\retrieval_selftest.schema.json")
) | Format-Table Path, Hash
~~~

任一摘要不匹配都应停止。不要修改冻结文件来适配当前代码，也不要对输入库执行
迁移。production builder 会在 SQLite 完全关闭后复制输入库，只对副本执行原样的
Retrieval v1 DDL。

当前 Build43 结构基线是 10 clips、32 个 current 且非
<code>technical_failure</code> 的 eligible segments。它只定义本批覆盖范围，
不是检索质量结论。

## 2. 运行前边界

开始任何构建前确认：

- 输入 SQLite 和目标 SQLite 均未被其他进程打开；
- 输入、目标两侧都不存在 <code>-wal</code>、<code>-shm</code> 或
  <code>-journal</code> 节点；
- 原视频根目录可读，文件内容与数据库中的 <code>source_sha256</code> 一致；
- 输出数据库、JSON、contract、self-test、delivery 目录、ZIP 和 ZIP 摘要路径
  都尚不存在；
- 模型 bundle 位于独立目录，不在输出数据库或 delivery 内；
- bundle、authority、数据库及 delivery 路径不经过 symlink、junction 或其他
  reparse point，也不使用硬链接输入；
- 源视频只读；流程不生成 JPEG、PNG、代理或派生视频；
- 不启动或控制 DaVinci Resolve，不把媒体、像素、向量、SQLite 或模型报告发送
  到云端。

不要直接删除活动中的 SQLite sidecar。先让拥有该数据库的进程正常关闭并完成
checkpoint，再确认 sidecar 已安全消失。

Windows 依赖以 <code>requirements-windows.txt</code> 为准，其中包括
<code>Pillow==12.2.0</code>。Torch 与 torchvision 按该文件顶部注释从固定 CUDA
13.0 index 单独安装。模型加载器强制使用本地文件、
<code>trust_remote_code=False</code> 和 safetensors，不提供下载路径。

在真实运行前可先执行不需要模型权重的回归：

~~~powershell
.\.venv\python.exe -B -m unittest discover -s tests -p "test_native_video_retrieval*.py"
ruff check scripts tests

Push-Location -LiteralPath $MacReference
& (Join-Path $Workspace ".venv\python.exe") -B -m unittest discover -s tests -p "test_native_video_retrieval_v1_contract.py"
Pop-Location
~~~

上述 Mac reference 回归命令预期为 13/13。它验证冻结契约和导入边界，不代替真实像素 embedding
与中英文召回。

## 3. 批准后准备离线模型 bundle

本节及后续真实模型步骤只在第 0 节获得批准后执行。取得文件的动作应在单独、明确
获批的步骤中完成；本项目的 lock、build、search 和 self-test CLI 都不会下载文件。

若批准的是当前 SigLIP2 候选，新的 bundle 根目录应精确包含以下七个模型仓库文件：

~~~text
config.json
model.safetensors
preprocessor_config.json
special_tokens_map.json
tokenizer.json
tokenizer.model
tokenizer_config.json
~~~

其中 processor/tokenizer allowlist 精确为：

~~~text
preprocessor_config.json
special_tokens_map.json
tokenizer.json
tokenizer.model
tokenizer_config.json
~~~

不要包含 Pickle 权重（<code>.bin</code>、<code>.pt</code>、<code>.pth</code>、
<code>.ckpt</code>、<code>.pkl</code>、<code>.pickle</code>）、缓存、临时文件或
额外文件。bundle 必须至少有 safetensors 权重。锁发布后，任何缺失、增加、改名或
字节变化都会导致严格验证失败。

使用专用 PowerShell 锁定入口；它只盘点已存在的本地目录，不下载或加载模型：

~~~powershell
$ModelRoot = "<local-model-root>\siglip2-base-patch16-224-75de2d55"
$ModelId = "google/siglip2-base-patch16-224"
$ModelRevision = "75de2d55ec2d0b4efc50b3e9ad70dba96a7b2fa2"
$ProcessorPaths = @(
    "preprocessor_config.json",
    "special_tokens_map.json",
    "tokenizer.json",
    "tokenizer.model",
    "tokenizer_config.json"
)

& (Join-Path $Workspace "scripts\lock_retrieval_model_bundle.ps1") `
    -BundleRoot $ModelRoot `
    -ModelId $ModelId `
    -ModelRevision $ModelRevision `
    -ProcessorPath $ProcessorPaths
if ($LASTEXITCODE -ne 0) { throw "model bundle lock failed" }

$BundleLock = Join-Path $ModelRoot "RETRIEVAL_MODEL_BUNDLE_LOCK.json"
$BundleDocument = Get-Content -LiteralPath $BundleLock -Raw -Encoding utf8 | ConvertFrom-Json
$BundleSha = [string]$BundleDocument.bundle_sha256
$ProcessorSha = [string]$BundleDocument.processor_sha256
$BundleSha
$ProcessorSha
~~~

<code>bundle_sha256</code> 是删除锁文件中同名字段后，对其规范 JSON 内容计算的
SHA-256；它不是 <code>Get-FileHash RETRIEVAL_MODEL_BUNDLE_LOCK.json</code>。
后续所有 CLI 的 <code>ExpectedBundleSha256</code> 都必须传这个
<code>bundle_sha256</code>。<code>processor_sha256</code> 是上述五个 processor/
tokenizer 文件的规范清单摘要，会进入九键模型契约。

锁文件采用原子 create-new/no-clobber 发布。若锁路径已经存在，不要覆盖或手工编辑；
应验证并继续使用原锁，或在新的干净 bundle 目录重新准备、重新锁定。

## 4. Production RGB 像素构建

为本次运行创建一个新输出目录，并为每个 artifact 使用尚不存在的路径：

~~~powershell
New-Item -ItemType Directory -Path $RunRoot -ErrorAction Stop | Out-Null

$RetrievalDb = Join-Path $RunRoot "semantic-index-retrieval-v1.sqlite"
$BuildReceipt = Join-Path $RunRoot "RETRIEVAL_PRODUCTION_BUILD.json"
$Contract = Join-Path $RunRoot "RETRIEVAL_CONTRACT.json"
$MediaRoot = ".\example\the-original-videos"
~~~

若数据库中保存的 <code>source_roots.host_root_path</code> 在当前机器仍准确，可省略
<code>SourceRootOverride</code>；否则它必须指向包含数据库内相对视频路径的真实、
只读根目录。

~~~powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_retrieval_production.ps1 -Database "$SourceDb" -OutputDatabase "$RetrievalDb" -BundleLock "$BundleLock" -ExpectedBundleSha256 "$BundleSha" -SourceRootOverride "$MediaRoot" -Device "cuda" -OutputJson "$BuildReceipt" -OutputContract "$Contract"
if ($LASTEXITCODE -ne 0) { throw "production retrieval build failed" }
~~~

不要显式传 <code>Dtype</code>，除非本次已批准并记录了运行 dtype；数据库向量编码
无论模型运行 dtype 如何都固定为 little-endian float16。

production builder 的受支持路径是：

1. 再次验证 bundle 锁、精确库存、model ID/revision 和每个文件摘要；将完整
   bundle 流式复制到私有临时快照，并在加载前后复验原 bundle 与快照；
2. 复制关闭的 accepted v9-r2 输入库；
3. 只对副本应用冻结 Retrieval v1 DDL；
4. 对每个 current、非 <code>technical_failure</code> segment 核对源视频 SHA；
5. 重放数据库记录的 sample plan，解码真实 RGB24 像素；
6. 每帧 float32 L2 normalize，均值池化，再做 float32 L2 normalize；
7. 编码成无 header 的 little-endian float16 BLOB，并绑定 source/sample plan/count；
8. 严格审计后才把唯一 build 标为 <code>accepted</code>；
9. accepted 后原子 create-new 写出 <code>RETRIEVAL_CONTRACT.json</code>；
10. 关闭数据库后才把最终输出数据库 SHA 写入外部摘要，绝不写回 SQLite 自身。

验收摘要必须至少显示：

- <code>status</code>、<code>sqlite_build_status</code> 均为
  <code>accepted</code>，<code>production_accepted=true</code>；
- source database SHA before/after 均等于固定输入 SHA；
- base content SHA before/after 相同；
- expected segments 等于 embedded segments，failed segments 为 0；
- model run count before/after 均为 281；
- parsed-output SHA before/after 均为固定聚合摘要；
- validation 中 <code>accepted=true</code>、
  <code>fake_vectors=false</code>、<code>non_production=false</code>、
  <code>pixel_replay_verified=true</code>、
  <code>production_vectors=true</code>、<code>structural_pass=true</code>；
- <code>integrity_check=ok</code>、foreign-key errors=0、
  automatic verified count=0、所有向量与来源绑定错误计数为 0。

<code>RETRIEVAL_CONTRACT.json</code> 只描述 accepted build，且必须通过冻结 schema。
其 <code>retrieval_contract_sha256</code> 是删除该字段后的规范 JSON SHA-256。

## 5. Resume 与失败关闭

首次运行目标数据库必须不存在。只有目标库已经由完全相同的 source SHA、model
contract 和 build identity 创建时才使用 <code>Resume</code>：

~~~powershell
$ResumeReceipt = Join-Path $RunRoot "RETRIEVAL_PRODUCTION_RESUME_001.json"
$ResumeContract = Join-Path $RunRoot "RETRIEVAL_CONTRACT_RESUME_001.json"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_retrieval_production.ps1 -Database "$SourceDb" -OutputDatabase "$RetrievalDb" -BundleLock "$BundleLock" -ExpectedBundleSha256 "$BundleSha" -SourceRootOverride "$MediaRoot" -Device "cuda" -Resume -OutputJson "$ResumeReceipt" -OutputContract "$ResumeContract"
if ($LASTEXITCODE -ne 0) { throw "production retrieval resume failed" }
~~~

已 accepted 的完整输出在合法 resume 中应是数据库字节级 no-op。未完成输出只复用
model contract、source SHA、segment identity、sample plan 与 vector hash 全部匹配
的行。任何异常都关闭 encoder、返回非零退出码，并且不会留下声称 accepted 的半成品；
若本次新输出副本已经创建，程序优先在其中留下 canonical failed receipt。若连冻结
DDL/回执恢复或 closed-database 复验本身也无法安全完成，则只删除本次新建副本；
已有 resume 输出永不因该恢复分支被删除或静默修改。

私有模型快照会一直保留到 encoder 关闭，以兼容 safetensors/processor 的延迟读取，
随后自动清理。因此系统临时目录至少要有约等于获批 bundle 大小的额外可用空间；
当前候选建议预留 2 GB 以上余量。

所有外部 JSON/contract 都是 no-clobber，因此 retry 必须使用新的 receipt/contract
路径。不要编辑旧 receipt，也不要把 <code>Resume</code> 用于不同模型、不同输入库、
已变化媒体或手工修改过的输出库。

## 6. 只读搜索

搜索必须使用 production build 生成的 contract、同一 bundle lock 与同一
<code>bundle_sha256</code>：

~~~powershell
$SearchReceipt = Join-Path $RunRoot "SEARCH_001.json"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\search_retrieval.ps1 -Database "$RetrievalDb" -Contract "$Contract" -ModelBundleLock "$BundleLock" -ExpectedBundleSha256 "$BundleSha" -Device "cuda" -Query "a train passing through a snowy mountain landscape" -TopK 10 -OutputJson "$SearchReceipt"
if ($LASTEXITCODE -ne 0) { throw "read-only retrieval search failed" }
~~~

搜索以 SQLite immutable/query-only 方式打开数据库，拒绝 sidecar，并在查询前后核对
数据库字节数和 SHA。候选仅来自 accepted build 中 current 且非
<code>technical_failure</code> 的 segment。固定排序为：

~~~text
similarity DESC,
clip_id ASC,
attempt_id ASC,
segment_index ASC
~~~

输出只保存 <code>query_text_sha256</code>，不保存查询明文。相似度只出现在只读
查询结果中，不写回事实、editor tags、semantic/editing status，也不生成自动剪辑。
<code>TopK</code> 必须在 1–1000；空白查询和编码器拒绝的超长查询会失败关闭。

不需要保存单次搜索时可省略 <code>OutputJson</code>，结果写到 stdout。若保存，
目标 JSON 必须不存在、不得与任何输入或 SQLite sidecar 冲突，也不得位于模型
bundle 内。

## 7. 中英文只读 self-test

先由人工查看原始素材，选择一个有明确可见内容的已知 segment。中英文 canary
必须描述同一可见画面并指向同一个 <code>clip_id + attempt_id + segment_index</code>；
不得从文件名、目录名、相机元数据或旧语义报告捏造视觉真值。

创建一个不进入 delivery 的 canary 输入，例如：

~~~json
{
  "schema_version": 1,
  "format": "native-video-retrieval-canaries-1",
  "cases": [
    {
      "query_id": "known-shot-en",
      "language": "en",
      "query_text": "a train passing through a snowy mountain landscape",
      "expected_segment": {
        "clip_id": "REPLACE_WITH_KNOWN_CLIP_ID",
        "attempt_id": "REPLACE_WITH_KNOWN_ATTEMPT_ID",
        "segment_index": 0
      },
      "top_k": 10
    },
    {
      "query_id": "known-shot-zh",
      "language": "zh",
      "query_text": "一列火车穿过积雪的山地",
      "expected_segment": {
        "clip_id": "REPLACE_WITH_KNOWN_CLIP_ID",
        "attempt_id": "REPLACE_WITH_KNOWN_ATTEMPT_ID",
        "segment_index": 0
      },
      "top_k": 10
    }
  ]
}
~~~

示例文本和身份都是占位说明，必须替换为这批素材中人工确认的真实可见画面与精确
segment identity。输入 <code>query_id</code> 必须是唯一的安全 ASCII 标识；正式
self-test receipt 会改用 <code>canary-001-en</code> 等不透明公开 ID，并只保留查询
文本 SHA。

~~~powershell
$Canaries = Join-Path $RunRoot "RETRIEVAL_CANARIES.private.json"
$Selftest = Join-Path $RunRoot "RETRIEVAL_SELFTEST.json"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_retrieval_selftest.ps1 -Database "$RetrievalDb" -Contract "$Contract" -Canaries "$Canaries" -ModelBundleLock "$BundleLock" -ExpectedBundleSha256 "$BundleSha" -Device "cuda" -OutputJson "$Selftest"
if ($LASTEXITCODE -ne 0) { throw "bilingual retrieval self-test failed" }
~~~

每个 canary 会在同一数据库上运行两次并要求排序一致；目标 segment 必须进入 top-k。
receipt 必须同时覆盖 <code>zh</code> 与 <code>en</code>、两种语言至少共享一个目标、
所有 case 均 passed，并证明 <code>database_sha256_before</code> 等于
<code>database_sha256_after</code>。self-test 输出是 create-new/no-clobber。

不要为了“过测”而改 expected segment。若真实召回失败，应保留失败证据，重新核对
查询是否准确描述可见像素；仍失败则模型质量门未通过，不得进入 delivery。

## 8. Immutable Windows delivery

Delivery builder 只接受一个严格 production accepted build 及其 accepted bilingual
self-test。它不下载或运行模型。

~~~powershell
$Delivery = Join-Path $Workspace "results\retrieval-v1-build43-delivery-v001"
$DeliveryReceipt = Join-Path $RunRoot "DELIVERY_BUILD_001.json"
$DeliveryVersion = 2
$ProjectId = "native-video-v9-r2-dji_001-retrieval-v1"
$ProjectName = "Native Video v9-r2 Retrieval v1 Build43"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\build_retrieval_delivery.ps1 -Database "$RetrievalDb" -SourceDatabase "$SourceDb" -Selftest "$Selftest" -OutputDirectory "$Delivery" -MacReferenceRoot "$MacReference" -ProjectId "$ProjectId" -ProjectName "$ProjectName" -DeliveryVersion $DeliveryVersion -OutputJson "$DeliveryReceipt"
if ($LASTEXITCODE -ne 0) { throw "immutable retrieval delivery failed" }
~~~

<code>DeliveryVersion</code> 是包的正整数版本，不是 Retrieval contract 版本。每次
重建选择新的未使用目录和版本；builder 不覆盖已有目录、ZIP、
<code>.zip.sha256</code> 或外部 receipt。

发布目录必须精确且平铺包含 11 个文件：

~~~text
semantic-index.sqlite
IMPORT_MANIFEST.json
CHECKSUMS.sha256
DELIVERY_LOCK.json
FINAL_ACCEPTANCE_SUMMARY.json
RETRIEVAL_CONTRACT.json
RETRIEVAL_SELFTEST.json
DATABASE_SCHEMA.sql
DATABASE_DICTIONARY.md
RETRIEVAL_V1_SCHEMA.sql
RETRIEVAL_V1_FROZEN_CONTRACT.md
~~~

同级还会发布 <code>&lt;delivery&gt;.zip</code> 和
<code>&lt;delivery&gt;.zip.sha256</code>。包内不得出现源视频、抽帧图片、代理、
模型权重、缓存、Python bytecode、子目录、symlink/junction/reparse point、特殊
文件或硬链接。

在原子发布前，builder 会：

1. 重新核对 authority 与 Mac reference 脚本摘要；
2. 运行 Build43 strict retrieval validator；
3. 创建 ZIP 并用 Build43 importer 在隔离临时目录做一次真实导入；
4. 再次核对 staging、ZIP、输入数据库和 authority 未变化；
5. 最后发布目录、ZIP 和 SHA 文件。

任何核心 staging、validator/importer 门禁、输入复验或目录/ZIP/SHA 三件套发布步骤
失败，都不得产生 accepted delivery。可选的外部 <code>OutputJson</code> 在这三个核心
产物成功发布后才以 create-new/no-clobber 方式写出；若其路径在构建期间被其他写入者
占用或 receipt 发布本身失败，CLI 会返回非零，但已经完整发布并通过门禁的目录、ZIP
和 <code>.zip.sha256</code> 仍可能存在。此时不得覆盖竞争文件或删除核心产物；先独立
复验三件套并记录 receipt 发布失败。若流程强制要求该外部 receipt，应改用新的 delivery
版本、未使用的目录/ZIP/SHA 路径和新的 receipt 路径重建。

## 9. Mac 对端验收

把 delivery ZIP、其 <code>.sha256</code> 文件，以及对端已有的 Build43
<code>mac-acceptance-reference</code> 放在 Mac 本地。模型权重和源媒体不随 delivery
传输。

先运行冻结回归：

~~~bash
cd "/path/to/mac-acceptance-reference"
python3 -B -m unittest discover -s tests -p "test_native_video_retrieval_v1_contract.py"
~~~

预期 13/13。然后在 ZIP 所在目录验证外层摘要：

~~~bash
cd "/path/to/windows-delivery"
shasum -a 256 -c "retrieval-v1-build43-delivery-v001.zip.sha256"
~~~

使用 Build43 importer 验证并导入到一个新的数据库根目录：

~~~bash
cd "/path/to/mac-acceptance-reference"
python3 -B scripts/native_video_v9_import.py \
  "/path/to/windows-delivery/retrieval-v1-build43-delivery-v001.zip" \
  --database-root "/path/to/native-video-databases" \
  --receipt "/path/to/receipts/retrieval-v1-build43-import-v001.json"
~~~

Windows delivery builder 在打包前强制精确、平铺的 11 文件 allowlist。冻结 Mac
importer 负责验证 ZIP 路径安全、必需文件、CHECKSUMS、manifest/lock/acceptance、
冻结 contract/self-test、SQLite SHA、schema、build receipt、向量和 accepted 门禁，
并且不修改数据库；不要把“精确 11 文件”错误归因于 importer 单独提供的门禁。先不
要传 <code>--activate</code>；待 receipt 经人工复核后，再按 Mac 端既有版本切换流程
激活。

需要独立运行 strict validator 时，先安全解压 delivery，再执行：

~~~bash
cd "/path/to/mac-acceptance-reference"
python3 -B scripts/native_video_retrieval_v1_validate.py \
  "/path/to/extracted-delivery/semantic-index.sqlite" \
  --source-database "/path/to/accepted-v9-r2-base.sqlite" \
  --contract "/path/to/extracted-delivery/RETRIEVAL_CONTRACT.json" \
  --contract-schema "contracts/retrieval_contract.schema.json" \
  --expected-database-sha256 "SHA_FROM_IMPORT_MANIFEST" \
  --output "/path/to/receipts/retrieval-v1-build43-validator-v001.json"
~~~

这里的 expected database SHA 必须逐字取自该 delivery 的
<code>IMPORT_MANIFEST.json</code>，不能填 Build43 输入库 SHA。

## 10. 故障恢复

| 现象 | 正确处理 |
|---|---|
| 尚未获得模型批准 | 停在第 0 节；不下载、不锁定、不运行 embedding。 |
| frozen authority 或输入 DB SHA 不匹配 | 停止并找回原始 Build43 文件；不要修改权威或迁移输入库。 |
| bundle lock 已存在 | 不覆盖、不编辑；验证原锁，或在新的干净目录重新准备 bundle。 |
| bundle 多/少文件、摘要或 revision 不匹配 | 保留失败证据；重新取得获批 revision 的精确 allowlist 并在新目录锁定。 |
| source video SHA 不匹配 | 停止；恢复数据库记录对应的原始视频字节。不得对变化媒体 resume。 |
| 输入或输出存在 SQLite sidecar | 正常关闭持有者并安全 checkpoint；不要删除活动 sidecar。 |
| production 在输出副本创建后失败 | 若副本存在，保留 failed build receipt；修复根因后仅用完全相同身份加 <code>Resume</code>，并使用新的外部 JSON/contract 路径。若回执恢复本身无法安全完成，程序会删除仅本次新建副本，此时用全新输出路径重跑。 |
| accepted resume 改变了 DB SHA | 视为严重不变量失败；隔离该输出，不交付。 |
| search/self-test contract、bundle 或 vector 校验失败 | 不绕过校验；核对同一 accepted build、contract 和 lock。 |
| bilingual target 未召回 | 先核对人工可见真值与查询；真实失败即停止 delivery，不移动 expected target 来过测。 |
| delivery 路径已存在 | 选择新的版本化目录、ZIP 和 receipt 名；不删除或覆盖旧 delivery。 |
| Mac importer/validator 失败 | 保留 ZIP 和 receipt，回到 Windows 修复后发布全新版本；不要在 Mac 修改冻结脚本放宽门禁。 |

## 11. 最终交接记录

每次 accepted 运行至少记录：

- 输入 v9-r2 数据库绝对路径和固定 SHA；
- 输出 retrieval 数据库绝对路径及其关闭后的 SHA；
- model ID、immutable revision、license、bundle SHA、processor SHA、
  model contract SHA；
- expected/embedded/failed segment counts、dimension、<code>float16-le</code>；
- source video mismatch count、source before/after SHA；
- Qwen/Gemma run count before/after、parsed-output SHA before/after；
- integrity check、foreign-key check、automatic verified count；
- bilingual self-test SHA、delivery contract SHA；
- exact test/build/search/self-test/delivery 命令和退出码；
- delivery 目录、ZIP、ZIP SHA 文件与 Mac validator/import receipt；
- 已知限制。

Build43 的 10 clips / 32 segments 只能证明实现对该批数据完整覆盖并通过结构门禁；
检索质量必须由真实中英文 canary 和后续更广泛评测单独证明。
