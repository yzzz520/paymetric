# 第三方依赖清单

本项目为独立实现。下表只列出**运行时依赖**（pip 包）与**容器镜像**，用于说明
环境可复现性与许可边界；不含任何上游项目源码。

## Python 依赖

| 包 | 版本（实测安装） | 许可证 | 用途 |
|---|---|---|---|
| sqlglot | 30.40.0 | MIT | SQL 解析 / AST 校验 / 方言转换 / 血缘抽取 |
| sqlalchemy | 2.1.10 | MIT | 引擎与会话管理、Core 表定义、批量写入 |
| pydantic | 2.14.4 | MIT | 指标 DSL 模型与交叉校验 |
| pydantic-settings | 2.16.4 | MIT | 环境变量配置加载 |
| fastapi | 0.168.0 | MIT | HTTP API |
| uvicorn | 0.56.0 | BSD-3-Clause | ASGI 服务器 |
| pyyaml | 6.0.4 | MIT | 指标 YAML 解析 |
| httpx | 0.29.0 | BSD-3-Clause | FastAPI TestClient 传输层 |
| numpy | 2.5.5 | BSD-3-Clause | 测试与统计辅助 |
| pytest | 9.2.0 | MIT | 测试框架 |
| openai | 1.x（可选，未安装） | Apache-2.0 | LLM 兜底路径；无 key 时不加载 |

> `openai` 属于 `[llm]` extra，仅在有 API key 时安装使用。缺少该包或无 key 时，
> NL 层自动走确定性 mock 路径，整条链路与全部测试仍可离线运行。

## 容器镜像

| 镜像 | 固定 tag | 用途 | profile |
|---|---|---|---|
| pgvector/pgvector | pg16 | 元数据库（含向量扩展，为后续 RAG 预留） | 默认 |
| minio/minio | RELEASE.2024-12-18T13-15-44Z | S3 兼容对象存储（Iceberg warehouse） | 默认 |
| minio/mc | RELEASE.2024-11-21T17-21-54Z | 建桶与策略初始化 | 默认 |
| apache/kafka | 3.8.1 | KRaft 单节点事件总线 | full |
| postgres | 16-alpine | Iceberg REST catalog 元数据 | full |
| tabulario/iceberg-rest | 1.6.0 | Iceberg REST catalog | full |
| bitnami/spark | 3.5 | Structured Streaming / 回刷作业 | full / tools |
| apache/doris | 2.1.7-fe-x86_64 / 2.1.7-be-x86_64 | 查询加速与看板 | full / doris |

Spark 依赖以 `--packages` 方式在提交时解析，版本与镜像对齐：

- `org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.6`
- `org.apache.iceberg:iceberg-spark-runtime-3.5_2.12:1.5.2`
- `org.apache.iceberg:iceberg-aws-bundle:1.5.2`
- `org.apache.hadoop:hadoop-aws:3.3.4`

## 许可与再分发说明

- 本项目代码：MIT（见 `LICENSE`）。
- 上表依赖按其自身许可证使用，未修改、未内联其源码。
- 数据为**全合成**数据，由 `src/paymetric/events/generator.py` 生成，不含任何真实
  商户、卡号或个人信息；因此仓库中不涉及 PCI-DSS 数据。
