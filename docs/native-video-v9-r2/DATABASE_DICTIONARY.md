# Native Video v9-r2 数据库字典

## 推荐读取顺序

剪辑程序只需要从以下顺序读取：

1. `native_video_editing_indexes`
2. `native_video_editing_segments`
3. `native_video_editing_evidence`，仅在需要追溯事实时读取
4. `native_video_attempts`，用于源文件身份和技术元数据

`native_video_runs`、`native_video_reports` 和
`native_video_policy_applications` 是历史与审计数据，不应被剪辑程序重新投票。

## 核心关系

```text
native_video_attempts
  attempt_id (PK)
      |
      +-- native_video_editing_indexes (clip_id, attempt_id)
      +-- native_video_editing_segments (clip_id, attempt_id, segment_index)
      +-- native_video_editing_evidence (evidence_id)
      +-- native_video_editing_policy_applications (application_id)

native_video_editing_segments.*_facts_json
      |
      +-- fact.evidence_ids[] -> native_video_editing_evidence.evidence_id
```

所有剪辑查询都应限制到
`native_video_editing_indexes.is_current=1`，并通过相同的
`clip_id + attempt_id` 连接 segment。

## native_video_editing_indexes

每个当前视频一行，是剪辑端的入口。

| 字段 | 含义 |
|---|---|
| `clip_id` | 基于素材身份生成的稳定标识 |
| `attempt_id` | 本次模型与策略运行标识 |
| `source_sha256` | 原视频 SHA-256 |
| `editing_status` | `index_ready`、`index_limited` 或 `technical_failure` |
| `semantic_status` | v9 语义审核状态 |
| `editing_policy_version` | 当前策略版本 |
| `editing_policy_sha256` | 完整策略清单 SHA-256 |
| `index_json` | 一个视频的完整 editing index |
| `index_sha256` | 规范化 `index_json` SHA-256 |
| `is_current` | `1` 表示当前索引 |

当前策略版本：
`native-video-v9-editing-index-2-evidence-bound`

当前策略 SHA-256：
`4bb2c13d2d92fa9c9bde02a062cb8179169fb367f134b12c7405af492daaec90`

## native_video_editing_segments

每个视频分段一行。当前数据库共 32 行。

| 字段 | 含义 |
|---|---|
| `start_seconds` / `end_seconds` | 源视频内的剪辑时间范围 |
| `stable_facts_json` | 可确认的事实数组 |
| `candidate_facts_json` | 单模型或不足以确认的候选事实 |
| `disputed_facts_json` | 模型或技术证据发生冲突的事实 |
| `motion_json` | 技术证据生成的运镜摘要 |
| `lighting_json` | 光照摘要 |
| `quality_json` | 图像质量摘要，仅供参考 |
| `editor_tags_json` | 只由稳定事实产生的检索标签 |
| `provenance_json` | chunk、run、policy 和证据来源 |

事实对象的关键字段：

| 字段 | 含义 |
|---|---|
| `field` | 规范化事实路径 |
| `value` | 事实值 |
| `confidence` | `high`、`medium`、`low` 或 `unknown` |
| `support` | 支持该事实的角色或技术来源 |
| `contradictions` | 与该事实冲突的来源 |
| `usable_for_auto_edit` | 是否可成为自动剪辑条件 |
| `evidence_ids` | 显式绑定的 evidence ID 数组 |
| `evidence_sha256` | 完整事实负载摘要 |

自动剪辑必须同时满足：

```text
事实来自 stable_facts_json
AND usable_for_auto_edit = true
AND editing_status = index_ready
```

## index_json

`native_video_editing_indexes.index_json` 是便于一次读取的聚合结构：

```text
clip_id
attempt_id
relative_path
source_sha256
editing_status
semantic_status
original_final_status
editing_policy_version
editing_policy_sha256
segments[]
```

每个 `segments[]` 包含：

```text
segment_index
start_seconds
end_seconds
stable_facts[]
candidate_facts[]
disputed_facts[]
camera_motion
lighting
quality
environment[]
editor_tags[]
editor_summary
provenance
```

## native_video_editing_evidence

保存模型和本地技术证据。当前数据库共 1148 行。

| 字段 | 含义 |
|---|---|
| `evidence_id` | 证据主键 |
| `clip_id` / `attempt_id` / `chunk_id` | 证据身份 |
| `field_path` | 证据支持的字段 |
| `value_json` | 证据值 |
| `source_kind` | 模型角色或本地技术来源 |
| `source_run_id` | 模型证据对应的 run；技术证据可为空 |
| `confidence` | 证据置信度 |
| `metrics_json` | 光流、仿射、亮度等度量 |
| `evidence_sha256` | 证据规范化摘要 |

允许的 `source_kind`：

```text
qwen_generator
gemma_blind_reviewer
gemma_adjudicator
optical_flow
affine_transform
luminance
image_quality
derived_policy
```

adjudicator 可以作为描述来源，但不能作为事实投票角色。

## 审计与历史表

- `native_video_editing_policy_applications`：证明 v9 重判前后 run 数量、
  parsed output 和源视频 SHA 未变化。
- `native_video_runs`：A/B/C 原始 run 与采样回执。
- `native_video_chunks`：原始 chunk 时间范围和 sample plan。
- `native_video_reports`：v8 报告与原始最终状态。
- `native_video_attempts`：源文件、模型 revision、backend 和 attempt 状态。
- `schema_migrations`：数据库迁移记录。

## 状态解释

`editing_status` 控制能否进入剪辑工作流：

- `index_ready`：稳定字段可用于自动剪辑。
- `index_limited`：只允许人工查看，不应自动成片。
- `technical_failure`：禁止进入自动流程。

`semantic_status` 控制语义置信边界：

- `machine_reviewed`：关键事实没有未解决冲突。
- `needs_review`：存在候选或争议字段，但稳定字段仍可使用。
- `rejected_machine_conflict`：存在不能自动接受的关键冲突。
- `unverified`：未完成审核。
- `verified`：只允许人工流程写入；本系统不自动写入。

