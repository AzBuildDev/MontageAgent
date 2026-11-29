# 通用视觉分析工作流

这套流程适用于旅行片、纪录片、剧情片、广告、活动、多机位访谈和普通素材整理。设备、地点和题材可以变化，验证标准不变。

## 完成标准

一条素材只有满足以下条件才算完成：

- 实际读取了 deferred payload 提供的全部抽帧。
- `evidence.reviewed_frame_indices` 覆盖全部帧编号。
- 每一张 supplied frame 都有独立、具体的 `frame_observations` 条目。
- 每个 detected shot 都有独立描述和对应 `frame_indices_used`。
- 主体、动作、地点类型、构图和光线来自画面证据；相机运动只能从多帧变化判断。
- 未试听音频时明确写 `audio_reviewed=false` 和 `audio_character=unknown`。
- 严格 `commit_vision` 返回成功，并写入 `verification.status=verified`。
- 通过语义真实性抽查（代表性 2-3 帧独立复查，场景类型/可见视角/显著主体/否定声明均与画面一致）。Strict gate 检查结构、文件和收据，不能替代自然语言与像素的语义核对。
- 批次审计没有发现重复摘要家族或帧图不符。

MCP 返回 success、SQLite 有记录、Resolve 元数据已写入、存在 `visual.json`，都不能单独作为完成证明。

## DeepSeek Claude + 本地 Qwen 和 Gemma

当前默认模式是 DeepSeek-only Claude Code 加两个本地 Ollama 视觉模型。角色必须分开记录：

- 本地 Qwen3-VL 是像素级视觉执行者，通过 `inspect_local_frame(s)` 读取审核图。
- DeepSeek Claude Code 负责 restage、调用 MCP、按 Qwen 返回的逐帧观察组装候选 JSON 和 strict commit；不能声称自己直接看过图片。
- 本地 Gemma 4 盲看同一批像素并独立复查；人工只在需要写入最终 `verified` 或处理持续冲突时介入。
- `inspect_local_frames` 成功后写入的 token-bound receipt 是“全部 supplied frames 已交给本地视觉执行器”的机器证明；只有 JSON 模板或 MCP success 不算。

DeepSeek 默认流程不得使用图片 `Read`。项目 hook 会阻断它并提示改用本地视觉 MCP。

如果视觉分析执行者声称是 Claude Code 本身，而不是本地视觉模型或其他明确可看图模型，必须先运行：

```bash
scripts/validate_resolve_workflow.py --claude-vision-canary
```

如果以后有官方 Claude 视觉权限，运行 canary 前可用视觉专用入口启动：

```bash
./start_resolve_agent_official_vision.sh
```

这个 canary 使用一张已知内容的本地抽帧检查 Claude 是否真的能看到像素。通过标准不是 Claude 自称“已查看”，而是输出必须命中真实画面证据，并且不能出现与画面矛盾的内容。

如果以后使用官方 Claude 直接看图，它仍必须先通过 canary；通过前只能沿用本地 Qwen 路线。

### 每条片段的执行顺序

1. analyze 或 restage，确认 pending payload 的 `vision_token`、`frame_paths` 和 `local_vision_actions`。
2. 按顺序执行所有 `local_vision_actions`；每个动作最多 15 帧，23 帧会自动拆成 15+8。
3. 确认最后一批返回 `receipt.complete=true`，且 reviewed indices 覆盖全部帧。
4. 只依据 `inspection.frames[].observation` 组装候选；每帧一条观察，每个 shot 一条独立描述。
5. 小字、招牌或局部细节不确定时调用 `get_frame_detail`，读取 4K 原帧或局部 crop；不要把整张 4K 当常规输入。
6. 使用当前 `clip_dir`、16 位 token 和 `quality_gate=strict` 提交。已完成或 token 过期的片段会拒绝覆盖。
7. 运行结构审计，再由 Gemma 盲审代表帧与描述；语义不符写 `semantic_mismatch`，不得进入选片。持续冲突再交给人工。

## 分批规则

每批处理 8 至 15 条素材；单次本地视觉动作最多 15 帧。批量操作可以负责抽帧、制作审核衍生图、分配任务和提交已经验证的结果。画面描述必须逐条产生。

后台 Agent 可以处理独立批次，但任务必须明确要求它读取每一张图片。只读取预生成 JSON 并调用 `commit_vision` 的 Agent 是提交器，不能计入视觉覆盖。

## 禁止事项

- 不从文件名、目录、bin、日期、相机或编码参数生成画面描述。
- 不把拍摄地点标签自动当成画面内的具体地点。
- 不把同组代表帧描述复制到组内全部素材。
- 不自动填写 `wide`、`empty`、`natural`、`cool` 等默认组合。
- 不从静态图片推断对白、环境声、音乐或静音。
- 不用截断的 `clip_summary` 代替镜头级报告。

## 质量审计

运行：

```bash
vendor/davinci-resolve-mcp/venv/bin/python \
  vendor/davinci-resolve-mcp/scripts/visual_analysis_quality.py \
  /absolute/path/to/analysis-root \
  --output-dir /absolute/path/to/quality-output \
  --duplicate-threshold 3 \
  --write-sidecars \
  --build-batches \
  --batch-size 12
```

状态含义：

- `verified`：逐帧结构门已通过；只有独立语义抽查也通过时才算 trusted verified，可进入选片和故事判断。
- `rejected_template`：存在模板语言或重复摘要家族，必须重做。
- `unverified`：内容可能有用，但证据或字段不完整。
- `requires_resample`：当前 analysis root 没有可用抽帧，必须重新运行视觉抽帧。
- `pending_reanalysis`：已经 restage，等待看图和严格提交。
- `semantic_mismatch`：通过了 strict gate，但独立抽查发现描述与实际画面矛盾（如手持转向误写成固定镜头、方向判断相反或不稳定 OCR 被写成事实）。不计入 trusted verified，不能用于选片或大纲。

审计工具只写 `quality_verification.json` sidecar，不覆盖原始 `visual.json`。

## 复用旧抽帧

先对批次 dry-run：

```bash
vendor/davinci-resolve-mcp/venv/bin/python \
  vendor/davinci-resolve-mcp/scripts/restage_visual_review.py \
  /absolute/path/to/review_batches/batch_001.json \
  --output /absolute/path/to/restage_dry_run.json
```

确认全部条目有帧后再应用：

```bash
vendor/davinci-resolve-mcp/venv/bin/python \
  vendor/davinci-resolve-mcp/scripts/restage_visual_review.py \
  /absolute/path/to/review_batches/batch_001.json \
  --output /absolute/path/to/restage_applied.json \
  --apply
```

应用时会先备份旧 `analysis.json` 和 `visual.json`，再生成新的 pending payload、shot table、vision token、最长边 1920 审核图动作和本地视觉收据路径。完整分辨率 `sampled_*.jpg` 保持不变；没有帧的条目会拒绝 restage。

## 报告要求

正式 Markdown 报告只展开 verified 素材。每条至少显示：

- 具体可见内容和动作
- 源时间范围
- 景别、构图、相机运动和光线
- 最佳区间和推荐用途
- 抖动、失焦、遮挡、曝光等 QC
- 实际画面标签
- 验证状态

未验证素材可以出现在覆盖索引中，但不能与 verified 描述混排成”全量画面分析报告”。故事大纲和自动选片必须等目标范围达到完整 verified 覆盖后再开始。

## 剪辑方案准入条件

剪辑方案（故事大纲、选片决策、章节划分、设备分工）是一个不可逆的决策产出。以下准入条件全部满足后才能开始撰写。

### 旧报告与旧大纲的状态

旧 `hokkaido_clip_analysis.md` 和基于它撰写的 `hokkaido_edit_outline.md` 已被审计确认为模板伪分析产物。它们：

- **可以作为结构参考**（章节框架、叙事方向、设备角色分配的思路可以参考）。
- **不能作为选片依据**（具体到”用哪条素材的哪一段”必须来自 verified 镜头级报告）。
- **不能作为画面判断依据**（旧报告中的画面描述来自设备/目录/日期模板推断，不是逐帧观察结果）。

旧大纲中可复用的只有抽象结构意图（如”从城市进入雪原”的叙事弧线、设备分工思路），具体素材选择必须全部推倒重来。

### verified 的前提条件

一条素材标记为 verified 之前，必须逐项满足：

1. **主 analysis root 唯一且正确**：当前为 `2026-248ed1cd3d`。不允许在多个 root 之间分散分析结果。
2. **有真实 frame_paths**：clip 目录下 `frames/` 中存在 JPEG/PNG 文件，且 `analysis.json` 中的帧路径指向主根。
3. **模型实际查看了帧**：每张 `frame_paths` 列表中的图片都被读取。不能仅读取联系表摘要或他人描述。
4. **payload 有完整 frame_observations**：每一张 supplied frame 都至少有一条对应帧号的具体观察，描述可见主体、动作状态、光线和构图。
5. **payload JSON 可 parse**：`json.loads()` 不报错。
6. **strict gate 通过**：`commit_vision` 返回 `success: true`，`verification.status = “verified”`，`verification.passed = true`。
7. **审计工具可统计**：`visual_analysis_quality.py` 重新运行后，该素材出现在 verified 计数中，`quality_verification.json` 状态为 `verified`。
8. **无模板语言**：`clip_summary` 和 `shot_descriptions[].description` 不含 `”b_roll shot at”`、`”winter atmosphere”` 等已知模板模式。
9. **无设备/目录推断**：画面描述不来自文件名、设备型号、bin 名称、拍摄日期或编码参数。
10. **音频未审核时明确标记**：`audio.reviewed = false`，`audio.character = “unknown”`。
11. **语义真实性抽查通过**：至少 2-3 帧被独立复查，确认场景类型、相机来源、显著主体、否定声明与画面内容一致（详见下方”语义真实性抽查”章节）。

### 语义真实性抽查（Semantic Spot-Check）

Strict gate 验证帧索引、逐帧字段、token 收据、文件哈希、模板语言、路径泄漏和 shot 覆盖，但仍不能可靠判断自然语言是否与像素语义一致。以下实测说明独立复查仍有必要：

| 素材 | Strict gate | 实际帧 | 问题 |
|---|---|---|---|
| ZJN_1797 | 结构可通过 | 夜间手持转向雪路 | 初稿误写为固定镜头、车辆接近 |
| A001_C059 | 结构可通过 | 道路车辆跨帧变化 | 初稿误判车辆方向，并把不稳定标牌 OCR 当事实 |
| 小字 OCR | 字段可完整 | 1920 整图细节不足 | high confidence 仍可能互相冲突，需 4K crop 和多帧一致性 |

**规则：** 每条素材在标记 `verified` 之前，必须通过语义真实性抽查。抽查必须在 `commit_vision` 之后、宣布 verified 之前执行。

#### 抽查方法

1. 从 clip 的 `frame_paths` 中选取 2-3 张代表帧（第一帧、最后一帧，再加一张中间帧）。
2. 由**独立复查者**读取这些帧；本项目默认由 Gemma 4 直接读取像素，不能只重读 Qwen 的 JSON。需要最终人工确认时再由人复核。
3. 针对以下维度回答 3-5 个事实性问题，与 `visual.json` 中的 `frame_observations` 和 `shot_descriptions` 对比：

| 抽查维度 | 检查问题 | 阻断条件 |
|---|---|---|
| **场景类型** | 这是室内/室外/航空/地面/水下？ | 描述的场景类型与实际帧矛盾 |
| **可见视角** | 画面能证明哪些视角/遮挡/玻璃反射？跨帧能证明何种变化？ | 把不可见的平台或单帧无法证明的运动写成事实 |
| **显著主体** | 画面中最突出的 3 个视觉元素是什么？ | 描述遗漏了占据画面 30%+ 的显著主体 |
| **否定声明** | visual.json 中是否声称某物 “not visible”？ | 声称不可见的东西实际在帧中清晰可见 |
| **运动/变化** | 帧与帧之间有什么明显的变化？ | 描述的运动方向、类型与实际帧间变化矛盾 |

#### 抽查通过标准

- 所有抽查维度的描述与实际帧内容**一致**。
- 无 source_type_mismatch（客机窗≠无人机、车内≠手持、无人机≠地面脚架）。
- 无 missing_primary_subject（画面中占显著面积的物体必须在描述中出现）。
- 所有否定声明（”X not visible”）经复查确认帧中确实无 X。
- 抽查的每个帧都有具体且正确的观察描述；完整覆盖仍由 strict gate 检查。

#### 抽查不通过的处理

- 标记 `semantic_mismatch`，写入 `quality_verification.json`（`status=semantic_mismatch, passed=false`）。
- 保留原 `visual.json` 作为错误样本，不删除。
- 该素材计入 structural verified 但**不计入 trusted verified**。
- 不能用于选片、大纲或报告。
- 需要重新抽帧（新 vision_token）并重新真实看图后再次抽查。

审计脚本不会读取图片，也没有自动 `--semantic-spot-check` 参数。语义抽查必须由独立视觉复查者实际打开所选帧；失败结果手工写入该片段的 `quality_verification.json`，状态为 `semantic_mismatch`。

### 阻断条件（BLOCK）

以下任一情况出现时，**禁止继续 commit_vision、禁止生成报告、禁止撰写大纲**：

| 阻断条件 | 说明 |
|---|---|
| **analysis root 分裂** | 同一批素材的分析结果分散在多个 root 中。必须先合并到主根，删除冗余 root，验证帧路径全部可达。 |
| **payload 拼接污染** | 不同素材的 payload 中出现重复片段、互窜的帧编号或时间范围。必须逐条独立重写。 |
| **统计不自洽** | `quality_verification.json` 的 status 计数之和不等于视频素材总数（当前 250），或多来源计数不一致。 |
| **verified 的 visual.json 无帧证据** | 某条被标记 verified 但 `reviewed_frame_indices` 为空或 `frame_observations` 为 0。该条必须降级并重做。 |
| **commit 写到错误 root** | commit_vision 的 `analysis_root` 参数指向非主根。必须中止，修正参数后重试。 |
| **semantic_mismatch** | 逐帧抽查发现描述与实际画面内容矛盾。例如：描述场景类型与帧中实际场景不符、声称的拍摄方式与实际相机来源矛盾。该条必须降级为 semantic_mismatch，不能用于选片。 |
| **source_type_mismatch** | 描述的相机来源/拍摄方式与画面证据根本矛盾。典型错误：客机舷窗→drone、车内固定→handheld、地面脚架→aerial。这是 semantic_mismatch 的子类，严重程度最高，必须 BLOCK。 |
| **missing_primary_subject** | visual.json 遗漏了画面中最显著的视觉元素（占据画面 20%+ 面积或视觉重心位置）。典型错误：湖泊+岛屿占中景 40%→写 "water body not visible"、飞机机翼占画面 25%→零提及。必须 BLOCK。 |

前 5 条是**结构性阻断**（strict gate 层面），后 3 条是**语义性阻断**（语义真实性抽查层面）。两者同等优先级，任一条触发都必须停止当前批次。

### 大纲生成前的覆盖检查

生成剪辑方案前必须执行：

1. 运行 `visual_analysis_quality.py` 获取最新覆盖率。
2. 确认目标范围（如”DJI 全部 16 条”或”洞爷湖全部 21 条”）的 verified 比例达到 100%。
3. 阅读 `verified_visual_report.md` 中的镜头级描述，确认描述可支撑选片决策。
4. 对于尚未 verified 的素材，不得从旧报告、文件名或目录名推断画面内容来填补大纲中的素材空位。
5. 覆盖率不达标时，只能报告”当前 verified 覆盖率不足以支撑剪辑方案”，并列出下一批应处理的批次。

### 禁止事项（大纲与选片）

- 禁止从 `rejected_template` 素材中选取画面写入大纲。
- 禁止从旧 `hokkaido_clip_analysis.md` 复制描述到新大纲。
- 禁止用设备名 + 日期 + 地点模板推断未验证素材的内容。
- 禁止在 verified 覆盖率未达标时宣告”全量分析完成”或”可以开始选片”。
- 禁止将 `visual.json` 存在、SQLite 有记录、Resolve 元数据已发布作为完成证明。
