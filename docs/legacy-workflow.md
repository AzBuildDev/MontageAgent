<!-- Review packaging change: absolute dummy paths replaced with relative examples. -->
# Windows Native Video v8/v9

## 本地视频语义 App（当前产品）

“本地视频语义”是面向日常素材检索的真实 Windows x64 WinForms 原生应用，
不是网页壳。App 不启动 HTTP 服务，不调用 Edge app 模式，也不嵌入浏览器或
WebView；原生界面仅通过 UTF-8 JSONL 管道连接本机 Python 桥接进程，视频、
帧、模型输入输出和搜索词均留在本机。

当前产品功能严格限定为这一条本地链路：

1. 在 App 中选择本地视频文件夹后，先查看全部受支持视频的数量、相对位置、
   时长、分辨率、帧率、编码、像素格式、码率和文件大小。列表默认全选，可全选、
   全不选或逐项取消；只有最终勾选的视频会进入后续分析、editing index 和
   Retrieval v1 索引。App 不会移动或复制未选与已选原片。
2. 使用固定的离线 Qwen/Gemma 流程完成严格语义分析与盲审。
3. 从验收后的语义库确定性构建 v9 editing index。
4. 使用批准并锁定哈希的 SigLIP2 模型包构建 Retrieval v1 索引。
5. 在同一原生界面输入中文或英文自然语言，检索匹配的视频时间段。
6. 选择结果后由本机播放器打开原片的准确起止时间段；App 不复制源视频，
   也不生成派生视频。
7. 底部“运行详情”可查看当前阶段、文件、模型角色、完成量、速度、平均耗时、
   ETA，以及 GPU/显存/温度/功耗和 CPU/内存/磁盘吞吐。详情默认收起，分析
   开始时自动展开，也可在运行中手动收起。

运行详情中的 GPU 与系统数据是约每秒一次的本机快照；任务完成、停止或失败后
会保留并明确标为“最后快照”。速度和 ETA 是当前阶段根据已完成单元计算的估算，
模型加载或尚无完成单元时显示未知，不伪造数值。

只编译原生 EXE：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\build_native_video_semantic_app.ps1
```

生成位置为 `dist\Native Video Semantic\Native Video Semantic.exe`。安装并写入
严格绑定的数据库、合同和模型包配置，同时创建桌面与开始菜单快捷方式：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\install_native_video_semantic_app.ps1 `
  -Database ".\example\accepted\semantic-index-retrieval-v1.sqlite" `
  -Contract ".\example\accepted\RETRIEVAL_CONTRACT.json" `
  -ModelBundleLock ".\example\approved-model\RETRIEVAL_MODEL_BUNDLE_LOCK.json" `
  -ExpectedBundleSha256 "<批准的 64 位 bundle SHA-256>"
```

安装器和 App bridge 都会在启动/写入配置前只读复验 lock 所在目录的完整文件
库存、每个文件摘要、bundle SHA-256，以及 `RETRIEVAL_CONTRACT.json` 中锁定的
model ID、revision 和 processor SHA-256。把 lock 单独复制到 delivery 目录而不
带上同一 bundle 会立即失败，不会等到长时间检索后才报错。

若 `ffplay.exe` 不在 `PATH` 中，可在安装命令末尾显式添加
`-FFplayExe ".\example\ffplay.exe"`。安装不会打包视频、模型或 Python
虚拟环境；应用继续严格使用当前工作区及已批准的本地资源。

若批准的 Qwen/Gemma 离线 Hugging Face 缓存不在项目目录，可在安装时显式
传入 `-ModelCacheRoot ".\example\models"`。该路径是 `HF_HOME` 根目录，
应用会同时固定使用其 `hub` 子目录，并保持 `HF_HUB_OFFLINE=1` 与
`TRANSFORMERS_OFFLINE=1`；不会下载模型、修改 revision 或回退到在线模式。
省略该参数时，直接调用 `scripts\analyze_videos.ps1` 仍使用原来的
`<ProjectRoot>\models` 默认值。

## 旧版 Windows 生产工作台（内部/开发工具，不属于当前 App）

> 本节记录的是旧版生产控制与开发诊断工具。它不属于“本地视频语义 App”，
> 不会被 `build_native_video_semantic_app.ps1` 或
> `install_native_video_semantic_app.ps1` 打包，也不是面向当前产品用户的界面。

生产工作台把运行状态放在独立的 `project.sqlite` 中，不修改正式
`semantic-index.sqlite`。它提供素材预检、断点队列、异常复核、质量指标、
严格验收和版本化 Mac 交付。

创建项目：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\manage_native_video_project.ps1 `
  -Action Create `
  -ProjectDirectory ".\example\project-control" `
  -Name "Japan Trip" `
  -MediaRoot ".\example\videos" `
  -SemanticDatabase ".\example\semantic-index-v9.sqlite"
```

启动本地工作台：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\start_native_video_workbench.ps1 `
  -ProjectDatabase ".\example\project-control\project.sqlite"
```

### 旧版工作台封装（仅内部开发留档）

可以将工作台编译为轻量 Windows EXE，并同时创建桌面与开始菜单快捷方式：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\install_native_video_workbench_app.ps1 `
  -ProjectDatabase ".\example\project-control\project.sqlite"
```

生成位置为 `dist\Native Video Workbench\Native Video Workbench.exe`，桌面和
开始菜单入口名称均为 `Native Video 工作台`。启动器使用 Windows 自带 Edge
的 app 模式打开无标签应用窗口，Python 服务隐藏运行且仍只监听
`127.0.0.1`。它不复制视频、模型或虚拟环境，因此 EXE 必须与当前工作区配套
使用。

应用窗口与本地服务严格一对一：打开 App 后才启动服务，关闭 App 窗口后立即
结束本次 Edge 进程树和 Python 服务。关闭窗口也会中断尚未完成的分析、预检
或交付，因此需要继续后台任务时不要关闭 App。安装脚本会自动选择最新
`project.sqlite`，但生产环境建议显式传入路径。

界面状态轮询通过 SQLite 只读连接读取 `project.sqlite`，不会在每次刷新时
重复执行建表或迁移；短时间并发刷新会合并读取。遇到瞬时写锁时继续显示最近
一次有效状态并标记“数据库繁忙”，不会再误报成本地服务断开。

启动器诊断：

```powershell
Start-Process `
  -FilePath ".\dist\Native Video Workbench\Native Video Workbench.exe" `
  -ArgumentList "--self-test" `
  -Wait
Start-Process `
  -FilePath ".\dist\Native Video Workbench\Native Video Workbench.exe" `
  -ArgumentList "--smoke-test" `
  -Wait
```

只移除快捷方式，不删除项目或媒体：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\uninstall_native_video_workbench_app.ps1
```

工作台只监听 `127.0.0.1`，不加载云端脚本。生产控制命令也可以直接运行：

新版界面采用深色专业工作站布局，Windows 端只负责素材预检、模型分析、
异常复核、严格验收与 Mac 交付，不提供虚假的剪辑时间线。界面包含：

- 启动分析固定为三步：先“素材预检”（只检查解码、规格、SHA、缺失、变更
  和重复，不运行模型），再“建立缺失任务”，最后“启动分析”。
- 项目总览为预检、建任务、Qwen、Gemma、质量验收和 Mac 数据包分别显示
  真实进度；素材页显示预检当前文件、完成数量、百分比和耗时，分析页继续
  拆分 Qwen、Gemma 盲审与冲突综合的阶段进度。
- 指向已存在正式 `semantic-index.sqlite` 的项目会以只读验收模式打开；界面
  会明确锁定预检、建任务和启动分析。继续分析应创建独立工作项目并使用新的
  语义数据库路径，不能把正式验收库改回可写。
- 素材或文件夹拖入后，先显示设备、分辨率、帧率、编码、位深/像素格式、
  色彩空间、码率、时长与文件大小；未知字段保持未知，不猜测。
- 浏览器拖入不会上传或复制大视频。工作台只把文件名、大小和相对路径与
  已配置的 `media_root` 做本地匹配；根目录外、重名歧义或 SHA 不一致的素材
  不会进入正式任务。
- 可只对匹配素材做预检，并在预检成功后只建立所选任务；空选择不会退化为
  全量预检或全量入队。
- 分析页从真实 CUDA 角色完成日志显示当前阶段、速度、预计剩余时间和队列
  总进度。速度与 ETA 明确标为阶段估算，任务未运行时不显示伪造进度。
- 项目页和验收页显示 RTX GPU、显存、磁盘空间、稳定/候选/争议事实以及
  自动剪辑可用事实。模型一致率低只作为警告，不会覆盖严格验收结论。
- 操作期间自动禁用冲突按钮；轮询会在活动、空闲和窗口隐藏时自适应降频，
  并支持键盘导航、减少动态效果、减少透明度和高对比度偏好。

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage_native_video_project.ps1 -Action Preflight `
  -ProjectDatabase ".\example\project-control\project.sqlite"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage_native_video_project.ps1 -Action Enqueue `
  -ProjectDatabase ".\example\project-control\project.sqlite"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage_native_video_project.ps1 -Action Run `
  -ProjectDatabase ".\example\project-control\project.sqlite"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage_native_video_project.ps1 -Action Quality `
  -ProjectDatabase ".\example\project-control\project.sqlite"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\scripts\manage_native_video_project.ps1 -Action Deliver `
  -ProjectDatabase ".\example\project-control\project.sqlite"
```

暂停会在当前单视频任务完成后停止取新任务；取消才会终止活动子进程。
`missing_only` 恢复只补当前匹配 attempt 缺失的角色或 chunk。需要重新运行
完整模型组合时必须使用新的 attempt，不能替换旧 run。

正式 Mac 交付每次生成新的 `_delivery_vNNN` 目录和 ZIP，且必须通过完整媒体
重放严格审计、immutable SQLite 打开、SHA-256、完整性、外键和无自动
`verified` 检查。Mac 自动规划只使用 `stable_facts` 中
`usable_for_auto_edit=true` 的事实。

## Native Video v9 editing index

v9 adds a deterministic editing-index layer beside the v8 semantic reports. It
does not overwrite `native_video_reports.final_report_json`, does not create new
Qwen/Gemma runs, and does not modify source videos. The builder copies a closed
v8 SQLite database, adds only v9 tables, replays cached A/B/C parsed reports,
re-decodes the recorded RGB24 sample plan from the original media, and writes
field-level evidence plus `stable_facts`, `candidate_facts`, and
`disputed_facts`.

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\build_editing_index.ps1 `
  -Database ".\example\semantic-index-v8-final.sqlite" `
  -OutputDatabase ".\example\semantic-index-v9-editing.sqlite" `
  -OutputDir ".\example\v9-delivery" `
  -OutputJson ".\example\v9-delivery\FINAL_V9_EDITING_INDEX_ACCEPTANCE.json"
```

The v9 status is separate from the v8 semantic status:

- `semantic_status` records the v9 deterministic semantic review outcome while
  preserving the original v8 `final_status` in `original_final_status`.
- `editing_status` is one of `index_ready`, `index_limited`, or
  `technical_failure`.
- `needs_review`, `rejected_machine_conflict`, and `unverified` always map to
  `index_limited` when the editing index itself remains technically valid.
- `index_ready` requires at least one promotable, sample-grounded stable fact
  from both independent model roles in every segment. Technical evidence and
  deterministic canvas geometry alone cannot promote a segment.

Strict audit remains read-only. When v9 tables are present it also verifies
current editing indexes, policy applications, fact-to-evidence references,
normalized segment rows, model-run identity, and that v9 did not add model runs
or alter parsed outputs. It locally re-decodes the recorded RGB24 samples and
rebuilds evidence, facts, segments, and indexes before accepting a v9 database.
It does not run Qwen or Gemma and does not write frames to disk.

`--skip-video-decode` is not a supported builder option. A diagnostic build
performed through the Python API with decoding disabled is always
`technical_failure` and cannot pass acceptance. `--database-only` on the audit
command is diagnostic only and cannot formally accept a database containing
current v9 indexes.

## Native Video retrieval v1

Retrieval v1 is an independent additive layer built from a closed v9-r2
database copy. Phase 1 implements only the SQLite contract, little-endian
float16 vector validation, failure receipts, and safe resume. It does not
download or run a visual-text model and cannot create a production-accepted
retrieval build.

The frozen cross-platform authority is checked into
`docs/native-video-v9-r2/RETRIEVAL_V1_FROZEN_CONTRACT.md`,
`docs/native-video-v9-r2/RETRIEVAL_V1_SCHEMA.sql`, and the two JSON schemas in
`contracts/`. The builder applies that SQL file directly and does not add a
retrieval row to the v9-r2 `schema_migrations` table.

The contract-only structural test entry point is:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass `
  -File .\scripts\build_retrieval_index.ps1 `
  -Database ".\example\accepted-v9-r2.sqlite" `
  -OutputDatabase ".\example\retrieval-contract-test.sqlite" `
  -FakeVectorsForTesting `
  -OutputJson ".\example\RETRIEVAL_CONTRACT_TEST.json"
```

Fake vectors are deterministic segment-identity fixtures. They are not
derived from pixels. A successful structural run reports
`contract_test_passed` externally, while its SQLite build row remains
non-production `failed`; it never writes `status='accepted'`. Fake vectors
must never be used to claim retrieval quality. `-OutputJson` is published
atomically with create-new/no-clobber semantics. If a competing writer wins
after the structural database is built, rerun against that same database with
`-Resume` and a new receipt path; never overwrite earlier evidence.

Build43 also includes a separate production RGB-pixel builder, strict local
model-bundle lock, read-only search, bilingual self-test, and immutable Mac
delivery path. These production entry points have no download path and must
not run until the user approves an exact model ID, immutable revision,
license, allowlist byte size, dimension, and cross-platform plan. See the
[Build43 Windows runbook](native-video-v9-r2/RETRIEVAL_V1_WINDOWS_RUNBOOK.md)
for the complete operator workflow.

Retrieval rows do not modify v9 facts, editor tags, semantic status, editing
status, parsed model output, or Qwen/Gemma runs.

## Native Video Retrieval v2（审核级别）

Retrieval v2 是面向 App 三种审核级别的独立交付合同；它不改变冻结的
Retrieval v1 合同或 SQLite DDL。v2 复用同一份封闭 v9-r2 副本、RGB24 重放、
float16 little-endian 向量表和只读检索代码，但把模式、角色 coverage、模型
身份、源库哈希和 build gate 写入外部 `RETRIEVAL_V2_CONTRACT.json`。

| 模式 | 实际模型角色 | 资格与能力 |
|---|---|---|
| `fast` | Qwen generator | `unverified` / `index_limited`，允许候选语义检索，不允许自动剪辑 |
| `standard` | Qwen generator + Gemma blind reviewer | 不调用第三模型；一致事实按 v9 策略决定资格，分歧保留 |
| `conflict_review` | 双审；仅真实 A/B 分歧或完整性争议 chunk 调用 Gemma adjudicator | 原始 A/B 分歧永久保留，裁决不是第三票 |

App 的可选审核级别统一走以下独立入口；未显式选择审核级别的旧 Python
直接调用仍使用私有 `legacy_full` 路径并保持 Retrieval v1 三角色门禁：

```powershell
.\.venv\python.exe scripts\build_native_video_retrieval_v2.py `
  ".\example\accepted\semantic-index-v9.sqlite" `
  --output-database ".\example\generation\semantic-index.sqlite" `
  --bundle-lock ".\example\approved\RETRIEVAL_MODEL_BUNDLE_LOCK.json" `
  --expected-bundle-sha256 "<approved bundle SHA-256>" `
  --review-mode standard `
  --source-root-override ".\example\videos" `
  --device cuda `
  --output-json ".\example\generation\RETRIEVAL_V2_BUILD_SUMMARY.json" `
  --output-contract ".\example\generation\RETRIEVAL_V2_CONTRACT.json"
```

`scripts/search_native_video_retrieval_v2.py` 会先通过 v2 contract、冻结存储
表、accepted receipt、角色 coverage、模型 revision/hash 和基库内容哈希，
再以 immutable SQLite 连接执行中文或英文检索；搜索前后数据库字节哈希必须
一致。v2 的 SQLite build row 仍使用冻结 DDL 允许的 v1 storage marker，绝不
声称与 v1 external contract 兼容。

本项目在 Windows RTX 5080 上本地分析视频。Qwen 生成语义报告，Gemma
独立盲审并生成最终综合描述；确定性的 Python 策略负责 JSON 校验、采样回执、
冲突和最终状态。

## 安全边界

- 不安装、启动或控制 DaVinci Resolve。
- 不修改源视频，也不生成 JPEG、PNG 或派生视频。
- 视频、解码帧、像素、模型报告均不发送给 DeepSeek、Claude API 或其他云端。
- Claude Code 只用于文字指令和本地命令编排；视觉模型全部在 RTX 5080 本地运行。
- 自动流程绝不写入 `verified`，最高自动状态为 `machine_reviewed`。
- 结果写入独立 SQLite；正式库或待审计库先复制，再迁移或重判。

## 唯一入口

启动使用现有 DeepSeek 文字路由的 Claude Code：

```powershell
Set-Location -LiteralPath "<workspace-root>"
.\start_video_semantic_agent.ps1
```

启动普通官方 Claude Code，并忽略当前进程中的 DeepSeek 路由变量：

```powershell
Set-Location -LiteralPath "<workspace-root>"
.\start_video_semantic_agent.ps1 -OfficialClaude
```

Claude Code 执行视频分析时只调用：

```powershell
.\scripts\analyze_videos.ps1 `
  -InputRoot ".\example\videos" `
  -OutputDatabase ".\example\results\semantic-index.sqlite" `
  -Detail balanced `
  -MaxVideos 10 `
  -ExpectedCount 10 `
  -Resume
```

不要直接调用 worker，也不要把输出放入 `semantic_databases`。`--resume`
只复用身份、模型、采样、当前指针和审核策略均通过校验的结果。

## 固定参数

| 模式 | 最大边长 | 状态 |
|---|---:|---|
| `fast` | 960 | 已支持 |
| `balanced` | 960 | RTX 5080 日常默认 |
| `high` | 1920 | 仅实验 |

共同参数为 2 fps、10 秒 chunk、2 秒 overlap、4096 max tokens、temperature
0、thinking disabled。模型和 revision 记录在
`config/windows_runtime.json`，运行时强制 Hugging Face/Transformers 离线。

## 审核规则

- moving 与 static：soft conflict，最终 `needs_review`。
- moving 与 unknown 不自动构成冲突；unknown 会降低关键声明覆盖率。
- day 与 night、indoor 与 outdoor、subject static 与 moving 均为 soft conflict。
- 人物、可见内容、烧录文字或严重质量问题的 grounded present/absent 对立为 hard conflict。
- adjudicator 只提供候选综合描述，不能清除 A/B 冲突，也不能推翻 A/B 已一致的具体声明。

## 验证

```powershell
.\.venv\python.exe -m unittest discover -s tests -v
ruff check scripts tests
.\.venv\python.exe -m compileall -q scripts tests
.\.venv\python.exe scripts\audit_native_video_db.py `
  ".\example\results\semantic-index.sqlite" `
  --expected-count 10
```

严格数据库审计拒绝技术性 `unverified`、缺失角色、未完成 attempt、采样回执
不一致、当前指针身份错误、无法从原始 stdout 重放的 parsed JSON、策略应用
不一致、外键错误和自动 `verified`。

## 主要文件

- `scripts/native_video_production.py`：项目库、预检、队列、复核、质量和交付。
- `scripts/native_video_workbench.py`：仅本机可访问的工作台服务。
- `scripts/manage_native_video_project.ps1`：生产控制统一命令入口。
- `start_native_video_workbench.ps1`：Windows 工作台启动入口。
- `scripts/analyze_videos.ps1`：唯一稳定分析入口。
- `scripts/native_video_pipeline.py`：分块、缓存、三角色调度、恢复和发布。
- `scripts/native_video_cuda_backend.py`：持久 CUDA worker、超时、stderr 排空和重启。
- `scripts/native_video_cuda_runner.py`：本地模型执行与 JSONL worker 协议。
- `scripts/native_video_contract.py`：完整 JSON schema 和冲突策略。
- `scripts/rejudge_native_video_v8.py`：在新数据库副本上执行零模型调用重判。
- `scripts/audit_native_video_db.py`：只读严格数据库门禁。
- `CLAUDE.md`：Claude Code 的本地执行边界。

## 公开源码边界

项目源码采用 Apache-2.0；外部模型、FFmpeg 和 Python 依赖继续受各自许可
约束，详见 `THIRD_PARTY_NOTICES.md`。模型权重、数据库、媒体、缓存、日志、
凭据和构建产物不属于公开源码。

生成 allowlist 公开源码包：

```powershell
python scripts/export_public_source.py --output path/to/public-source.zip
```

该导出器只接受声明过的源码/文档根目录，并拒绝链接、硬链接、超大文件及
敏感或运行时文件类型。私有素材和真实模型 canary 只在本机运行，公共 CI
不接触这些资源。

## Semantic-claims release identity matrix

The following identities are a single release cohort. Do not mix reports,
cached runs, resumptions, editing indexes, or acceptance receipts across rows
from another cohort.

| Layer | Exact identity |
|---|---|
| Semantic contract | `native-video-v8-contract-3-frame-grounded-closed-claims` |
| Review/conflict policy | `native-video-v8-review-2-closed-claims` |
| Model prompt | `native-video-v8-prompt-frame-grounded-closed-claims-v1` |
| Generation compatibility | `native-video-v8-generation-profile-6-frame-grounded-claims` |
| Policy-application integrity | `native-video-v8-policy-application-integrity-6-frame-grounded-claims` |
| Editing policy | `native-video-v9-editing-index-3-closed-claims` |
| Windows runtime | `native-video-v8-windows-runtime-7` |
| Production software | `native-video-windows-production-2` |
| Production acceptance policy | `native-video-production-acceptance-2` |
| Native desktop app | `1.1.0` |
| C# assembly/file version | `1.1.0.0` |
| Maximum generation tokens | `4096` |

These behavior and policy revisions do not rename an already-deployed
physical database layout. `NATIVE_VIDEO_SCHEMA_VERSION`, the physical schema
marker, remains `native-video-v9-editing-index-2-evidence-bound`, and
`PRODUCTION_SCHEMA_VERSION` remains `native-video-production-control-1`.
`docs/native-video-v9-r2/DATABASE_DICTIONARY.md` is a frozen delivery-authority
snapshot. Any older policy identity shown in that frozen file documents the
snapshot only and must not be treated as the current semantic-claims policy.
The executable constants and the matrix above are the current release cohort;
the frozen dictionary must not be edited to make its display values match.

## Installation candidate 1.2.0 (2026-11-29)

See installer/ACCEPTANCE.md and DEPENDENCY-DISTRIBUTION.md. Added per-user MSI project, an independent base first-run entry, fixed official download/hash locks, real discovery/probe scan, and clean/production acceptance automation. This is a Mac-review installation candidate; complete fresh-library native workflow, approved full semantic bootstrap, clean VM installation/uninstall and real production inference remain release gates. The original native implementation was preserved byte-for-byte. The new base scan does not claim Retrieval v2 index acceptance.
