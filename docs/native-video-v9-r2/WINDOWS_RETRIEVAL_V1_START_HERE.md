# Windows Retrieval v1 开发交接

状态：**FROZEN**  
跨端契约：`native-video-retrieval-contract-1`

这个包用于在 Windows 上给已验收的 Native Video v9-r2 素材库
增加本地图文向量检索层。Windows 只生成索引和不可变 delivery，不启动或
操作 DaVinci Resolve。

## 先读

按以下顺序阅读：

1. `retrieval-v1/IMPLEMENTATION_PROMPT.md`
2. `retrieval-v1/RETRIEVAL_V1_FROZEN_CONTRACT.md`
3. `retrieval-v1/RETRIEVAL_V1_SCHEMA.sql`
4. `retrieval-v1/contracts/retrieval_contract.schema.json`
5. `retrieval-v1/contracts/retrieval_selftest.schema.json`

第 2–5 项是跨端权威。提示词只负责说明开发流程，不得重新推导或修改
表、列、主键、外键、CHECK 约束、向量编码或 JSON 文件格式。

## 目录

```text
windows-source/       已验收的 v9-r2 Windows 基础源码，不含 Python cache
accepted-v9-r2-base/  只读基础 SQLite 及原验收文件
retrieval-v1/         Retrieval v1 唯一实施契约和 Mac 验收参考
```

`accepted-v9-r2-base/semantic-index-v9-r2-editing.sqlite` 是基线输入，
SHA-256 必须为：

```text
f5bce9447c0d7c0eaaba5f265b54f73bb84e310ccd89e2a1e54f31f1b520642d
```

不得就地修改该文件。构建时先关闭 SQLite，复制到新路径，然后只对副本
执行 `RETRIEVAL_V1_SCHEMA.sql`。

## 开发顺序

1. 把 `windows-source/` 合并到 Windows 工作区，保留 Windows 上已有的用户修改。
2. 先实现冻结 DDL、contract builder、假向量和负向测试，此阶段不下载模型。
3. 在具体 image/text embedding 模型、revision 和 processor 被确认后，再生成
   真实 segment vectors。模型选择是合同行数据，不允许修改 v1 DDL。
4. 对全部 current 且非 `technical_failure` 的 segment 生成完整覆盖，并执行
   中英文只读 self-test。
5. 产出新的 immutable delivery；不覆盖 v9-r2 基包。

## 禁止事项

- 不要把最终 SQLite 文件 SHA 写入 SQLite 自身。
- 不要修改 v9-r2 基础表、Qwen/Gemma runs 或 parsed outputs。
- 不要从文件名、目录名、相机元数据或旧文本报告伪造视觉向量。
- 不要把源视频、抽帧图片、代理、模型权重、缓存或 Python bytecode 放进 delivery。
- 不要把检索相似度写回语义真值表或自动提升为 `verified`。

## Mac 验收边界

`retrieval-v1/mac-acceptance-reference/` 中的 validator、importer 和回归测试是 Windows
交付必须通过的对端边界参考；不要在 Windows 上修改这些文件来放宽验收。
未来的不兼容需求只能发布 v2，已验收的 v1 delivery 不会被追溯作废。

该目录保留了测试所需的最小原相对路径布局，可独立执行：

```powershell
cd retrieval-v1\mac-acceptance-reference
python -m unittest discover -s tests -p "test_native_video_retrieval_v1_contract.py"
```

预期为 13 条测试全部通过。这些 fixture 只验证冻结协议和导入边界，不能代替
Windows 的真实像素 embedding 与中英文召回验收。
