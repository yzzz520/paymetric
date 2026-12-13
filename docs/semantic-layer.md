# 指标语义层

语义层解决的不是"怎么写 SQL"，而是"**这条指标到底怎么算，谁批准的，什么时候变的**"。

## 1. 文件即契约

每个指标一个 YAML，位于 `metrics/`。字段定义在 `semantic/model.py`（pydantic），
加载即校验，校验失败在 `MetricRegistry.issues` 里报出来而不是静默跳过。

```yaml
metric: pay_success_rate          # 唯一标识，必须匹配 ^[a-z][a-z0-9_]{2,63}$
title: 支付成功率                  # 展示名
domain: payment                   # 域，用于分组与 MCP 目录
definition: 成功支付尝试数 / 支付尝试总数（排除内部测试商户）   # 业务可签字的句子
synonyms: [支付成功率, 成功率, 支付通过率, 通过率, success rate, pay success rate]
grain: [country, region, risk_level, channel, channel_type,
        card_scheme, amount_bucket, merchant_id, industry]      # 允许下钻的维度
source: v_sem_payment             # 取数对象，必须在 QUERYABLE_TABLES 白名单内
time_column: event_date
filters:
  exclude:                        # 排除项是可执行谓词，不是注释
    - "is_internal = 1"
    - "merchant_id LIKE 'TEST%'"
kind: ratio                       # ratio | scalar | percentile
numerator:   "SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END)"
denominator: "COUNT(*)"
unit: ratio                       # ratio | ms | usd | count（决定展示与格式化）
value_format: "0.0000"
owner: data-payment
version: 3
changelog:
  - version: 1
    date: "2026-09-15"
    note: 首版，分子含 PENDING
  - version: 2
    date: "2026-10-20"
    note: 排除内部测试商户，与财务口径对齐
  - version: 3
    date: "2026-11-28"
    note: 明确 PENDING 计入分母（对客口径），分母不变但补文档
```

### 交叉校验（加载即失败）

| 规则 | 为什么 |
|---|---|
| `version` 必须等于 `changelog` 最后一条的 version | 否则"当前定义"和"变更史"对不上，审计链断了 |
| `changelog.version` 严格递增且唯一 | 允许并列版本号就等于允许两次静默改动 |
| `changelog` 不能为空 | 口径必须可追溯，没有历史就没有口径 |
| `grain` 只能取已知维度 | 防止拼错 `contry` 变成"该指标不支持这个维度" |
| `source` 必须在 `QUERYABLE_TABLES` | 防止指标挂到 `seed_*` / 内部表上 |
| `kind=ratio` 必须有 `numerator` 和 `denominator` | 分子/分母缺一就是没定义完 |
| `kind=percentile` 必须有 `percentile: {column, p}` | 分位数口径（含列与 p）必须显式 |

## 2. 三种指标形态

| kind | DSL 字段 | 编译出的 value 表达式 | 例 |
|---|---|---|---|
| `ratio` | `numerator` / `denominator` | `CAST((num) AS REAL) / NULLIF((den), 0)` | `pay_success_rate`、`refund_rate` |
| `scalar` | `numerator` | `(num)` | 预留（当前 8 个指标均可用 ratio 表达） |
| `percentile` | `percentile: {column, p}` | 组内秩取分位 | `p95_latency_ms` |

`NULLIF(den, 0)` 是刻意的：**零流量切片返回 NULL，不返回 0**。
成功率 0% 和"没有流量"是两个事实，混成一个会让告警误报（这也是看板最常错的地方）。

## 3. 编译规则

`semantic/compiler.py::MetricCompiler.compile(metric, dims, window, granularity, compare, limit)`

### 3.1 基本形态（ratio）

```sql
WITH base AS (
  SELECT "country" AS "country",
         CAST((SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END)) AS REAL)
           / NULLIF((COUNT(*)), 0) AS value
  FROM v_sem_payment
  WHERE event_date BETWEEN :p_start AND :p_end
    AND NOT (is_internal = 1) AND NOT (merchant_id LIKE 'TEST%')
  GROUP BY "country"
)
SELECT * FROM base ORDER BY value DESC LIMIT 1000
```

- 时间范围永远走**命名参数**（`:p_start` / `:p_end`），不拼字符串。
- 维度和列名经 `quote_ident()` 校验正则后才拼进去（不是"相信上游"）。
- 没有维度时不生成 `GROUP BY`，结果恰好一行。

### 3.2 时间粒度

| granularity | SQLite 表达式 | 输出列 |
|---|---|---|
| `day` | `event_date` | `date_bucket` |
| `week` | `strftime('%Y-%W', event_date)` | `date_bucket` |
| `month` | `strftime('%Y-%m', event_date)` | `date_bucket` |

PostgreSQL/Doris 分支集中在 `bucket_expr()`：`to_char(date_trunc('week', ...))` 等。
粒度决定排序（时间升序），无粒度时按 value 降序。

### 3.3 同环比

不新写一套 SQL，而是把同一个 value CTE 跑两遍再 join：

```sql
WITH cur AS ( ...:p_start..:p_end... ),
     prev AS ( ...:p_prev_start..:p_prev_end... )
SELECT cur."country" AS "country",
       cur.value AS value, prev.value AS prev_value,
       cur.value - prev.value AS delta,
       CASE WHEN prev.value IS NULL OR prev.value = 0 THEN NULL
            ELSE (cur.value - prev.value) / prev.value END AS delta_pct
FROM cur LEFT JOIN prev ON cur."country" = prev."country"
```

- 上一周期 = **等长、紧接在前面**的窗口（`TimeWindow.previous()`），7 天对比前 7 天。
- `LEFT JOIN`：当期有、基期无的组合保留，`prev_value` 为 NULL 而不是被丢掉。
- `delta` / `delta_pct` 在基期缺失时是 NULL——"涨了 100%"和"没有基期"不是一回事。

### 3.4 分位数

```sql
SELECT "channel" AS "channel",
       MIN(CASE WHEN rn * 100 >= 95 * cnt THEN latency_ms END) AS value
FROM (
  SELECT "channel" AS "channel", latency_ms,
         ROW_NUMBER() OVER (PARTITION BY "channel" ORDER BY latency_ms) AS rn,
         COUNT(*)     OVER (PARTITION BY "channel")                     AS cnt
  FROM v_sem_payment
  WHERE event_date BETWEEN :p_start AND :p_end
    AND NOT (latency_ms IS NULL) AND NOT (latency_ms <= 0)
) _ranked
GROUP BY "channel"
```

外层投影必须引用派生表的**输出别名**（`date_bucket` / 维度名），不能引用源表达式——
这是实现时踩过的坑，`tests/test_semantic.py::test_p95_on_hand_built_fixture` 用 7 行
手算数据（100..700 → p95 = 700）钉住了语义。

### 3.5 grain 强制

请求 `dims` 超出 `metric.grain` 直接抛 `ValueError`：

```python
ok, illegal = m.supports(dims)      # -> (False, ['currency'])
# ValueError: metric pay_success_rate does not support dimensions ['currency']
```

NL 层的做法是**降级并记录 note**（"维度 currency 不在 grain 中，已忽略为全量口径"），
而不是把非法维度硬塞进 SQL 造出一个业务上无意义的 group。

## 4. 注册中心与检索

`semantic/registry.py::MetricRegistry`

```python
registry = MetricRegistry.load()          # 目录 -> 指标
registry.validate()                       # 跨文件治理检查
registry.match("各渠道的成功率")            # -> [MetricMatch(...)]
registry.resolve_dimensions("各渠道的成功率")  # -> [("channel", "渠道")]
```

### 4.1 治理检查

| code | 级别 | 含义 |
|---|---|---|
| `duplicate_metric` | error | 同名指标在两个文件里定义，后者会被静默覆盖 → 直接报错 |
| `synonym_collision` | warning | 同一个业务词被两个指标占用（"成功率"到底是谁的） |
| `invalid_definition` | error | YAML 不满足 DSL 约束 |

`tests/test_semantic.py` 各有一条用例覆盖。

### 4.2 混合检索（Hybrid）

同义词精确匹配解决 80% 的常见问法，字符 n-gram 解决剩下的长尾：

| 情况 | 得分 | 策略 |
|---|---|---|
| 完全等于某个名称/同义词 | 1.00 | `exact` |
| 名称/同义词是问句的子串 | `0.80 + 0.19 × len(短语)/len(问句)` | `substring` |
| 最长公共子串 ≥ 2 且 ≥ 50% 的候选长度 | `0.55 + 0.10 × 覆盖率` | `substring` |
| 其它 | `0.55 × cos(3-gram) + 0.15 × SequenceMatcher` | `ngram` |

最长公共子串这一档是为中文加的：`拒付情况` 与 `拒付率` 的 3-gram 向量几乎不重叠
（一个 3-gram），余弦算出来 0.28 低于阈值；但共享的 `拒付` 是强信号，规则给 0.617，
能正确命中 `chargeback_rate`。

`tests/test_semantic.py::test_registry_match_is_hybrid_and_ranked` 同时断言
"该命中的命中"与"`今天天气如何` 必须返回空"。

### 4.3 指标短语剥离（避免维度泄漏）

`Retriever.strip_metric_phrases()` 先把命中指标的**名称/标题/同义词**从问句里挖掉，
再解析维度。否则：

- `最近14天的渠道成本率` → `渠道` 属于指标名，若不清洗会被当成 group-by 维度，
  本该一行的答案变成三行（这个 bug 在评测里暴露过，q003/q010）。

## 5. 注册中心 → 其它模块

| 消费方 | 用法 |
|---|---|
| 编译器 | `registry.get(name)` → `MetricDef` → SQL |
| NL 检索 | `registry.match()` / `resolve_dimensions()` |
| 血缘 | 每个指标成为 `metric:<name>` 节点，上游 = `v_sem_payment` + 表达式里的列 |
| MCP | `query_metric` / `drilldown` 工具直接按名字取指标 |
| FastAPI | `GET /metrics` 返回含 changelog 的全量目录 |

## 6. 8 个指标一览（实测值见 benchmark.md）

| metric | 形态 | 分子 / 分母 | grain 数 | ver |
|---|---|---|---|---|
| `pay_success_rate` | ratio | `SUM(status='SUCCESS')` / `COUNT(*)` | 9 | 3 |
| `auth_pass_rate` | ratio | 非授权类拒绝数 / `COUNT(*)` | 5 | 2 |
| `channel_cost_rate` | ratio | `SUM(cost_usd)` / `SUM(amount_usd)` | 4 | 2 |
| `refund_rate` | ratio | `SUM(has_refund)` / 成功笔数 | 6 | 2 |
| `chargeback_rate` | ratio | `SUM(is_chargeback)` / 成功笔数 | 7 | 2 |
| `recon_diff_rate` | ratio | `SUM(has_recon_diff)` / `COUNT(*)` | 3 | 1 |
| `p95_latency_ms` | percentile | `latency_ms` p95 | 4 | 2 |
| `merchant_arpu` | ratio | `SUM(net_revenue_usd)` / `COUNT(DISTINCT merchant_id)` | 4 | 2 |

每个指标的 `changelog` 都至少有一条**真实的口径变更**（分母改了、补了排除项、
从均值改分位数），这是"口径统一"这件事在代码里的样子。
