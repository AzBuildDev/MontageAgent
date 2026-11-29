<!-- Review packaging change: absolute dummy paths replaced with relative examples. -->
# Native Video Retrieval v2 — Windows 运行手册

Retrieval v2 是 App 三种审核级别的独立交付路径。`Retrieval v1` 的外部合同、
冻结 SQLite DDL 和三角色 production gate 不变；旧版完整流程仍由
`build_native_video_retrieval_production.py` 负责。

## 模式契约

| `review_mode` | required roles per segment | output capability |
|---|---|---|
| `fast` | `generator` | 候选检索；`unverified`、`index_limited`；不可自动剪辑 |
| `standard` | `generator`, `blind_reviewer` | 双审一致事实按 v9 策略决定资格；冲突保留 |
| `conflict_review` | 双审；仅闭集 `adjudication_reasons` 要求时增加 `adjudicator` | 原始 A/B 不删除，裁决不作为第三票 |

每个分段的 role pointer、`run_id`、模型 ID/revision、`role_models` 和固定顺序的
`adjudication_reasons`（`hard_conflict`、`soft_conflict`、`role_completeness`、
`report_completeness`、`structured_list_asymmetry`）都写入外部
`RETRIEVAL_V2_CONTRACT.json`。`conflict_count` 只统计已持久化的 hard/soft
conflict，且 adjudicator 必须与 reason 列表一致。不满足当前数据库中的真实
coverage 会 fail closed。合同还绑定 v9-r2 基库 SHA、输出数据库 SHA、build ID、
模型 contract 和校验 gate。

## 离线构建

只对已关闭的 v9-r2 副本运行，不要将正式 SQLite 作为输出路径：

```powershell
.\.venv\python.exe scripts\build_native_video_retrieval_v2.py `
  ".\example\semantic-index-v9.sqlite" `
  --output-database ".\example\generation\semantic-index.sqlite" `
  --bundle-lock ".\example\approved\RETRIEVAL_MODEL_BUNDLE_LOCK.json" `
  --expected-bundle-sha256 "<exact approved SHA-256>" `
  --review-mode standard `
  --v9-acceptance-receipt ".\example\generation\EDITING_INDEX_SUMMARY.json" `
  --source-root-override ".\example\media" `
  --device cuda `
  --output-json ".\example\generation\RETRIEVAL_V2_BUILD_SUMMARY.json" `
  --output-contract ".\example\generation\RETRIEVAL_V2_CONTRACT.json"
```

standalone v2 builder 会在创建输出前严格解析并绑定 `FINAL_V9_EDITING_INDEX_ACCEPTANCE`
回执（`v9_database_sha256` 必须等于源库 SHA），执行与 App 相同的完整只读 v9
验收（schema/evidence/receipts/pointers/raw-parsed replay/aggregate-rejudge/media
replay/cohort），源库哈希在 preflight 与构建期间必须保持不变。缺失、重复 key、
哈希不符或不可 replay 均在输出创建前拒绝。模型必须来自本地已锁定 bundle，精确 revision 和 bundle SHA 必须匹配；入口保持
`HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1`，没有下载或 revision 替换路径。
v2 构建使用与 v1 相同的冻结 retrieval 表 DDL；由于 DDL 的
`contract_version` CHECK 只允许 v1 storage marker，SQLite 行保留该 marker，
v2 身份只由外部 v2 合同声明并严格校验。这不是 v1 兼容声明。

## 只读验证与搜索

```powershell
.\.venv\python.exe scripts\search_native_video_retrieval_v2.py `
  ".\example\generation\semantic-index.sqlite" `
  --contract ".\example\generation\RETRIEVAL_V2_CONTRACT.json" `
  --model-bundle-lock ".\example\approved\RETRIEVAL_MODEL_BUNDLE_LOCK.json" `
  --expected-bundle-sha256 "<exact approved SHA-256>" `
  --device cuda `
  --query "雪地道路" `
  --top-k 10
```

验证器会重新计算 role coverage、accepted receipt、向量内容、源库内容哈希和
模型身份；搜索通过 immutable SQLite 连接执行，前后文件大小与 SHA-256 必须
保持不变。篡改模式、角色、model/revision、数据库或合同哈希都会拒绝。

## 与桌面 App 的关系

App 下拉框默认 `standard`，开始分析后锁定选项；三种可见模式都执行 v8 → v9 →
v2 retrieval → active promotion。`fast` 的结果标签显示未审核/候选且禁止自动
剪辑；`standard` 和 `conflict_review` 显示双审/分歧语义。未带审核级别的旧
Python 直接调用仍进入私有 `legacy_full` 并走冻结 v1 三角色流程。

正式数据库只在 immutable 只读搜索或验收时打开。任何模型分析、v9/v2 构建和
恢复都必须使用副本；失败产物不得被晋级为 active library。
