# 架构

## 1. 一句话

`paymetric` 是跨境收单场景的**实时数仓 + 指标语义层 + 自然语言取数**平台：
事件从网关进 Kafka，落 Iceberg ODS，经分层建模产出 DWD/DIM/DWS/ADS；
所有对外指标由 YAML 定义、编译成 SQL；自然语言问题经「检索 → 规划 → 模板编译 →
AST 校验 → 执行」变成结果集，并可对指标异动做维度贡献度归因。

## 2. 全局数据流

```
            ┌──────────────────────── 合成事件源（含故障注入） ────────────────────────┐
            │  countries / channels / merchants / fx 游走 / 金额长尾 / 24h 潮汐        │
            │  defects: 渠道成功率下跌 · 重复投递 · 乱序 · 脏数据 · 迟到              │
            └───────────────────────────────┬──────────────────────────────────────────┘
                                            │  payment.attempt.v1 / refund / chargeback / recon
                                            ▼
  ┌─────────────┐   ┌────────────────────────────────────────────┐   ┌──────────────────────┐
  │   Kafka     │──▶│  Spark Structured Streaming                │──▶│  Iceberg (MinIO)     │
  │  KRaft×1    │   │  解析 → 校验标记 → 水位去重 → foreachBatch   │   │  ods_payment_event   │
  └─────────────┘   │  → MERGE ON attempt_id（幂等 sink）         │   │  按天分区 + compaction│
                    └────────────────────────────────────────────┘   └──────────┬───────────┘
                                                                                │
    ┌───────────────────────────────────────────────────────────────────────────▼──────────┐
    │  数仓分层（warehouse/*.sql，SQLite / PostgreSQL / Doris 可跑）                        │
    │  00_schema  →  10_ods  →  20_dwd  →  30_dim_scd2  →  40_dws  →  50_ads(+语义视图)     │
    └───────────────────────────────────────┬──────────────────────────────────────────────┘
                                            │
        ┌───────────────────────────────────┼───────────────────────────────────┐
        ▼                                   ▼                                   ▼
┌────────────────┐              ┌──────────────────────┐            ┌──────────────────────┐
│ 指标语义层      │              │ 血缘                  │            │ ADS 看板表            │
│ metrics/*.yaml │              │ sqlglot 表级/列级      │            │ ads_pay_success_rate │
│ DSL → 编译 SQL │              │ metric 节点入图        │            │ ads_channel_cost     │
└───────┬────────┘              └──────────┬───────────┘            │ ads_recon_diff       │
        │                                  │                        └──────────────────────┘
        ▼                                  ▼
┌──────────────────────────────────────────────────────────────────┐
│ AI / 取数层                                                       │
│  Retriever（同义词精确 + 字符 n-gram + 最长公共子串）              │
│  Planner（意图分类 / 槽位填充 / 时间解析 / 越权拦截）              │
│  Compiler（模板优先，确定性）  ──失败──▶ SqlGenerator（LLM / mock） │
│  Validator（sqlglot AST：只读 / 白名单 / 禁笛卡尔积 / 强制 LIMIT） │
│  Executor（执行 + 错误回灌重试 1 次）                              │
└───────────────────────────────┬──────────────────────────────────┘
                                ▼
        ┌───────────────────────┼────────────────────────┐
        ▼                       ▼                        ▼
┌───────────────┐     ┌──────────────────┐     ┌────────────────────┐
│ FastAPI        │     │ MCP server       │     │ 归因 insight        │
│ /metrics       │     │ query_metric     │     │ rate/mix 加法分解   │
│ /query         │     │ drilldown        │     │ 维度组合定位        │
│ /lineage/{t}   │     │ get_lineage      │     │ 文字洞察            │
│ /insight/...   │     └──────────────────┘     └────────────────────┘
│ /evals/run     │
└───────────────┘
```

## 3. 代码模块职责

| 模块 | 关键文件 | 职责 | 依赖 |
|---|---|---|---|
| 配置 | `config.py` | 路径、行数上限、LLM 开关、表白名单常量 | — |
| 存储 | `db/session.py`、`db/models.py` | SQL 脚本执行器、查询封装、ODS/dim 写入的 Core 表 | sqlalchemy |
| 事件 | `events/generator.py`、`events/defects.py` | 合成事件 + 5 类故障注入（每类可单独开关、可统计影响行数） | — |
| 建模 | `warehouse/*.sql` | 6 个分层文件，按序执行，幂等 | — |
| 语义层 | `semantic/model.py`、`compiler.py`、`registry.py` | DSL 校验、DSL→SQL、指标注册与混合检索 | pydantic, sqlglot |
| 血缘 | `lineage/parser.py`、`graph.py` | 表级/列级血缘，CTE 穿透，metric 节点 | sqlglot |
| 取数 | `nl2sql/retriever.py` … `evaluator.py` | 五阶段链路 + 评测 | sqlglot, openai(可选) |
| 知识库 | `knowledge/{chunker,embedder,store,retriever,ingest}.py` | 分块、三级 embedding、向量存取、hybrid 检索（RRF） |
| RAG | `rag/context.py` | 检索结果 → 提示上下文 + 值过滤器（Pix→BR） |
| 归因 | `insight/attribution.py` | rate / mix 加法分解、维度扫描、洞察文本 | — |
| 服务 | `api/`、`mcp/server.py` | HTTP 与 MCP 两种出口，薄封装 | fastapi |
| 提交 | `spark_jobs/` | 流式入湖 + 回刷（compose 里跑） | pyspark |
| 入口 | `cli.py` | `gen / build / metrics / lineage / ask / attribution / eval / demo / serve / mcp` | — |

## 4. 三种运行形态

| 形态 | 命令 | 需要什么 | 用途 |
|---|---|---|---|
| 离线全链路 | `python -m paymetric.cli demo` | 只要 Python，SQLite 内存/文件库 | 本地开发、CI、面试现场演示 |
| HTTP 服务 | `python -m paymetric.cli serve` | 同上 + uvicorn | 前端/看板联调 |
| 集群形态 | `docker compose --profile full up -d` | Docker，≥8 GB | Kafka + Spark + Iceberg + Doris 真链路 |

**离线形态是主形态**：指标编译、Text-to-SQL 评测、归因验证全部不依赖 Kafka/Spark/网络。
集群形态只验证"这段逻辑在真实引擎上同样成立"，它的 SQL 变换与 `warehouse/` 中的
分层 SQL 一一对应，后者才是被单测覆盖的那份。

## 5. 分层与调用方向的约束

- `semantic/` 不认识 `nl2sql/`；`nl2sql/` 只通过 `semantic.compiler` 生成 SQL。
- `lineage/` 只读 SQL 文件与指标定义，不连数据库。
- `api/`、`mcp/` 是出口，不允许内含业务规则；每个端点都是一次模块调用。
- 归因只依赖 `semantic.compiler.compile_components`，不自己拼 SQL。

这四条保证了「一个口径只有一处实现」：改 `metrics/*.yaml` 会同时影响看板 SQL、NL 取数、
MCP 工具与归因口径，不需要改四个地方。

## 6. 行数上限与容错

- 每条生成 SQL 都强制 `LIMIT`（默认 1000，`PAYMETRIC_MAX_ROWS`），validator 追加而非仅告警。
- 执行错误 → 错误文本回灌生成器重试 1 次（`PAYMETRIC_MAX_RETRIES`）；再失败就报 `error`，
  不返回"看起来对"的空结果。
- 无 LLM key → `SqlGenerator` 走确定性 mock；指标未命中时**不猜**，直接 `rejected`。
