# 知识库与 RAG

简历 JD 里「结构化 + 非结构化融合、知识库、向量检索」这一条，落地成什么样子：
**14 篇业务文档 → 161 个块 → 768 维向量 → 三种检索 → 进 NL2SQL 的 grounding 与值过滤器**。
本文件回答"你的知识库是怎么建的、效果如何、哪一级后端真在跑"。

## 1. 语料构成（`knowledge/corpus/`）

| 文件 | 类型 | 内容 | 为什么需要 |
|---|---|---|---|
| `glossary.md` | 术语 | 授权/请款/清算/拒付/退款/3DS/收单行/卡组织/本地钱包/FX/金额段/迟到事件 + **国家与币种对照** | 统一用词，并提供 country↔代码映射（值过滤器依赖它） |
| `metric_pay_success_rate.md` | 口径 | 分子分母、排除项、PENDING 为何入分母、3DS 为何不排除、与财务口径差异、版本历史、常见误用 | DDL 里没有的商业约定 |
| `metric_channel_cost.md` | 口径 | 费率构成、汇率换算、结算周期、SCD2 费率变更 | 同上 |
| `metric_recon_diff.md` | 口径 | 容差、T+1 流程、差异原因分类（含占比） | 同上 |
| `channel_brazil.md` | 市场 | 卡组织构成、Pix、分期文化、失败码占比、成功率基线、典型故障模式 | 业务词汇 → 维度值 |
| `channel_india.md` | 市场 | UPI、强 2FA、数据本地化、失败码、与巴西对比 | 同上 |
| `runbook_slo.md` | 运维 | SLO 表、告警阈值（含最小样本量）、降级预案、告警后动作 | 事故期的问题 |
| `runbook_backfill.md` | 运维 | 分区覆盖规则、幂等注意、标准步骤、常见坑 | 回溯类问题 |
| `sql_patterns.md` | 模式 | 单值/下钻/同环比/分位数/Top-N 贡献/明细/失败分布/金额段排序 | "怎么写"类问题 |
| `data_model_guide.md` | 指南 | 分层职责、选表决策树、SCD2 join、金额/时间字段选择、索引 | "查哪张表"类问题 |
| `faq_metric_conflict.md` | FAQ | 「为什么两个报表数字不一样」的 6 个原因 + 排查顺序 | 最高频的追问 |
| `incident_2026_11.md` | 复盘 | 现象/12 分钟定位过程/处置/根因/改进项/可复用要点 | 让"耗时下降=快速拒绝"这类经验可被检索 |
| `metric_catalog.md` | **自动生成** | 由 `metrics/*.yaml` 生成的 8 个指标定义、分子分母、grain、changelog | 代码与文档不漂移 |
| `table_catalog.md` | **自动生成** | 由 `warehouse/*.sql` 生成的表/视图上游与列 | 同上 |

生成脚本：`python scripts/build_kb_catalog.py`（两个 catalog 文件已提交，保证干净 checkout 也能直接 ingest）。

## 2. 分块策略（`knowledge/chunker.py`）

- **按标题切**：`## 常见失败码` 是一个语义单元，从中间切断会让块各自都不可用。
  代码里跟踪 ``` 围栏，runbook 中的 `# 注释` 不会被误判为标题。
- **滑窗**：单节超过 400 字符时切 400/80（overlap 20%），跨边界的结论在相邻两块中都完整出现。
- **自描述**：每块文本前置 `[H1 > H2 > H3]`，窗口片段不会丢失上下文。
- **丢弃**：< 40 字符的碎片（标题孤行）不入库。

实测：14 篇文档 → **161 块**，平均 239 字符，最大 582 字符。
`heading_path` 保留完整链路，所以命中可以引用到 `metric_channel_cost.md > SCD2 与费率变更`。

## 3. 三级 embedding 后端（`knowledge/embedder.py`）

| 优先级 | 后端 | 模型 | 维度 | 探测方式 | 何时用 |
|---|---|---|---|---|---|
| 1 | `ollama` | `nomic-embed-text` | **768** | `POST /api/embeddings` 取一条向量看长度 | 本机有 Ollama（当前环境） |
| 2 | `openai_compat` | `PAYMETRIC_EMBED_MODEL` | 端点决定 | `POST {base}/embeddings` 一条 | 有远端 embedding 配额 |
| 3 | `sparse` | `tfidf-charbigram` | 词表大小 | 恒可用 | 离线/CI/无模型 |

**中文化**：CJK 按**字符 2-gram**，ASCII 按小写单词/数字；不引入 jieba（需维护领域词典，
而 2-gram 天然覆盖"渠道成本率 vs channel cost rate"这类中英混写）。TF-IDF 权重为平滑 IDF，
向量 L2 归一化。

**降级规则**：`PAYMETRIC_EMBED_BACKEND=auto`（默认）按上表探测；指定某一级但不可用时
**降级并在报告里写明原因**（`EmbedderChoice.degraded/degraded_reason/probed`）。
每个块的 `backend`、`model`、`dim` 三列都落库，`kb/stats` 按后端分组计数——
所以"实际用了哪一级"是查出来的，不是猜的。

**经验教训（已修）**：`nomic-embed-text` 需要任务前缀 `search_document:` / `search_query:`。
不带前缀时 recall@1 只有 27%，加上后仍为 27%（本语料上影响不大），但这个前缀是模型卡要求，
仍保留在实现里（`embed(kind="document"|"query")`）。

## 4. 存储（`knowledge/store.py` + `warehouse/60_kb.sql`）

```
kb_document(id, path, title, content_hash, mtime, tags, n_chunks, ingested_at)
kb_chunk(id, document_id, path, ordinal, heading_path, text, n_chars,
         embedding JSON, dim, backend, model)
kb_retrieval_log(id, query, method, backend, k, topk_ids, scores, latency_ms, created_at)
kb_meta(key, value)          -- embedding 元信息、corpus_hash
```

- 检索是 **numpy 全表扫描 + 余弦**：161 块规模下 15–20 ms，没有任何外部依赖。
- 预留 pgvector 分支但**未实现**，理由与阈值见 design-decision D14（约 10^5 块 / 多租户并发写
  才值得引入独立向量库）。
- `kb_retrieval_log` 落每次检索的 query/method/backend/topk/latency，`/kb/stats` 与前端可回看。

## 5. Hybrid 检索与 RRF

- 稀疏：TF-IDF 余弦
- 稠密：embedding 余弦
- 融合：**RRF**，`score(d) = Σ_s w_s / (60 + rank_s(d))`

为什么是 RRF 而不是加权求和：两个空间的余弦不可比（0.31 与 0.72 不是"相关两倍"），
RRF 只看排名、不需要归一化，且某一成员失效时融合结果仍稳定。公式与常数来源见 D12。

## 6. 检索评测（`evals/kb_cases.json` + `scripts/eval_kb.py`）

32 条标注查询，覆盖 metric/market/runbook/pattern/glossary/faq/incident/catalog 八类。
判定：命中要求 **文档路径 + 标题子串** 同时匹配（取对文档但取错小节不算命中），
多条期望之间是 any-of。

**实测（backend=ollama, model=nomic-embed-text, dim=768, 161 块, corpus=4c1e70c9a140ed37）**：

| 方法 | recall@1 | recall@3 | recall@5 | MRR | 平均耗时 |
|---|---|---|---|---|---|
| **sparse** | **62.50%** | **87.50%** | **93.75%** | **0.7656** | 50-52 ms |
| dense | 28.12% | 40.62% | 50.00% | 0.3641 | 45-49 ms |
| hybrid (RRF, 等权) | 37.50% | 68.75% | 84.38% | 0.5464 | 94-95 ms |

语料 14 篇 / **161 块** / `corpus_hash = 4c1e70c9a140ed37`；两次运行逐位相同（排序用
`(-score, path, ordinal)` 全序 tie-break）。

结论（不粉饰）：

1. **在本语料上稀疏检索明显强于稠密检索**。原因是语料是中文、术语高度重合，
   字面匹配（渠道/成本/差异率）几乎等价于语义匹配；`nomic-embed-text` 是英文为主的模型。
2. **等权 RRF 反而被弱的稠密成员拖累**（37.5% < 62.5%）。这不是 RRF 的错，是成员能力差距过大。
3. 因此流水线默认 `PAYMETRIC_RAG_METHOD=sparse`（**按实测选，不按偏好选**），
   稠密与 hybrid 保留为可选项与对照。若换成中文/多语 embedding 模型（如 bge-m3），
   应重跑本表后再改默认值。

未做的调优：RRF 权重（`w_sparse=1.0, w_dense=0.4`）未在产品里启用——它需要在本评测集上调参，
本集又会因此失去"未调参"的中立性，所以留作已知可调项而非既成事实。

## 7. RAG 如何进入 NL2SQL

`rag/context.py::RagGrounder` 对每个问题做两件事：

1. **prose 上下文**：top-3 块（含 `heading_path`）拼成 grounding 段落，注入 LLM 兜底 prompt；
   命中 `metric_*` / `incident_*` / `faq_*` 时额外写一条 `notes`（口径说明 / 历史事故 / 口径差异）。
2. **值过滤器**：把市场词汇映射成 SQL 谓词，例如
   `Pix → country='BR' AND channel='local_wallet'`、`小额 → amount_bucket='<10'`。

映射表 `VOCABULARY`（17 条）是**人工维护**的，但每条都要**知识库佐证**才生效：
别名必须出现在问句里，且值/别名必须出现在语料中。语料里没有的映射一律不产出——
错误的过滤器比没有过滤器更糟（它会安静地回答另一个问题）。

`NLQueryEngine(grounder=...)` 在 plan 之后注入 `Plan.extra_filters`，编译器把它拼进
`WHERE`，validator 再校验列存在性（过滤器只能引用 `v_sem_payment` 的列）。

## 8. 接口

```powershell
# CLI
python -m paymetric.cli kb stats
python -m paymetric.cli kb search "对账差异的容差是多少" --method sparse
python -m paymetric.cli kb ingest --backend sparse

# HTTP
GET /kb/stats
GET /kb/search?q=巴西Pix的成功率&k=5&method=sparse

# MCP tool
search_knowledge(query, k, method)
```

## 9. 测试（离线）

`tests/test_knowledge.py`（22）+ `tests/test_rag.py`（9）= **31 例**，全部离线：
chunker 的标题/围栏/滑窗/丢碎片、sparse embedder 的归一化与未 fit 报错、后端探测与降级、
store 往返与日志、RRF 共识与权重、`extract_filters` 的三条约束（别名在问句、语料佐证、
值不含引号）、`prompt_block` 的引用与预算、engine 过滤器落到 SQL 并被 validator 接受。

真 embedding 校验在 `@pytest.mark.skipif(PAYMETRIC_RUN_OLLAMA != "1")` 后面，默认跳过，
需要时 `PAYMETRIC_RUN_OLLAMA=1 pytest -k live_ollama`。

## 10. 未实现项（诚实清单）

| 项 | 状态 | 说明 |
|---|---|---|
| pgvector 分支 | 未实现 | 规模不够，见 D14；接口（`dense_search`）已抽象 |
| 中文专用 embedding | 未验证 | 只测了 `nomic-embed-text`；换 bge-m3 需重跑 §6 |
| RRF 权重调优 | 未启用 | 避免在有偏评测集上调参 |
| 文档自动增量索引 | 部分 | `ingest` 按 `content_hash` 只重写变化文档，但没有定时任务 |
| 答案引用回链到前端 | 未做 | `refs`/`heading_path` 已随响应返回 |
