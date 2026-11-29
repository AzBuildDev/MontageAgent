# Native Video v9-r2 Mac 交接说明

## 交接目标

这个包用于让 Mac 上的本地程序读取 Windows 已完成的 Native Video
v9-r2 editing index，并生成剪辑候选清单、CSV、EDL 或 FCPXML。

Mac 不需要重新运行 Qwen、Gemma、FFmpeg 采样或证据构建。数据库和源视频
必须保持只读，任何新产物写入单独的工作目录。

## 包内关键文件

- `semantic-index-v9-r2-editing.sqlite`：最终只读 editing index 数据库。
- `windows-native-video-v9-r2-evidence-bound-source-20260728-r3.zip`：
  已验证的 Windows/Python 源码。
- `DATABASE_SCHEMA.sql`：数据库完整 DDL。
- `DATABASE_DICTIONARY.md`：剪辑端需要理解的表、字段和状态。
- `QUERY_EXAMPLES.sql`：只读 SQL 示例。
- `tools/native_video_v9_readonly.py`：Mac 端零依赖只读检查和导出工具。
- `editing_brief.example.json`：剪辑意图配置模板。
- `MAC_AGENT_INSTRUCTIONS.txt`：可直接交给 Mac agent 的执行说明。
- `MANIFEST.json`：包内文件 SHA-256 清单。

## Mac 首次操作

```bash
cd "/path/to/native-video-v9-r2-mac-handoff"
sh verify_handoff.sh

python3 tools/native_video_v9_readonly.py summary \
  semantic-index-v9-r2-editing.sqlite \
  --expected-sha256 f5bce9447c0d7c0eaaba5f265b54f73bb84e310ccd89e2a1e54f31f1b520642d
```

需要为本地剪辑程序导出规范化索引时：

```bash
mkdir -p work
python3 tools/native_video_v9_readonly.py export-index \
  semantic-index-v9-r2-editing.sqlite \
  --output work/editing-index.json
```

所有输出都应写入 `work/` 或其他新目录，不得覆盖包内文件。

## 剪辑使用规则

1. 只允许 `stable_facts` 中 `usable_for_auto_edit=true` 的事实成为自动选择条件。
2. `candidate_facts` 只能用于扩大候选范围或显示提示。
3. `disputed_facts` 不得控制自动剪辑，必须进入人工复核清单。
4. `editing_status=index_ready` 才能进入自动清单。
5. `semantic_status=needs_review` 不等于素材不可用。它表示部分字段有争议，
   稳定字段仍然可以用于剪辑。
6. `technical_failure` 必须阻断该素材的自动处理。
7. adjudicator 不是第三票，不能用于覆盖 generator/reviewer 冲突。

## 素材路径映射

数据库保存 Windows 侧的 `relative_path` 和源文件 SHA-256。Mac 上不要更新
`source_roots.host_root_path`，而是在剪辑程序自己的配置中提供路径映射：

```json
{
  "media_root": "/Volumes/Media/DJI",
  "verify_source_sha256": true
}
```

本地程序使用 `media_root + relative_path` 定位素材，并在导出正式时间线前核对
源文件 SHA-256。数据库本身不需要知道 Mac 的绝对路径。

## 隐私边界

- 不把视频、帧、SQLite、`editing-index.json` 或语义报告提交给 Claude、
  DeepSeek 或其他云端 API。
- Claude Code 只能执行本地稳定命令、编写通用代码和处理退出码，不应读取
  或回显数据库内容到模型上下文。
- 不安装、调用或修改 DaVinci Resolve。需要导入时只生成独立 EDL/FCPXML，
  由用户确认后手动导入。

## 当前验收状态

- 当前 editing index：10 条。
- 当前 editing segments：32 段。
- `index_ready`：10。
- `technical_failure`：0。
- v9 `needs_review`：10。
- 新增模型 run：0。
- SQLite `integrity_check=ok`，`foreign_key_check=0`。
- 数据库 SHA-256：
  `f5bce9447c0d7c0eaaba5f265b54f73bb84e310ccd89e2a1e54f31f1b520642d`。

## Retrieval v1 并行开发边界

v9-r2 基础库保持冻结。Windows 若增加本地视觉文本向量，只能针对基础库的关闭
副本执行 additive migration，并遵守：

- `RETRIEVAL_V1_FROZEN_CONTRACT.md`
- `RETRIEVAL_V1_SCHEMA.sql`
- `contracts/retrieval_contract.schema.json`
- `contracts/retrieval_selftest.schema.json`

Mac 已提供 `scripts/native_video_retrieval_v1_validate.py`，并在
`native_video_v9_import.py` 中自动识别 retrieval delivery。没有 retrieval marker 的
旧 v9-r2 delivery 继续按原格式导入；出现任一 retrieval marker 时，必须完整通过
模型契约、32-bit 池化语义、float16-le BLOB、segment/sample-plan 绑定、双语自检及
只读数据库门禁。
