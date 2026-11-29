# Native Video v9-r2 Retrieval v1 冻结契约

状态：**FROZEN**  
契约标识：`native-video-retrieval-contract-1`

本文件与 `RETRIEVAL_V1_SCHEMA.sql` 是 Windows 与 Mac 的 retrieval v1
跨端接口权威。旧的实现提示只说明开发流程；与本文件冲突时，以本文件和 DDL
为准。

## 兼容承诺

- v9-r2 的 13 张基础表、列、JSON 含义和状态机保持不变。
- Retrieval v1 只能在已验收 v9-r2 数据库的关闭副本上添加三张表和一个索引。
- Mac 端不会对 v1 做破坏性改名、删列、改变字段含义或改变向量编码。
- 将来的新需求只能增加可忽略字段、增加新表，或发布新的 v2 契约；不能让已验收
  的 v1 delivery 失效。
- 具体模型尚可选择，但模型选择通过 `native_video_retrieval_models` 的行数据表达，
  不改变 v1 DDL。

## 精确数据库结构

必须逐字使用 `RETRIEVAL_V1_SCHEMA.sql`，新增且仅新增：

1. `native_video_retrieval_models`
2. `native_video_retrieval_builds`
3. `native_video_segment_embeddings`
4. 索引 `native_video_segment_embeddings_model`

不得向 `native_video_editing_indexes`、`stable_facts`、`candidate_facts`、
`disputed_facts`、`editor_tags`、`semantic_status` 或 `editing_status` 写入相似度、
向量或 retrieval 状态。

## 模型契约

`contract_json` 必须是以下九个键组成的 JSON 对象，不得有额外键：

```json
{
  "dtype": "float16-le",
  "embedding_dim": 768,
  "l2_normalized": true,
  "language_profile": "zh-en",
  "model_id": "vendor/model",
  "model_revision": "immutable-revision",
  "pooling": "frame_l2_mean_then_l2",
  "processor_sha256": "64 lowercase hex",
  "similarity": "cosine"
}
```

规范化算法固定为 UTF-8 JSON，`sort_keys=true`、`ensure_ascii=false`、
`allow_nan=false`、分隔符 `(',', ':')`。`contract_sha256` 是该规范化字节串的
SHA-256，`model_key` 必须与它相等。

`processor_sha256` 是 processor 文件清单的规范化 SHA-256；清单必须包含每个
processor/tokenizer 配置文件的相对路径、字节数和文件 SHA-256。模型权重不进入
delivery。

## 向量编码与池化

每个 current segment 生成一行：

1. 按该 segment 已记录的 sample plan 解码真实 RGB 像素。
2. 每帧 image embedding 以 float32 做 L2 normalize。
3. 对全部帧向量求算术平均。
4. pooled vector 再以 float32 做 L2 normalize。
5. 按 IEEE-754 little-endian float16 连续编码，不带 header。
6. `vector_blob` 长度必须等于 `embedding_dim * 2`。
7. `vector_sha256` 是 BLOB 原始字节的 SHA-256。
8. 反量化后的 L2 norm 必须在 `[0.98, 1.02]`，且所有值有限、向量非零。

向量必须绑定相同 segment 的 `source_sha256`、`sample_plan_sha256` 和
`sample_count`。不得由文件名、目录名、相机元数据或现有文字报告生成。

## 纳入范围

对于 `RETRIEVAL_CONTRACT.json` 指定的 `model_key`：

- 只处理 `native_video_editing_indexes.is_current=1` 的 attempt。
- `editing_status='technical_failure'` 的 segment 不得进入 accepted build。
- accepted build 必须覆盖其余全部 current segments，不能只有部分向量。
- stale attempt、孤立 segment、重复主键和未知 model/build 必须失败关闭。

## 检索规则

文本查询使用同一 `model_id + model_revision + processor_sha256` 的 text encoder。
文本向量以 float32 L2 normalize；相似度固定为 cosine。

排序固定为：

```text
similarity DESC,
clip_id ASC,
attempt_id ASC,
segment_index ASC
```

Windows self-test 只验证图文向量链路。MMR、多样性、已使用素材排除、画幅、媒体
类型、运动偏好和剪辑槽位约束由 Mac 候选选择层完成，不写回 retrieval 数据库。

## 哈希与不可变边界

最终 SQLite 文件 SHA 不能写入 SQLite 自身，否则会产生循环依赖。因此：

- `native_video_retrieval_builds` 保存源数据库前后 SHA、基础表逻辑内容前后 SHA、
  模型 run 数和 parsed-output 聚合 SHA。
- 最终输出数据库文件 SHA 只写在关闭数据库后生成的 `IMPORT_MANIFEST.json`、
  `DELIVERY_LOCK.json`、`FINAL_ACCEPTANCE_SUMMARY.json` 和 `CHECKSUMS.sha256`。
- `base_content_sha256` 按基础表名排序；每张表按 `PRAGMA table_info` 列顺序读取，
  将每行编码为规范 JSON 数组（BLOB 编码为小写十六进制对象），行内排序后串流
  SHA-256。新增 retrieval 表不参与此摘要。

## Accepted build 门禁

`status='accepted'` 必须同时证明：

```text
source database SHA before == after
base content SHA before == after
expected segments == embedded segments
failed segments == 0
Qwen/Gemma run count before == after
parsed output aggregate SHA before == after
all vector dimensions/norms/hashes valid
all source/sample-plan bindings valid
integrity_check == ok
foreign_key_check == 0
automatic verified count == 0
```

任何一项失败都不得生成 accepted delivery。

`validation_json` 必须至少包含并通过以下键；允许增加只读诊断键，但不得改变这些
键的含义：

```json
{
  "automatic_verified_count": 0,
  "foreign_key_errors": 0,
  "integrity_check": "ok",
  "source_video_mismatch_count": 0,
  "stale_embedding_count": 0,
  "technical_failure_embedding_count": 0,
  "vector_validation_errors": 0
}
```

`parsed_outputs_sha256` 固定为：按 `run_id ASC` 读取
`native_video_runs(run_id, parsed_output_json)`，将每行编码为规范 JSON 数组并以
换行分隔后做串流 SHA-256。NULL 保持 JSON `null`，不得先重新解析模型输出。

`receipt_sha256` 固定为 build 行除 `receipt_sha256` 本身外全部列的规范 JSON 对象
SHA-256；其中 `validation_json` 在计算前解析为 JSON 对象。

外部 `RETRIEVAL_CONTRACT.json` 必须通过
`contracts/retrieval_contract.schema.json`，其 `retrieval_contract_sha256` 是删除该
字段后的规范 JSON SHA-256。`RETRIEVAL_SELFTEST.json` 同理使用
`contracts/retrieval_selftest.schema.json` 和删除 `selftest_sha256` 后的规范 JSON。

## Delivery 固定文件

新 delivery 不得覆盖 v9-r2 原包，且至少包含：

```text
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
```

不得包含源视频、抽帧图片、代理、模型权重、缓存或 Python bytecode。
