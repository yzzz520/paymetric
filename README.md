# paymetric

![tests](https://github.com/yzzz520/paymetric/actions/workflows/ci.yml/badge.svg)

**跨境支付实时数仓 · 指标语义层 · 自然语言取数平台**

一句话：把「支付成功率为什么跌了」这个问题，从提需求排期变成一句话问出来，并且能定位到
具体的国家 × 渠道组合。

```
Kafka ──▶ Spark Streaming ──▶ Iceberg(ODS) ──▶ DWD/DIM(SCD2)/DWS/ADS
                                                      │
                                         指标语义层（YAML DSL → SQL）
                                                      │
                     ┌────────────────────────────────┼──────────────────────────────┐
                     ▼                                ▼                              ▼
              FastAPI /query                 MCP server (stdio)              归因 insight
          NL → SQL → 结果集                  指标/下钻/血缘工具            rate/mix 加法分解
```

## 实测数字（全部由本仓代码跑出，见 `docs/benchmark.md`）

| 项 | 结果 |
|---|---|
| 合成事件生成 | 20,600 行 / 20,000 次尝试，**504–539 ms**（38.2k–40.9k rows/s，单线程） |
| 分层建模 | 6 个 SQL 层，**592–693 ms / 62 条语句**；ODS 20,600 → DWD 19,612（去重 588、拒绝脏数据 400） |
| 指标语义层 | 8 个指标全部编译并在 SQLite 上执行，SQL 215–371 字符 |
| 血缘 | 24 张表/视图、**226 条列级血缘边**、8 个指标节点、0 解析失败 |
| Text-to-SQL 四臂（63 题，真实 LLM） | A schema-only **4.76%** / B +校验自纠 **6.35%** / C 语义层 **87.30%** / D 语义层+RAG **100%** |
| 拆分（避免误读） | 非 KB 子集 55 题：C **55/55**、D **55/55**（C 已饱和）；KB 子集 8 题：C **0/8**、D **8/8** |
| RAG 对照实验 | 同一张值映射表换成静态字典（不检索）：**同样 63/63、逐题 0 差异** → 增益来自「值映射层」，本规模下检索不是必要条件（benchmark §5.5） |
| 词表不可枚举子集（12 题） | static **3/12** / **sparse 4/12** / dense 3/12 / hybrid 3/12 → 检索净增益 **+1 题**，其余 8 题受限于 planner 指标别名槽位与语料覆盖（benchmark §5.7） |
| 知识库 | 14 篇文档 → **161 块**；embedding **ollama/nomic-embed-text 768 维**；检索 recall@5 **93.75%（sparse）**，`corpus_hash=4c1e70c9a140ed37` |
| 失败归因分类 | A 臂 60 条失败：口径 58.3% / 列结构 16.7% / 该拒未拒 15.0% / 粒度 10.0%，**语法 0** |
| 归因定位 | 注入 `BR × card` 20 点下跌，归因 **Top-1 = BR / card，命中**；加性误差 1.2e-17 |
| 实时链路 | Kafka 3.8.1 → Spark Structured Streaming → Parquet：**6,240 消费 / 5,999 落盘**；同 checkpoint 重放 3 次 **0 新增**（offset 续跑），**换 checkpoint 全量重放则 2,999→5,998 行**（写入不幂等，实测）；倾斜最慢 task **10.63 → 5.40 ms** |**Iceberg MERGE 幂等实测成立**（换 checkpoint 2,999 → 2,999，`inserted=0`；Parquet 同样操作 2,999 → 5,998）（§10） |
| 测试 | **269 用例 / 263 通过 / 6 跳过**（离线；Kafka/Spark/Iceberg 用例由 PAYMETRIC_RUN_REALTIME=1 门控） |

> baseline 是无 API key 时的确定性规则替身，不是真实 LLM；这个对比的边界写在
> `docs/benchmark.md §5.1`，请连读。

## 快速开始（Windows + PowerShell，无需 make / Docker / 网络服务）

```powershell
# 1. 环境
uv venv --python 3.12 .venv
uv pip install -i https://pypi.tuna.tsinghua.edu.cn/simple `
    "sqlglot>=25.0" "sqlalchemy>=2.0" "pydantic>=2.6" "pydantic-settings>=2.2" `
    "fastapi>=0.110" "uvicorn>=0.29" "pyyaml>=6.0" "httpx>=0.27" "pytest>=8.0" "numpy>=1.26"
uv pip install -e . --no-deps

# 2. 一条命令跑完全链路（造数 → 建仓 → 指标 → 评测 → 归因）
.\.venv\Scripts\python.exe -m paymetric.cli demo

# 3. 或者分步
.\.venv\Scripts\python.exe -m paymetric.cli build --events 20000 --days 14
.\.venv\Scripts\python.exe -m paymetric.cli metrics
.\.venv\Scripts\python.exe -m paymetric.cli eval
.\.venv\Scripts\python.exe -m paymetric.cli ask "最近7天各渠道的成功率"
.\.venv\Scripts\python.exe -m paymetric.cli attribution --metric pay_success_rate --day 2026-12-11
.\.venv\Scripts\python.exe -m paymetric.cli lineage --node v_sem_payment

# 4. 测试
.\.venv\Scripts\python.exe -m pytest -q

# 5. 服务
.\.venv\Scripts\python.exe -m paymetric.cli serve          # http://127.0.0.1:8000/docs
.\.venv\Scripts\python.exe -m paymetric.cli mcp            # stdio JSON-RPC
```

也可以直接 `powershell -ExecutionPolicy Bypass -File scripts\demo.ps1`（会帮你建 venv、装依赖、
跑测试、跑 demo）。

> 若 `uv pip install -e .` 因本机构建后端受限而失败，`pip`/`uv` 无法生成可编辑安装时，
> 可用等价方式：`$env:PYTHONPATH="src"`，或把 `src` 目录写入 venv 的 `.pth`。CLI 与测试
> 在两种方式下都可用。

## 目录结构

```
paymetric/
├─ warehouse/             # 6 个分层 SQL（SQLite/PG/Doris 可跑）
│  ├─ 00_schema.sql       #   落地表 + 种子维表 + 审计表
│  ├─ 10_ods.sql          #   append-only 原始层
│  ├─ 20_dwd.sql          #   校验/去重/迟到标记 + 辅助事实
│  ├─ 30_dim_scd2.sql     #   SCD2 拉链 + 汇率快照 + 日历
│  ├─ 40_dws.sql          #   宽表（含组内秩 p95）
│  └─ 50_ads.sql          #   看板表 + 语义视图 v_sem_payment
├─ metrics/               # 8 个指标 YAML（含 changelog 与 grain）
├─ src/paymetric/
│  ├─ config.py           #   配置与表白名单
│  ├─ db/                 #   引擎、SQL 执行器、Core 表
│  ├─ events/             #   事件生成器 + 5 类故障注入
│  ├─ semantic/           #   DSL 模型 / 编译器 / 注册中心
│  ├─ lineage/            #   sqlglot 表级 + 列级血缘（CTE 穿透）
│  ├─ nl2sql/             #   检索 → 规划 → 编译 → 校验 → 执行 → 评测
│  ├─ insight/            #   rate/mix 加法分解与洞察文本
│  ├─ mcp/                #   stdio JSON-RPC 工具服务
│  ├─ api/                #   FastAPI 路由
│  └─ cli.py
├─ evals/                 # 58 题评测集 + 说明
├─ spark_jobs/            # Kafka → Iceberg 流式 + 回刷（compose 里跑）
├─ tests/                 # 11 个测试文件 / 185 用例，全离线
├─ docs/                  # 架构 / 数据模型 / 语义层 / Text2SQL / 决策 / benchmark
├─ docker-compose.yml     # default / full / tools / doris 四种 profile
└─ Dockerfile
```

## 核心能力

### 1. 分层建模（真实可执行）

ODS 无损落地 → DWD 校验+去重（`attempt_id` 幂等）+ 迟到标记 → DIM 用 **SCD2** 保留费率历史
→ DWS 宽表（含组内秩实现的 p95）→ ADS 看板 + `v_sem_payment` 语义视图。
事实 join 维表用 **as-of**（`>= valid_from AND < valid_to`），历史收入不会被新费率重写。

### 2. 指标语义层

YAML 定义指标：口径句子、分子分母、允许下钻的维度（grain）、排除项、同义词、owner、
版本与 changelog。编译期做交叉校验（`version` 必须等于 changelog 末条、grain 只能是已知维度、
source 必须在白名单），8 个指标全部可编译执行。同环比不是另一套 SQL，而是同一个 value CTE
跑两遍再 join。

### 3. 血缘

`sqlglot` 解析 `warehouse/*.sql`，抽表级与**列级**血缘，能穿透 CTE 与子查询
（`dws_pay_succ_1h.event_date ← dwd_payment_attempt.event_date`）。
多表语句里的未限定列报"未知"（`?.col`），不猜。指标也进图，于是
"改这张表会影响哪些指标"是一次图查询。

### 4. Text-to-SQL

`检索 → 规划 → 模板编译 → AST 校验 → 执行`，每阶段有 trace 与耗时。
校验规则：单语句、只读、表白名单、禁笛卡尔积、强制 LIMIT、列存在性。
执行报错把数据库错误原文回灌重试 1 次。指标没 grounding 上就拒绝，不猜。
无 API key 时自动走确定性 mock，整条链路离线可跑、可评测。

### 5. 归因

对指标异动做**加法分解**：`ΔR = Σ w·Δr（rate 效应）+ Σ Δw·r（mix 效应）`，
两项之和精确等于观测到的变化（实测残差 1.2e-17）。按主导效应族排序，
避免"流量结构抖动"冒充"渠道变差"，输出排序 + 文字洞察。

### 6. 三种出口

- **CLI**：`demo / build / metrics / eval / ask / attribution / lineage`
- **FastAPI**：`GET /metrics`、`POST /query`、`POST /metrics/query`、`GET /lineage/{table}`、
  `GET /insight/attribution`、`POST /evals/run`
- **MCP**：`query_metric` / `drilldown` / `get_lineage`（stdio JSON-RPC，子进程测试覆盖）

## Docker（可选）

```powershell
Copy-Item .env.example .env        # 改密码；不建 .env 也能用默认值起默认 profile
docker compose config              # 只校验，不拉镜像
docker compose up -d postgres minio minio-init        # 默认 profile：元数据库 + 对象存储
docker compose --profile full up -d                   # + Kafka + Iceberg REST + Spark
docker compose --profile tools run --rm paymetric-seed # 灌种子数据
docker compose --profile full up -d doris-fe doris-be  # Doris 查询层
```

| profile | 服务 | 说明 |
|---|---|---|
| 默认 | postgres(pgvector) · minio · minio-init | API 后端与对象存储 |
| `full` | + kafka(KRaft 单节点) · kafka-init · iceberg-postgres · iceberg-rest · spark · doris-fe/be | 流式链路与查询加速 |
| `tools` | paymetric-seed · paymetric-eval · paymetric-backfill（+ catalog 依赖） | 一次性作业 |

**资源**：`full` profile 建议 ≥ 8 GB 可用内存；**单机 Doris（FE+BE）至少 4 GB 给 BE**，
否则 BE 起不来。仅跑默认 profile 约需 1 GB。

所有凭据走 `.env`（见 `.env.example`），compose 里全部是 `${VAR:-default}` 形式。

## 文档

| 文件 | 内容 |
|---|---|
| [docs/architecture.md](docs/architecture.md) | 数据流、模块职责、三种运行形态、调用方向约束 |
| [docs/data-model.md](docs/data-model.md) | 分层 DDL、星型模型、SCD2 机制、幂等键、方言差异 |
| [docs/semantic-layer.md](docs/semantic-layer.md) | 指标 DSL 规格、编译规则、注册中心与混合检索 |
| [docs/text2sql.md](docs/text2sql.md) | 五阶段链路、校验规则、评测方法、失败分析 |
| [docs/knowledge-base.md](docs/knowledge-base.md) | 语料构成、分块策略、三级后端、RRF、检索评测、RAG 注入点 |
| [docs/design-decisions.md](docs/design-decisions.md) | 16 条取舍：问题 → 备选 → 选择 → 理由 |
| [docs/realtime-e2e.md](docs/realtime-e2e.md) | 实时链路：拓扑、三条验证的真实输出、倾斜 before/after、**镜像拉取限制** |
| [docs/benchmark.md](docs/benchmark.md) | 全部实测数字（四臂消融 / 检索评测 / 实时链路）+ **未实测项清单** |
| [evals/README.md](evals/README.md) | 评测集结构与加题指南 |
| [THIRD_PARTY.md](THIRD_PARTY.md) | pip 依赖与容器镜像版本表 |

## 已知边界

- 数据是**全合成**的（无真实商户/卡号/个人信息），因此不含任何 PCI 数据。
- 集群链路（Kafka → Spark → Iceberg、Doris 加速）只做了 `docker compose config` 校验与
  代码审查，**未在本机端到端跑过**，见 `docs/benchmark.md §10`。
- **RAG 臂的 100% 不等于「检索有用」**：对照实验里换成静态字典（不检索）同样 63/63、
  逐题 0 差异，说明本规模下增益来自「值映射层」。检索的价值（可维护、可审计、兜底上下文）
  未被本评测集证明 —— 见 `docs/benchmark.md §5.5` 与 `docs/design-decisions.md` D15。
- 评测集为自建，非 KB 子集（55 题）在语义层臂上已**饱和**；它的用途是隔离口径/值映射能力，
  不是通用 Text-to-SQL 排名。词表不可枚举的 12 题见 `evals/kb_hard_cases.json`（独立成表）。
- 稠密检索在本中文语料上弱于稀疏（recall@5 50% vs 93.75%），流水线默认 `sparse`，
  理由与可切换项见 `docs/benchmark.md §6`。
- 分层 SQL 按 SQLite 可执行子集编写，PostgreSQL 实跑未验证（方言差异已文档化）。

## License

MIT，见 [LICENSE](LICENSE)。
