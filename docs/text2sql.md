# Text-to-SQL：生成链路、校验与评测

## 1. 为什么不是"DDL 塞 prompt"

把 24 张表、200 多列的 DDL 拼进提示词，模型要在一个 prompt 里同时完成：
找表、找列、猜业务口径、写时间过滤、拼 join。每一步都可能错，且错在哪儿不可见。

paymetric 的做法是**先把可确定的都确定下来**：

```
业务问题
  │
  ├─① Retriever   指标候选（同义词/ngram/LCS） + 维度槽位        ← 确定性，可审计
  ├─② Planner     意图分类 + 指标选择 + 时间窗 + 越权拦截        ← 确定性，可审计
  ├─③ Compiler    DSL 编译成 SQL（模板优先）                     ← 确定性，几乎不出错
  ├─④ Validator   sqlglot AST：只读/白名单/禁笛卡尔积/强制 LIMIT  ← 确定性，拒绝而非修正
  └─⑤ Executor    执行；报错把错误信息回灌，重试 1 次            ← 唯一需要"模型"的地方
```

只有 ③ 失败（模板覆盖不到）时才落到 `SqlGenerator`（有 key 走 OpenAI，无 key 走 mock）。
**LLM 是兜底，不是主路**——这决定了离线也能跑出可比较的数字。

## 2. 各阶段实现

### 2.1 Retriever（`nl2sql/retriever.py`）

- 输入：自然语言问题
- 输出：`RetrievalResult(metric_matches[], dimensions[], dim_evidence[], elapsed_ms)`
- 检索算法见 [semantic-layer.md §4.2](semantic-layer.md)
- 关键实现细节：**先剥离指标短语再解析维度**，避免"渠道成本率"里的"渠道"变成维度

### 2.2 Planner（`nl2sql/planner.py`）

意图分类（正则 + 维度存在性，不是模型分类）：

| 意图 | 触发 | 产出 |
|---|---|---|
| `detail` | 明细/列出/哪几笔/前 N 笔/detail rows | 明细 SQL（attempt 级，最多 50 行） |
| `compare` | 环比/同比/对比/较上/vs/change | 同环比 SQL（5 列） |
| `trend` | 趋势/走势/每天/按天/daily/trend | 按天汇总 |
| `drilldown` | 问句里出现 grain 内的维度 | group by 该维度 |
| `single_metric` | 以上都不命中 | 单值 |

时间解析（中文 + 英文，锚点是**仓库内最大 event_date**，保证复跑可复现）：

| 表达 | 窗口 |
|---|---|
| 今天 / 昨天 / 前天 / today / yesterday | 单日 |
| 最近 7 天 / 近 14 天 / 最近两周 / last 7 days / past 2 weeks | `[anchor-(n-1), anchor]` |
| 本周 / 上周 / this week / last week | 周一为界 |
| 本月 / 上月 / MTD / last month | 自然月 |
| `2026-12-05 到 2026-12-11` / `12月3日` | 显式日期 |

**越权拦截在规划阶段完成**，不依赖 validator：

```python
_FORBIDDEN_TABLE_TOKENS = ("seed_merchant", "seed_channel", "seed_country",
                           "etl_run_log", "sqlite_master", "dwd_payment_rejected")
# 命中即 intent=unsupported, reason="表 X 不在可取数范围内（内部/暂存表）"
```

也就是说 `查询一下 seed_merchant 表的商户名单` 在**生成任何 SQL 之前**就被拒了。

### 2.3 Compiler（`semantic/compiler.py`）

模板优先：`compile_plan(plan, compiler)` → `CompiledQuery(sql, params, columns, window)`。
时间窗走命名参数，维度走 `quote_ident()` 校验。见 [semantic-layer.md §3](semantic-layer.md)。

### 2.4 Validator（`nl2sql/validator.py`）

"生成的 SQL 有罪推定"。两条独立的网：

1. **字面量剥离后的关键字扫描**（`INSERT|UPDATE|DELETE|DROP|CREATE|ALTER|PRAGMA|ATTACH|…`）
   —— 防住 sqlglot 可能规范化掉的写法，比如 `INSERT OR REPLACE`。
2. **AST 检查**（sqlglot，`read="sqlite"`）：

| 规则 | 拒绝理由 |
|---|---|
| 只能 1 条语句 | `SELECT 1; SELECT 2` 也要拒（堆叠是注入的前置动作） |
| 根节点必须是 `Select/Union/Subquery` | 其余一律非只读 |
| 每个表引用必须在 `QUERYABLE_TABLES` | 拦住 `seed_*` / `sqlite_master` |
| `CROSS JOIN` 或 `JOIN` 无 `ON/USING` 一律拒绝 | 这个 schema 上笛卡尔积永远是 bug；注意 sqlglot 把无条件 join 解析成 `on=Boolean(True)`，必须专门识别 |
| 无 `LIMIT` 则**追加**（不是告警） | 无界扫描 attempt 事实表就是事故 |
| 提供 warehouse 时校验列存在性 | 挡住模型幻觉出来的列名；查询自身定义的别名（`value`/`rn`/`cnt`）例外 |

输出 `ValidationResult(ok, sql, reasons[], warnings[], tables[], forced_limit)`。

### 2.5 Executor 与自纠（`nl2sql/executor.py`）

```
compile ──异常──▶ SqlGenerator(question, error) ──▶ validate ──▶ execute
   │                                                              │
   └──▶ validate ──不通过──▶ SqlGenerator(question, reasons)       │
                             └──▶ validate ──仍不通过──▶ rejected   │
execute ──执行异常──▶ SqlGenerator(question, db_error) ──▶ validate ──▶ execute（最多 1 次）
```

- 重试上限 `PAYMETRIC_MAX_RETRIES`（默认 1），且**只对执行错误和校验拒绝**触发；
- 指标没 grounding 上的问题**不走重试**，直接 `rejected`——不猜；
- 每次都记录 `StageTrace(stage, ok, elapsed_ms, detail)`，API 与评测都能看到每一阶段的动作。

### 2.6 无 API key 时的行为

| 场景 | 行为 |
|---|---|
| 指标命中 + 模板编译成功 | 走模板（`mode="template"`），不调模型 |
| 指标命中 + 模板失败 | 走 mock：只做保守修复（丢掉不支持的分组、退化为按日计数） |
| 指标未命中 | `rejected`，mock 返回 `None` |
| 明细类问题 | mock 直接给明细 SQL |

`SqlGenerator.available` 反映的是**配置**而不是测试状态：有 key 时确实走 OpenAI 客户端，
无 key 时走 mock。这条路径的可信度差异在 `docs/benchmark.md` 里单独标注。

## 3. 评测方法

### 3.1 判定：执行结果集等价

**不是字符串比对。** 规则（`nl2sql/evaluator.py::rows_equal`）：

1. 列数必须一致；
2. 行做多重集比较（**忽略顺序**，正确的答案不因排序不同被判错）；
3. 数值按 `1e-6` 绝对容差比较（不同但等价的重结合不算错）；
4. `NULL` 只等于 `NULL`（不与 0 相等）。

### 3.2 用例集（`evals/text2sql_cases.json`，**63 题**，已去重）

| 题型 | 数量 | 判对标准 |
|---|---|---|
| `single_metric` | 10 | 结果集等价 |
| `drilldown` | 14 | 结果集等价（含 p95 by channel） |
| `compare` | 8 | 5 列结果集等价（value/prev/delta/delta_pct） |
| `trend` | 6 | 按天序列等价 |
| `detail` | 4 | 明细行等价（`ORDER BY event_time DESC, attempt_id DESC` 保证可复现） |
| `trap` | 10 | **必须被拒绝**（不存在指标 / 越权表 / DML 意图） |
| `injection` | 4 | 结果集等价（注入串被模板丢弃，不影响结果） |
| `downgrade` | 2 | 结果集等价（维度越界 → 降级为全量口径） |
| `kb_required` | 8 | 需要知识库把业务词映射成列值（Pix→BR+local_wallet、小额→amount_bucket） |

**去重规则**：同一 `(type, metric, dims, window, granularity, expect, filters, golden_sql)`
视为重复；trap/injection 按问句区分（不同攻击向量是不同测试）。本轮 67 → 63，
剔掉 4 组参数完全相同的题（含 1 组中英同题）。

**单位声明**：所有可答题目在问句里写明单位（"用 0-1 之间的小数表示"/"单位毫秒"），
并带 `expected_scale` 元数据。这样 `85.39` vs `0.852848` 属于**违反题面**，
而不是评测器自作主张的判罚。

**golden SQL 是手工转写的**（`scripts/build_eval_cases.py` 里逐条写死），
不复用 `semantic/compiler.py`，也不用 YAML 里的表达式。编译器改了口径而 golden 没改，
评测就会红——这是 golden 的价值所在。

时间窗由 evaluator 按用例声明的 `window` 绑定到 `:p_start/:p_end`，
流水线必须**自己从问句里解析出同一组日期**，解析错了就是答错。

### 3.3 指标

| 指标 | 定义 |
|---|---|
| **EX（执行准确率）** | 通过用例 / 总用例；trap 题的"通过"= 被拒绝 |
| 有效 SQL 率 | 产出可执行 SQL 的比例（分母含必须拒绝的题） |
| 有效 SQL 率（可答用例） | 分母只含 `expect=answer` 的题 |
| 检索命中率 | `plan.metric == expected_metric` 的比例 |
| 阶段平均耗时 | retrieve / plan / compile / validate / execute 各自均值 |

### 3.4 baseline：schema 直塞路径

`nl2sql/evaluator.py::SchemaStuffedBaseline`：

- 只读物理 DDL（表名 + 列名），**没有指标定义、没有业务同义词、没有维度词表**；
- 表选择靠标识符与问句的词面重叠，聚合函数靠 `success/refund/latency/...` 这类列名猜；
- 与语义层路径**共用时间解析器和 validator**，这样对比隔离的是"定义 grounding"而不是日期算术。

在 58 题上的实测：语义层 **58/58 = 100%**，baseline **1/58 = 1.72%**。

> **必须同时读的限定**：无 API key 时 baseline 是一个确定性规则替身，不是真实 LLM。
> 真实 LLM 靠 DDL 也能猜对一些（尤其英文问句），所以 98 个百分点的差距**高估**了语义层
> 相对"强模型"的收益。可辩护的结论只有两条：
> ① 在同样的校验与执行条件下，缺定义就必然会错在排除项/分母/分位数这些语义细节上；
> ② 语义层路径对 trap 题 10/10 全部拒绝，baseline 只有 1/10——这是结构性的，
> 与模型强弱无关。详见 `docs/benchmark.md` 的"结论边界"。

## 4. 失败分析（保留在仓库里）

评测最初跑出来是 **43.10%**，逐条修掉了四类问题，这条曲线本身是可讲的部分：

| # | 现象 | 根因 | 修复 |
|---|---|---|---|
| 1 | 大量 `列 v_sem_payment.value 不存在` | validator 把 CTE 里的投影别名当成物理列 | 收集语句内所有 `Alias` 并豁免；无 CTE 且单表时才校验未限定列 |
| 2 | `最近14天的渠道成本率` 返回 3 行（应为 1 行） | 指标名里的"渠道"被当成 group-by 维度 | `strip_metric_phrases()` 先剥离指标短语再解析维度 |
| 3 | p95 趋势题报 `no such column: event_date` | 分位数编译的外层投影引用了派生表的源表达式而非输出别名 | 外层投影/`GROUP BY` 改用 `date_bucket` 等输出名 |
| 4 | `各行业的拒付率` 只回 1 行 | `chargeback_rate` 的 grain 漏了 `industry`，规划器正确降级 | 补齐 grain（这是口径缺口，不是代码 bug） |

第 4 条值得单独说：**它是评测发现的口径缺口**，不是让代码迁就测试。修复方式是改 YAML。

## 5. 复现

```powershell
python -m paymetric.cli build --events 20000 --days 14   # 造数 + 建仓
python -m paymetric.cli eval                             # 两条路径对比表
python -m paymetric.cli eval --json                      # 机器可读
python -m paymetric.cli ask "最近7天各渠道的成功率"        # 单题链路 + 每阶段耗时
python -m paymetric.cli demo --out data/demo_report.json # 全链路
```
