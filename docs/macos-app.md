# macOS application

Montage Agent is a SwiftUI executable targeting macOS 14. The app hosts the
conversation and review UI while local Python workers create and validate
artifacts. It does not embed Claude CLI, Python, Node, FFmpeg, model weights or
DaVinci Resolve.

For a separate data workspace with versioned support code and recoverable local
updates, see [local installation](macos-installation.md). That tool does not
bundle the external runtimes or provide automatic project-path migration.

## 当前候选版：连接与续做

本机验收使用 `dist/Montage Agent Software Candidate v12.1 20261020.app`，
窗口名称为 Montage Connection Candidate v12.1。正式版仍保留。
本节描述当前操作方式，不表示全流程、异常恢复和不同素材的日常稳定性已全部验收。
验收状态见本机工作区 `.planning/2026-10-26-official-mcp-implementation/progress.md`。

在“制作工作台”选择要继续的任务，打开“Resolve 本地连接”，点击“启动并核验连接”。
软件会启动 Resolve、准备本地会话并核对项目和时间线。无需切换控制台语言或粘贴命令。
已有任务从本地项目管理器恢复绑定项目；全新任务使用独立的空连接项目开始准备。
若 Resolve 已打开其他项目，或项目名称、原生身份不匹配，软件会停止并显示原因。
不需要为此更新 Resolve 或使用 Blackmagic Cloud。

首次使用时，按系统提示允许当前候选软件的辅助功能权限，以及控制 System Events
所需的自动化权限；文稿文件夹或外接素材盘也可能单独请求访问。只授权当前候选版。
系统要求触控 ID 或密码时，在系统窗口完成验证，不把密码输入对话。

回到对话后，选择“准备剪辑”，输入“继续当前任务”和剩余要求。软件把当前计划、
校验值、阶段和回执交给剪辑助手，并在当前任务相关工具的批准前重新读取任务状态。
准备方案、写入 Resolve 和播放确认仍分开处理。切换任务会使旧任务的执行批准失效。
调色产生的新副本仍需画面复核；音乐准备完成也不等于已经导入或完成听审。

重开软件可以读取已有任务。聊天记录、运行中的请求和批准不会因此自动恢复。
“恢复上一条指令”只把文字放入讨论模式草稿，不自动发送或重放操作。
继续前先确认工作台显示的任务、阶段和下一步，再申请剩余操作。

### 一句话制作与杜比视界

在“新片制作”选择“按想法剪”或“按参考片剪”，先设定“选片范围”，填写需求后点击“确认剪辑设置”。本地范围只使用所选目录内已有验证索引的视频。按参考片剪时，分别选择参考片和自己的 Windows 素材索引或素材清单。
例如「用这批素材做一条 45 秒旅行短片，配乐，做成杜比视界」。写明需要的交付格式即可。
确认页分别选择选片模型和画面检查模型，续做时沿用任务记录里的两项选择。
需要添加其他模型时，在“设置 → 剪辑模型 → 添加 API”填写 HTTPS 基础地址、模型 ID
和密钥。当前添加入口支持 Anthropic Messages 兼容接口。软件用合成图检查图像识别和
工具调用，密钥存入 macOS 钥匙串。任务续做时读取原模型，模型调用失败时显示错误。

软件从选中的素材和已有语义证据判断片型，保留支持判断的镜头依据。Resolve 先核对片源
色域和传递函数，完成技术还原及镜头匹配，再应用与素材和需求相符的风格。
技术色彩证据不足时，工作台会提示核对对应镜头。

需要接续时，点击“继续已有项目”，在“制作项目”中打开同一任务并查看当前步骤。若提示配乐缺项，就从
音乐库选择一首，或指定本地音频。遇到连接中断，先从工作台核验同一任务的 Resolve
连接，再从显示的阶段继续。显示“操作结果待核对”时，先读回 Resolve 的现有结果。

杜比视界任务会在 HDR 调色和图检通过后分析动态元数据。交付目录中
`Master.mov` 是带配乐的 PQ 母版，`Master-DolbyVision.xml` 是配套的 Dolby Vision
元数据。交付时保留两个文件。工作台播放器预览 PQ 母版。看完整条片、听完配乐，
确认画面和结尾后再提交播放确认。

### 图检授权与恢复

打开带图检续跑功能的候选版后，在“制作工作台”选中原任务，点击“继续制作”。
在“设置”开启“自动发送本工作区的图检静帧给 DeepSeek Flash”，软件就会将当前采样
和任务已有的图检对照图发到 `api.deepseek.com`。这项设置按工作区保存，可以随时关闭。

如果图检超时或软件关掉了，重开后仍从同一任务点“继续制作”。软件沿用已核验的批次，
用本地已保存的完整回复恢复进度。只有回执不确定的批次和后续待处理批次需要发送。
如果 Flash 发现画面异常，工作台会停在画面检查。成片导出后仍需播放、听审并确认。

| 软件提示或现象 | 下一步 |
| --- | --- |
| 辅助功能或自动化权限未允许 | 在系统设置为当前候选版授权，再从软件启动连接。 |
| 启动命令已提交，结果尚不确定 | 先刷新连接状态。保留本次记录，不连续提交启动命令。 |
| 会话到期或已停止 | 为当前任务重新启动并核验连接。连接核验不会重新剪辑、配乐或导出。 |
| 代码更新后要求重新连接 | 等当前原生操作返回，再建立新的本地会话。 |
| 项目或时间线绑定不匹配 | 核对工作台任务与 Resolve 当前项目；停止写入，不用另一项目冒充。 |
| 操作结果待核对 | 保留请求、准备记录和回执，先读回实际结果。不要删除记录解除门槛。 |
| DeepSeek 失败或任务读回失败 | 先检查错误和工作台回执；确认哪些步骤已完成，再明确继续未完成部分。 |

首次组装失败时，若“Resolve 本地连接”提供“只读核对失败操作”，先使用该入口。软件检查项目库全部文件夹；只有明确报告没有留下目标项目后，才可回到对话准备独立新任务。旧失败计划和未知请求继续保留，不删除记录后重试。若发现目标项目或证据不完整，先检查已有结果，不能据此新建一份重复剪辑。

应用冷启动一键连接已有本机验收记录，不能据此声称系统重启和所有项目状态均已通过。
素材范围也取决于当前入口：Windows/v9 清单与“本地已验证 FTS”是不同来源。
本地素材库制作入口正在候选版验收：在对话的“制作设置”中，选择“使用本地已验证素材库，选择素材目录…”。软件读取当前只读索引，将数据库、合同哈希和选定目录绑定到制作上下文。索引变化后需重新选择，不能沿用旧绑定。
“素材检索”可先检查候选内容和源文件；检索结果不代表剪辑已经获准或执行。当前本地来源用于对话中的按想法制作，不支持参考复刻或旧版运行入口。不要改写已有数据库来混合两个入口。

## Build

```bash
swift build -c release --package-path macos/MontageAgent
./scripts/build_macos_app.sh
```

The build script reads `packaging/macos-runtime-files.txt` for executable Bridge
inputs and `packaging/app-license-files.txt` for license evidence. It copies only
those reviewed Python files, checked-in contracts, and the closed license list
into the app bundle. The license resources include this project's Apache-2.0
text, third-party notices, the vendored Resolve MCP MIT text, the verbatim
OpenMontage AGPL-3.0 text, and the direct-integration record. The result is
ad-hoc signed for local testing and written to
`dist/Montage Agent.app`.

Ad-hoc signing is not a public distribution signature. A downloadable release
still needs a project signing identity, hardened runtime review and Apple
notarization.

For repeated local acceptance, explicitly select an existing signing identity:

```bash
security find-identity -v -p codesigning
MONTAGE_CODESIGN_IDENTITY='YOUR_EXISTING_CERTIFICATE_SHA1' \
MONTAGE_APP_BUNDLE_NAME='Montage Agent Signed Candidate.app' \
./scripts/build_macos_app.sh
```

The script uses that identity unchanged and verifies the staged bundle before
replacing an earlier output. A signing failure stops the build; it never falls
back to ad-hoc signing. It does not create certificates, export private keys,
change keychain access rules or grant file access. Empty identity values are
rejected. Leaving the variable unset keeps the original ad-hoc test build.

Ad-hoc builds have a code-hash-based identity that changes with the executable.
A certificate-signed build can retain its designated requirement across updates;
Apple describes this mechanism in [Code Designated Requirement](https://developer.apple.com/library/archive/technotes/tn2206/_index.html).
This does not itself authorize Documents or removable-volume access. An Apple
Development signature is for local development, not a notarized public release.


## First launch

Generate the checkout-local MCP configuration first:

```bash
./.venv/bin/python scripts/configure_montage_workspace.py --workspace "$PWD"
```

The app resolves Claude CLI from `MONTAGE_AGENT_CLAUDE_PATH`, `PATH`, the native
installer directory and both Homebrew prefixes. Saved Settings take precedence.
For a fresh profile, the App first recognizes a managed installation or developer
checkout from its bundle location, then uses environment/checkout discovery.
A managed installation reuses the selected external Python's logical venv path.
Settings exposes the final workspace, Python, Claude CLI and run-root paths.

Settings also offers **安装到新工作区** for an extracted clean release and existing
Python/Node executables. Install and use-workspace are separate confirmations;
installation alone does not switch projects. It does not prepare dependencies,
copy credentials or migrate databases/media. See `docs/macos-installation.md`.

**迁移到新工作区** separately copies an original workspace into inactive
history within a new installation. Select a clean release, the old workspace,
new destination and existing Python/Node. The optional Retrieval v2 activation
reuses the frozen importer; it never edits the old index. Copying and switching
the App profile have separate confirmations. Only this App's idle conversation
connection is suspended; another source App or worker still blocks copying.
Current production and profile changes are reserved until copying finishes.

The result identifies the history directory and whether a new read-only index
pointer was activated. Live tasks remain empty: old approvals, provider settings,
runtime bindings and external media are not activated or copied into live tasks.
Private settings remain in the inactive archive, not in the result log. Prepare
dependencies and configure engine/media/provider/semantic policy before production.

The workbench's **迁移历史项目** reads archived OpenMontage projects separately
from live tasks. Missing creative files remain visible with a reason; historical
final approvals are labelled as historical. **恢复为新剪辑计划…** requires explicit
confirmation and uses the current index, media paths and existing semantic policy.
It preserves original story choices and source ranges, checks reference bindings,
and creates a new unapproved task. Preparation does not call an API or Resolve.
It does not restore the old native timeline, grades, transitions, soundtrack,
picture checks or final export. Those stages remain in the archive and require
separate continuation. Missing material or reference evidence stops preparation
rather than substituting a new story or discarding the reference.

**准备完整原生项目恢复…** is separate from basic-plan recovery. It is available
only for a final native checkpoint bound to the archived project. Preparation
validates that snapshot, records current material mappings and copies the bound
prepared soundtrack; it does not open Resolve. A second workbench confirmation
imports one independent project, creates its working duplicate, relinks the
exact media and reads back cuts, geometry, project settings, grade versions,
effect parameters and audio source trims. Unknown grade/tool bytes remain part
of the comparison; only complete observed Resolve 21 neutral-node scaffolds and
native save identities are normalized. Failure retains the imported result for
inspection, never retries import or falls back to a hard-cut assembly. Successful
recovery requires fresh picture checks and new listening/render/final receipts.
If native grade/effect comparison fails, the attempted job retains a
`native-parameter-comparison.json` report naming changed grade versions and
distinguishing body differences from other parameter differences. Version
numbers refer to the full grade-version inventory, including inactive versions,
not clip numbers. The failure message appears in the existing recovery guidance;
the imported project is retained and is not automatically imported again.
Matching sampled pictures does not override a difference in unknown native
fields or certify inactive versions.
The real acceptance case covers four clips, two dissolves and prepared PCM;
complex styled/HDR restoration still needs its own real-case acceptance.
Archived speed snapshots use the new workspace's configured offline codec to
verify their unchanged native maps, rather than requiring the old installation
to remain executable. Basic-plan recovery can follow a recorded speed parent
to its original creative files, but does not restore speed curves or approvals.
Full native speed recovery rebinds explicit source paths and actual media-pool
identities after relinking, checking source FPS and length. Original authoring
clip IDs, exported IDs, curve coordinates and source ranges remain unchanged;
the copied live review and grade identities belong to the new working timeline.
The recovered job owns its new native preservation export and canonical speed
operation. Full native grade/effect/audio comparison and audio topology/trim
readback run before publication; no picture-only audio exclusion is used.
Full native imports have a separate directional metadata comparison: a known
gallery-selection header may disappear only when every other node/tool byte
matches. Typed Qt `LastChangedTime` may change or disappear; active version
selection, names, all other controls and unknown fields still compare. Ordinary
grade/effect comparisons do not use this import rule. This is parameter
preservation evidence, not picture or listening approval.
This execution branch still needs real installed-App/Resolve acceptance for
speed, joint dissolves and styled/music cases before candidate promotion.
The bridge may create a safety archive before duplicating a timeline. Recovery
binds that one extra timeline to the returned operation's exact version and run
through the real version-history readback. An unrecorded extra timeline or a
changed original still fails; an uncertain import/duplicate is never replayed.
Earlier speed checkpoints omitted the later derived curve projection, source
FPS/length and raw indexes. That complete earlier result shape is recognized
after actual map and SDK-range verification; every saved field still compares
exactly. Partial current records and unknown fields are not discarded, and old
snapshots are never rewritten.

Reference recovery reuses the original observations and shot timings. Reference
video, sampled frames and quality sidecars inside the old workspace are resolved
against the migration archive, even when the old directory is gone. Original
records pass the existing byte, coverage and receipt checks before separate
path-bound evidence records are created. This is recorded as evidence reuse,
not a new visual review or inherited picture approval. External reference files
were not copied by migration and must still exist at their exact original paths.

Settings > **准备 Python / Node 环境** prepares dependencies in an installed
workspace using the existing bundled installer. Existing-venv verification,
new Python preparation and locked Node preparation share an explicit version-bound
confirmation. Downloads are off by default. **切换到已准备的 Python** is separate;
only verified selection updates the App's saved Python path. Visible conversation
history, source media, databases and old environments remain. During preparation
production work and profile changes are reserved; stopping it terminates only the
owned installer group. Dependency logs remain in the workspace, with full result
logs in `Application Support/MontageAgent/RuntimeLogs`. Preparing dependencies
does not mean API, engine, index or Resolve setup is complete.

Chat's **首次配置 / 检查依赖** opens Settings without changing the editing
draft or starting a provider. Save edited paths, then choose **检查已保存配置**.
Cancelling any Settings path picker leaves its draft path unchanged.

The explicit check reports local executable paths, Bridge startup, engine and
media directories, the active index/contract pair, the model lock file, FFmpeg
on the App's PATH, Python module discoverability and the installed Resolve
version. Missing items include next-step instructions. Editing a saved path
invalidates the old report, including Python-only or CLI-only changes.

This check does not create a run directory, open SQLite, hash model weights or
media, run inference, contact an API, or connect to Resolve. “已找到” means
presence only: it does not certify index contents, model integrity, API
authentication, live scripting or editing authorization. Existing runtime
gates still run at the corresponding operation. Optional legacy local visual
review is shown separately and is not a prerequisite for using Windows results.

Settings groups the check into workspace/Python, engine/media/model lock,
Windows index files, and export tools/Resolve. A group without every check result
remains incomplete. Finding its files does not mark the production workflow ready.

## Importing a Windows index

Use **导入 Windows 索引…** in Settings or the material-search page. Select a
Retrieval v2 ZIP or directory containing only `RETRIEVAL_V2_CONTRACT.json` and
`semantic-index.sqlite`. For a complete Windows handoff, first locate its inner
two-file index package; do not select the outer source/model/video archive.

**检查交接包** runs the existing frozen validator without installing files or
changing the current index. The summary shows the producer's fast, standard or
conflict-review mode, index status and vector coverage. **导入并设为当前索引…**
requires a separate confirmation. Cancelling it leaves the current selection
unchanged. If the source or current index changes after inspection, inspect again.

Import installs or reuses a validated read-only snapshot under the selected
workspace's `semantic_databases`. Existing databases remain, and an existing
active pointer is backed up before replacement. No source database, video, model,
old editing task or frozen protocol is modified. Import never grants editing
authorization or reruns semantic inference. An interrupted or failed import may
leave a validated snapshot; inspect the current selection before trying again.

After import, configure the actual media root and existing SigLIP2 lock file,
then load the current index on the material-search page and run a real search.
Successful import alone does not verify model weights, media availability or
search behavior. Finish the remaining Settings checks before making a new edit.

The retrieval page owns one search at a time. **停止检索** cancels that request
and waits for its Bridge process to exit before another search can start.
Changing the query, result count, database, model connection or App configuration,
or leaving the page, cancels an unfinished search. Late successes and errors do
not replace the changed page's results. A pending current-index read is also
discarded if its workspace or selected database changes. Cancellation does not
modify the index, source media or editing tasks.

Search scans every current vector and retains only the requested top-k before
expanding result metadata and conflict details. Cosine scores and identity-based
tie ordering stay exact. Every candidate still undergoes vector, coverage and
source-range checks, including candidates outside the top-k. The frozen delivery
validator still performs full-library validation; bounded ranking memory is not
a constant-memory claim for that validator or the complete search process.

## Recovering a failed turn or task

Chat shows the failure detail with **恢复上一条指令**, **检查本地配置** and
**查看已有任务**. Restoring a request fills an empty composer and selects
discussion mode. It does not send a message, restart an API call, replay tools
or restore an approval. Existing partial answers and task receipts stay visible.
A nonempty draft is never overwritten, and a request cannot be restored after
switching workspaces. A queued send also checks the workspace chosen at click
time before starting a runner. **新对话** clears the failure state even if a
startup error occurred before any message entered history.

The workbench shows recovery guidance for unresolved execution attempts and
failed timeline, music, style or final-output operations. New timeline failures
retain their cause in the job's execution record. Historical failures without
a saved cause say that the cause is unknown. **刷新任务结果** only reads saved
state; it does not restart Resolve work. An execution-started marker means no
terminal receipt has been read, not that a process has been proven live.

For retained rendered files, prefer **重新检查已有成片** when the receipt permits
it. A separately confirmed **另存新的成片** remains supported: fresh live checks
still apply, it writes an independent output directory, and old files remain.
Opening recovery guidance or a receipt is never permission to repeat an edit.

The workbench distinguishes tasks not yet read, loading, a failed read, and a
successfully empty workspace. A loading failure does not display “尚无项目”.
Failed refreshes keep the last task list and selection, with a notice that the
latest state has not been confirmed. Configuration changes invalidate the
readback; late replies cannot replace the new configuration's state. The
**刷新** button reads saved tasks only, without repeating editing operations.

Changing the workspace or run root clears stale run projections and local
review state. The app does not reuse a Claude session across workspaces.

## OpenMontage personal-footage route

The OpenMontage workbench shows prepared job artifacts and saved Resolve
receipts. It does not interpret a successful tool call as a finished film.
Existing run/review routes remain available independently.

The main toolbar calls this page **制作项目**. **继续已有项目** opens saved
projects. **查看当前制作** opens the project bound to the current conversation.
Selecting a task displays its current stage and available actions. An explicitly selected
historical task stays selected across page changes and canonical refreshes.
It is not automatically the project created by the current conversation.
Removed tasks and workspace changes clear that selection. A restart follows
the latest task rather than restoring an old selection or any approval.

For an assembled task, **打开 Resolve 工作副本** opens its existing project and
timeline after an explicit confirmation. When changing projects, it saves the
currently open Resolve project first. Saving failure, an active render, missing
project in the current project folder, or an identity mismatch stops the action.
It never imports a DRP, changes project libraries, recreates a missing timeline,
or edits/renders the task. Actual project and timeline IDs are read back; an
opening result is temporary navigation feedback, not picture or playback
approval. Later production actions still verify the live timeline independently.

Normal Chat intake shows source filenames and missing prerequisites. Full
paths, Engine and legacy run readbacks are under **技术状态与旧版运行**.
Task state and its next-step guidance come from saved workbench receipts,
not from an assistant completion claim. Temporary music inputs and rights
confirmation close when leaving the workbench; choose them again on return.

Tool history starts collapsed and remains scrollable in a bounded panel when
expanded, so long multi-stage conversations retain their message viewport.
Material-source selection and OpenMontage project-directory import use
window-attached asynchronous file pickers, not nested synchronous modal loops.

Keep the local fork separate from this repository and configure
`config/openmontage-engine.json` with absolute `engine_root`, `media_root` and
`model_bundle_lock` paths. Settings > “配置引擎与素材” reads and saves these three
paths without hand-editing JSON. Select the complete local OpenMontage directory,
the media root corresponding to indexed relative paths, and the existing
`RETRIEVAL_MODEL_BUNDLE_LOCK.json`. Saving requires a separate confirmation and
an idle task. It preserves other fields and backs up changed old configuration;
an externally changed file requires a fresh read. It checks required engine
files and the frozen small model lock, not model weights or indexed footage.
Import the Windows index through the existing library workflow. Saving paths
does not grant approvals, rewrite old task bindings or alter the database.
The current integration reads the fork's original
documentary stage guidance and artifact schemas at runtime; it does not bundle
OpenMontage, install its dependencies or run model-authored shell commands.
The App carries the verbatim AGPL-3.0 text and records that OpenMontage source
stays external. That technical boundary does not decide whether the integrated
product is one combined work. Qualified review of the source-delivery and
corresponding-source obligations remains required before public distribution.

The conversation route is:

1. Call `montage_capabilities` for a concise route overview, local retrieval
   paths and the configured semantic policy. Read complete fixed documents with
   `montage_read_openmontage_guidance(section=...)`: `workspace` and `pipeline`
   first, then `idea`, `scene`, `asset`, `edit` and `compose` as needed. Each
   stage includes its complete output schema. The overview does not concatenate
   all documents: that exceeds Claude CLI's tool-output limit. No documents are
   truncated and no arbitrary file reader is enabled.
2. Call `montage_search_retrieval_v2`; use its Mac-only candidate projection
   to select local footage while keeping the original Windows results intact.
3. Produce `brief`, `scene_plan`, `asset_manifest` and `edit_decisions` using
   the upstream schemas. Submit them together as a JSON **string** in
   `montage_prepare_openmontage_edit(project_json=...)`. Alternatively import
   an existing workspace project directory in the OpenMontage workbench.
4. Inspect the returned plan. A separate user execution approval permits
   `montage_execute_openmontage_edit` with its exact plan path and hash. This
   creates a new Resolve project and a working timeline duplicate; original
   media, the formal database and existing projects are not overwritten.
5. Refresh the workbench to read the saved project/timeline/DRP status. A
   failed or partial execution is visible and is not repeated automatically.
6. Use the task's picture-check actions to extract and inspect timeline frames.
   The App offers **AI 检查画面**. The confirmation names
   the DeepSeek endpoint and sampled-image scope. A workspace can opt in to
   automatic Flash uploads in Settings. The model reads
   every current sample, including native transition composites and available
   before/reference color comparisons, in batches bounded by both image count
   and actual request size. Large temporal groups can span calls; each current
   frame keeps its complete before/reference pair. No sample is discarded.
   The same fixed Flash provider uses its JSON-output interface for this action;
   received batch responses remain available even when parsing fails. Results are
   observations only. **采纳本次 AI 检查** is a separate explicit decision, available
   only for a complete, current result with no issue or undecidable quality flag.
   Adoption rechecks the live Resolve duplicate and records AI provenance, not
   human frame viewing, audio review or final-film approval. Failed/partial,
   stale and uncertain results stay inspectable. Continuing an interrupted
   review uses saved results and sends only batches that still need a result.
   The existing private DeepSeek credential is reused. Model and provider
   settings and Windows database fields are preserved.
   **分组对照** shows each clip's first/middle/end samples together and keeps
   transition composites in their own temporal group. Write an observation for
   each image; **确认本组已查看** requires all observations and readable current
   images (including style comparisons), and confirms only that group. **放大**
   opens the same frame in **单帧放大** without clearing the draft. Changing the
   task or capture resets the draft. Navigation does not approve anything;
   **提交全部画面检查** still requires every current frame. This is a manual
   review UI, not automatic visual analysis or playback/audio approval.
   The review sheet includes **打开本任务工作副本**. Its separate confirmation
   saves the current Resolve project and opens this task's existing project and
   timeline; it does not create, edit, render or approve a timeline. Cancelling
   or opening keeps the current frame observations. If submission fails, the
   error and recovery guidance appear inside the sheet. Selecting the correct
   copy allows another explicit submission; changed pictures require fresh
   extraction and review. There is no automatic retry. Only canonical readback
   for the same task, plan and capture closes the sheet after submission.
   The shared viewer has previous/next frame, shot selection and next-unfinished
   navigation. Confirmation applies to the current task and capture only.
7. Choose a music source and prepare a local soundtrack, or explicitly choose
   silent export. Music preparation, timeline import and final export are
   separate App actions; a preparation receipt does not claim music was imported.
8. Export and open the task's film in the App player. Playback confirmation is
   a per-output editorial decision, not a prerequisite for installing the App
   or accepting the software release. Opening or finishing playback never
   silently records a positive review.

Final export also saves a job-bound native project checkpoint with stills and
LUTs before rendering. Its independent DRP and readback bind the current cuts,
supported transitions, source trims, geometry, settings, soundtrack sources and
native grade/version/effect records. The earlier assembly or pre-music backup
is not substituted for this final-state checkpoint. The checkpoint is recovery
input only: it does not grant picture/audio approval or mean that importing,
relinking and resuming the archived native project has already been implemented.

## Two primary workflows

On **新片制作**, select **按想法剪** or **按参考片剪**, describe the request, and
confirm footage and duration. The
agent authors the planning artifacts; the user does not need to write JSON.
Discussion can recommend a plan or query the music library without executing
an edit. Preparation and Resolve execution have separate confirmation steps.
The discussion tool `montage_search_music` can also search online candidates
using a musical description and a duration range of 1..600 seconds. It returns
candidate metadata; it cannot download a track or accept usage rights.

Compact idea/reference preparation reads the complete material inventory once
per request, sharing it between choice projection and assembly planning. The
reader is memory-only and bound to the resolved database path and exact SHA.
Changing that identity during preparation rejects the request. The assembly
still runs the frozen validator and checks selected source bytes, ranges and
persisted conflicts. A new request or later execution reads a fresh inventory;
no cache is accepted from project JSON or retained across turns.

For reference editing, provide a local reference and personal footage. The
reference route binds its measured shot structure and timing to the replacement
plan. The workbench can prepare and apply supported SDR palette transfer in
an independent version. Uniform 16:9 is the default; following measured static
reference mattes is an explicit alternative. Actual applied receipts, not the
current draft selector, determine the displayed version scope. This is not a
promise of arbitrary effect, transition, speed-ramp, texture or HDR equivalence.

The workbench offers **跟随参考画框缩放** alongside uniform
16:9 and static reference framing. It copies supported static mattes and three
measured scale samples of a fixed-center, same-aspect rectangular inset. Native
keyframes hold the first and last sampled scale at the clip endpoints.
Fusion key positions are authored on its measured 0.0001-frame grid before
writing. Native key readback stays exact; a changed key is not accepted by a
tolerance. Scalar values use recoverable decimal precision for comp export.
Arbitrary position changes, rotation, original easing and multi-layer animation are not
reconstructed. Unsupported layouts are reported as skipped; palette matching
does not imply their animation was copied. The source is never stretched to
match a changing mask. An independent version needs fresh picture checks and
playback review, because centered cropping can remove an edge subject.

Bounded local checks cover preparation in the App, an independent style version,
fresh picture observations, native export, encoded temporal samples, player end
and restart controls, and exported-comp recovery. The case uses a six-second
owned software reference and two personal-footage cuts. It does not establish
general reference animation, HDR support or large-library acceptance. Playback
controls passing is not final-film approval; that confirmation stays explicit.

Reference-style preparation also offers optional **轻微胶片颗粒**. It defaults
to no added texture. The preset uses the existing Advanced DRX Film Grain
encoder, not a CSS preview or an SDR LUT. Preparation only authors a recipe;
execution creates an independent SDR variant and preserves the original grades,
source ranges, framing and color pipeline. Every replacement cut receives the
selected preset, including cuts skipped for palette matching. Fresh picture and
output checks are required. This is an explicit texture choice, not automatic
measurement of grain in the reference; HDR/ACES remain unsupported by this pass.
The preset follows the native Film Grain 3.3 fixture with custom strength 0.12;
it leaves other controls at the plugin's defaults. Native node readback alone
does not prove the visible effect. Acceptance also compares actual Resolve
renders with the same frame range, geometry and grade prefix, with grain disabled
as the control. Gallery images captured immediately after seeking can be stale.

The workbench follows the newest task by default and offers all historical
versions in the task picker. Selection changes display only. Failed or uncertain
operations retain their receipts and are not replayed automatically. A new
music/style version preserves the previous timeline and file, and does not
inherit a picture or playback approval.

The default workbench shows **制作流程** with a single receipt-derived next
action: create the timeline, capture/review picture, choose/apply optional
reference style, choose/import music, export, then play and explicitly confirm.
Reference color matching and music can be skipped deliberately; a silent export
still asks for confirmation. The secondary **参考风格、预览与其他操作** disclosure
retains manual preview, independent versions, receipt inspection and all existing
tools. Refreshing a failed or stale read never reruns editing. The guide does not
keep a separate completion record or approve media on the user's behalf.

An exported picture with current picture checks can use **新建配乐版（保留画面）**.
This copies the native timeline, including supported transitions, speed curves,
grades and framing. Speed versions retain their original source/map authoring
basis and native grade archive, but bind the copied clip and review identities
to the new task. Native SDK ranges and every time map are checked before removing
copied audio and again afterwards. The new task needs its own speed-boundary
frames; old picture, music and playback approvals are not copied.
For a version with a verified prepared soundtrack, the confirmation
explains that only the copied soundtrack is removed from the new timeline.
The original timeline, music and exported file remain unchanged. Unbound audio
or uncertain import/export attempts are not eligible. The new version needs
its own frame check, music preparation/import and export; it inherits no review
approval. Changing rhythm on an effects version remains unsupported: prepare
the independent rhythm plan before adding transitions.

## Three music sources and rhythm

Open **选择配乐与节奏** on a picture-ready task:

- **推荐音乐** lists the configured local library through OpenMontage. Registered
  descriptions, duration and credits help the agent recommend a track; selection
  fills the draft only. It does not prepare, import or approve audio.
  The online pane reuses the configured OpenMontage Pixabay search and selected
  download methods. Search sends only the musical query and duration bounds,
  not footage or local paths. A separate confirmation downloads exactly the
  selected candidate, probes the file and registers its source and credit in
  the local library. It fills the draft, never prepares or imports it by itself.
  Check the provider's rights information before publication; metadata is not
  independent license verification or proof that anyone has heard the track.
  Changing task/configuration or closing the online pane discards late results.
- **我的音乐** selects a local audio file supplied by the user.
- **参考片音轨** uses only that task's bound local reference and requires explicit
  audio-use permission. It retains the full mix, potentially including dialogue
  and ambience; it does not isolate a music stem. A task without a reference
  cannot prepare this source.

Changing sources clears the old path and reference permission. The shared
settings include an energy-selected, beginning or manual start, explicit loop,
fades and target LUFS. Preparation saves a new soundtrack without changing its
source. Preview it, explicitly import it into the working duplicate, then export.
Fades and mixing use OpenMontage. The Mac adapter finishes that mix with
measured two-pass FFmpeg loudness normalization and checks the resulting
duration, loudness and true peak before publishing the soundtrack receipt.
Energy-based cut adjustment creates a separate supported idea-edit plan; it is
not exact beat detection and does not silently retime the reference structure.

For an idea task with checked picture and prepared, non-looped music, expand
the advanced controls and choose **按检测节拍准备节奏版**. The local detector reads
the prepared soundtrack, including its selected offset and fades, and proposes
nearby cut changes on the nominal timeline frame grid. It preserves shot order,
source starts, scene minimums and total duration, shifting a boundary by at most
0.75 seconds. The result is a new plan requiring its own execution, picture
check and music import; no earlier approval is copied. Reference tasks keep
their reference pacing. Silence or no useful nearby events leaves the original
plan intact. Detected events are estimates, not a claim of audible beat accuracy
or verified native cut alignment; inspect the executed variant normally.

Beat variants now include timing QC during final export or explicit reinspection
of an existing output. The receipt compares every native cut with the planned
frame position and compares the prepared soundtrack with encoded audio in up
to three 12-second windows at the beginning, middle and end. The workbench shows
the result. This is sampled audio timing evidence, not encoded picture-pixel cut
detection, continuous listening or artistic approval. Silent or too-short samples
remain unverified. Existing outputs without this receipt stay pending until
reinspected; no previous approval is copied.

Adding supported transitions or creating a picture-preserving music version
keeps the plan's original rhythm analysis, changed cut positions and music
request. Each new task still needs its own picture and output checks. For a
cross-dissolve, timing QC compares its midpoint with the planned boundary and
labels it as a dissolve midpoint, not a hard cut. Replacing the music keeps
that provenance but does not keep the old timing pass. Retiming an existing
effects version remains unsupported; prepare rhythm before adding transitions.

The music pane warns immediately when a draft changes the track, exact offset,
fades, target loudness or loop. After preparation, the workbench compares the
actual music receipt with the beat variant's original request. Changed music
does not prevent exporting the current picture, but old beat timing is not shown
as verified. Prepare a new independent beat variant if the new music needs new
cut timing. Reference and energy variants do not acquire a beat-QC claim.

This optional detector needs Librosa in the Python environment configured in
the App. From the support workspace, install it with
`<configured-python> -m pip install -r requirements-macos-beats.txt`.
The normal App, music preparation and energy adjustment do not require it.
This installation does not download vision models or call a cloud API.

Subtitles and end tags are optional. Technical release acceptance checks these
controls, bindings, failure/cancellation behavior and export pipeline. Musical
suitability and a user's final artistic approval are separate product use, not
software-development blockers. An unreviewed demonstration film remains
unreviewed even when the software is released.

The user's development policy in `config/semantic-acceptance.json` accepts
existing semantic analyses, prefers a genuine Qwen 4B result when one exists,
and preserves disagreements without blocking on a new semantic review. A
missing 4B result remains explicit; 9B/8B output is never relabelled as 4B.
This is a Mac editorial projection, not a database schema/status change or a
new inference receipt. It does not grant permission for live edits.

The base composer supports video-only, primary-layer, normal-speed hard
cuts. Unsupported transforms/transitions are rejected; requested audio,
subtitles, overlays and end tags are identified as deferred rather than
silently called complete. The App's subsequent picture, music, reference-style
and export actions extend that assembly; the composer alone is not the full
reference-remake route.

## Legacy local visual review

The optional legacy reference and candidate review route uses two fixed MLX
models in sequence. This is not a mandatory re-review of accepted Windows
footage semantics for the primary OpenMontage routes. Qwen reads
the supplied local frames first. Gemma independently reads the same frames
without receiving Qwen's text. Deterministic comparison and the review receipt
decide whether the result can proceed. Neither model is bundled with the app.

The current local pipeline is intended for Apple Silicon. A machine without the
model cache can still build and open the app, but visual jobs remain unavailable
until the Python requirements and model downloads are present.

## Resolve boundary

Resolve operations use the local `davinci-resolve-pro` and
`davinci-resolve-advanced` MCP servers. The current candidate also provides an
App-owned internal scripting connection for task-bound local execution when
the external script connection is unavailable. This connection is started and
verified from the workbench. Editing work is performed on a named
duplicate timeline. Source files and the original timeline are preserved.

The repository includes modified MIT-licensed Resolve MCP source because the
application depends on changes that are not present in the pinned upstream
revision. Its virtual environment and `node_modules` are generated locally and
are never included in source staging.

## Tests

Run Swift tests serially:

```bash
swift test --package-path macos/MontageAgent
```

The suite currently shares some workspace and asynchronous fixtures. Parallel
Swift execution is not an accepted CI mode until those fixtures are isolated.
