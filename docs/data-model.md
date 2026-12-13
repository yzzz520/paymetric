# 数据模型

分四层：ODS（原始）→ DWD（明细清洗）→ DIM（维表，含 SCD2）→ DWS/ADS（汇总与应用）。
所有 DDL 在 `warehouse/*.sql`，SQLite 直接可跑；PostgreSQL / Doris 的类型与表模型差异见 §6。

## 1. 星型模型总览

```
                    dim_date ─┐
              dim_merchant ──┤
               (SCD2)        │
                dim_channel ─┼──▶  dwd_payment_attempt（事实，粒度 = 支付尝试）
                  (SCD2)     │        │
             dim_country ────┤        ├──▶ dws_pay_succ_1h（国家×渠道×卡种×金额段×小时）
              dim_fx_rate ───┘        ├──▶ dws_merchant_day（商户×日）
                                      └──▶ v_sem_payment（语义视图：事实 + as-of 维表 + 辅助标记）

  dwd_refund / dwd_chargeback / dwd_recon_diff  ──▶ 以 attempt_id 挂到事实上的辅助事实
```

- **事实粒度**：一行 = 一次支付尝试（`attempt_id`），不是一次订单，也不是一次扣款。
  重试会产生新的 attempt，因此成功率的分母天然等于"尝试数"，与网关侧口径一致。
- **维度**：国家、渠道、卡种、金额段、商户（SCD2）、时间。
- **退化维度**：`fail_reason`、`card_scheme` 直接放事实表，不单独建维（基数低、无属性）。

## 2. 分层与关键字段

### 2.1 ODS（`10_ods.sql`）

| 表 | 主键 | 说明 |
|---|---|---|
| `ods_payment_event` | `event_id` | 原始事件，**append-only 且无损**：脏数据也落库，用 `is_dirty` + `dirty_reason` 标记 |
| `ods_refund` | `refund_id` | 退款 |
| `ods_chargeback` | `chargeback_id` | 拒付（卡组织争议） |
| `ods_recon` | `recon_id` | 渠道结算文件行 |

ODS 只做三件事：落库、标记、建索引。**不做业务过滤**——事故复盘第一个问题是
"我们到底收到了什么"，不是"过滤后还剩什么"。

### 2.2 DWD（`20_dwd.sql`）

`dwd_payment_attempt`（`attempt_id` 主键）由三步产出：

1. **校验**：负/空金额、缺国家、非法币种、非法汇率、未知状态 → 写入
   `dwd_payment_rejected(reason, payload)` 并计数，不静默丢弃。
2. **去重**：`ROW_NUMBER() OVER (PARTITION BY attempt_id ORDER BY ingest_time DESC, event_id DESC)` 取 1。
   网关是 at-least-once，重复投递必须有唯一收敛点。
3. **标记迟到**：`ingest_lag_min > 120` → `is_late = 1`，**保留**行，交由上层决定是否计入。
   迟到不是错误，静默丢弃迟到数据才是错误（会让历史看板自己改数）。

派生字段：`amount_usd = amount / fx_rate`、`amount_bucket`（5 段）、`event_date`、`event_hour`、
`is_success / is_failed / is_pending` 三个 0/1 标记（避免上层反复写 `CASE WHEN`）。

### 2.3 DIM（`30_dim_scd2.sql`）

| 维表 | 类型 | 说明 |
|---|---|---|
| `dim_merchant` | **SCD2** | 商户名、行业、`is_internal`、`take_rate`（费率） |
| `dim_channel` | **SCD2** | 渠道名、类型、`cost_rate`（成本率）、结算滞后天数 |
| `dim_country` | SCD1 | 国家名、区域、风险等级、默认币种 |
| `dim_fx_rate` | 快照 | 每个 `(rate_date, currency)` 的实际成交汇率均值 + 日环比 |
| `dim_date` | 日历 | 覆盖事实表日期范围，**连续无缺口** |

**SCD2 机制**（增量、幂等，非 truncate-reload）：

```sql
-- step 1 插入不存在的版本（开放区间、is_current = 1）
INSERT INTO dim_merchant (... valid_from, valid_to, is_current, version)
SELECT ..., s.effective_date, '9999-12-31', 1,
       (SELECT COUNT(*) FROM seed_merchant s2
         WHERE s2.merchant_id = s.merchant_id AND s2.effective_date <= s.effective_date)
FROM seed_merchant s
WHERE NOT EXISTS (SELECT 1 FROM dim_merchant d
                   WHERE d.merchant_id = s.merchant_id AND d.valid_from = s.effective_date);

-- step 2 关闭已有后继快照的开放版本
UPDATE dim_merchant
SET valid_to = (SELECT MIN(s2.effective_date) FROM seed_merchant s2
                 WHERE s2.merchant_id = dim_merchant.merchant_id
                   AND s2.effective_date > dim_merchant.valid_from),
    is_current = 0
WHERE valid_to = '9999-12-31'
  AND EXISTS (SELECT 1 FROM seed_merchant s2
               WHERE s2.merchant_id = dim_merchant.merchant_id
                 AND s2.effective_date > dim_merchant.valid_from);
```

重跑两次结果不变（step 1 变 no-op，step 2 找不到可关的开放行），
`tests/test_warehouse_layers.py::test_scd2_merge_is_idempotent` 就是断言这一点。

**有效期是左闭右开** `[valid_from, valid_to)`，所以 as-of join 写成
`fact.event_date >= dim.valid_from AND fact.event_date < dim.valid_to`，
当前版本 `valid_to = '9999-12-31'` 自然命中。

### 2.4 DWS（`40_dws.sql`）

| 表 | 粒度 | 关键度量 |
|---|---|---|
| `dws_pay_succ_1h` | 日 × 小时 × 国家 × 渠道 × 卡种 × 金额段 | 成功/失败/挂起计数、USD 金额、成本、**p95 耗时**、活跃商户数、迟到计数 |
| `dws_merchant_day` | 日 × 商户 | 尝试数、成功数、USD 金额、净收入、退款数、拒付数 |

p95 用**组内秩**实现（SQLite 无 percentile 函数）：

```sql
ROW_NUMBER() OVER (PARTITION BY <grain> ORDER BY latency_ms) AS rn,
COUNT(*)     OVER (PARTITION BY <grain>)                     AS cnt
...
MIN(CASE WHEN rn * 100 >= 95 * cnt THEN latency_ms END)      -- 首个达到 95% 秩的值
```

`rn * 100 >= 95 * cnt` 用整数比较，避免浮点在边界上判错。
Doris 可换 `PERCENTILE_APPROX(latency_ms, 0.95)`，PostgreSQL 用 `percentile_cont`。

### 2.5 ADS（`50_ads.sql`）

- `ads_pay_success_rate`（日 × 国家 × 渠道）：成功率看板
- `ads_channel_cost`（日 × 渠道）：成本率看板
- `ads_recon_diff`（结算日 × 渠道）：对账差异看板
- `v_sem_payment`：**语义视图**，见 §3

ADS 是**看板缓存**，没有业务排除；`v_sem_payment` 是**指标唯一取数口**，带业务排除。
两者刻意不相等，`tests/test_warehouse_layers.py::test_metric_is_stricter_than_the_dashboard_mart`
就断言了这个差——这正是"财务口径 vs 看板口径"打架的根源，语义层把它显式化。

## 3. 语义视图 `v_sem_payment`

```sql
FROM dwd_payment_attempt d
LEFT JOIN dim_merchant m ON m.merchant_id = d.merchant_id
      AND d.event_date >= m.valid_from AND d.event_date < m.valid_to   -- as-of
LEFT JOIN dim_channel  ch ON ch.channel = d.channel
      AND d.event_date >= ch.valid_from AND d.event_date < ch.valid_to
LEFT JOIN dim_country  c  ON c.country = d.country
LEFT JOIN (SELECT attempt_id, COUNT(*) refund_cnt, SUM(refund_amount_usd) ... ) r
LEFT JOIN (SELECT DISTINCT attempt_id FROM dwd_chargeback) cb
LEFT JOIN (SELECT DISTINCT attempt_id FROM dwd_recon_diff) rc
```

设计要点：

1. **as-of join 而不是 `is_current`**：三周前的退款必须用当时的 `take_rate` 计价，
   否则商务一改费率，历史收入全部被重写。
2. **辅助事实折叠成 0/1 标记**（`has_refund`、`is_chargeback`、`has_recon_diff`），
   指标 YAML 里就不需要写 join，度量保持一行表达式。
3. `COALESCE` 兜底：维表缺失时 `is_internal = 0`、`cost_rate = 0`，**不丢行**——
   宁可金额偏低也要让事实行出现在结果里，否则缺维会静默抬高成功率。

## 4. 幂等键设计

| 层 | 幂等键 | 冲突解决 |
|---|---|---|
| ODS | `event_id` | 天然唯一（同 event_id 重投覆盖） |
| DWD | `attempt_id` | `ORDER BY ingest_time DESC, event_id DESC` 取最新 |
| DIM | `(业务键, valid_from)` | 版本已存在则跳过；有后继则关闭 |
| DWS/ADS | 全粒度主键 | `INSERT OR REPLACE`，重算即覆盖 |
| Spark 入湖 | `attempt_id` | `MERGE ... WHEN MATCHED AND s.ingest_time > t.ingest_time` |

`attempt_id` 而不是 `event_id` 做主键的原因：网关重投会换 `event_id`，若用 `event_id`
做业务主键，每次重投都变成一条新业务记录，成功率分子分母同时虚高。

## 5. 对账差异的容差

`dwd_recon_diff` 只在 `ABS(internal_amount - channel_amount) > 0.0001` 时落行：
小于 0.01 分的差异是舍入，不是差异。容差写在 SQL 里而不是靠人肉过滤，
`tests/test_warehouse_layers.py::test_recon_diff_only_keeps_real_differences` 覆盖。

## 6. 方言差异（SQLite → PostgreSQL → Doris）

| 能力 | SQLite（本地/CI） | PostgreSQL | Doris |
|---|---|---|---|
| 字符串类型 | `TEXT` | `TEXT` | `VARCHAR(n)` / `STRING` |
| 金额 | `REAL`（本题只用它算比值） | `NUMERIC(18,4)` | `DECIMAL(18,4)` |
| 布尔标记 | `INTEGER 0/1` | `SMALLINT` / `BOOLEAN` | `TINYINT` |
| 日期截断 | `strftime('%Y-%m', d)` | `to_char(date_trunc('month', d::date),'YYYY-MM')` | `date_trunc(d,'month')` |
| 百分位 | 组内秩（本仓实现） | `percentile_cont(0.95)` | `PERCENTILE_APPROX(x,0.95)` |
| 建表模型 | 普通表 + 索引 | 普通表 + 索引 | 明细 `DUPLICATE KEY`、DWD `UNIQUE KEY(attempt_id)`、DIM `UNIQUE KEY`（整行替换） |
| 分区 | 无（数据量小） | 按 `event_date` 原生分区 | `PARTITION BY RANGE(event_date)` + 动态分区 |

编译器的方言差异集中在一个函数（`semantic/compiler.py::bucket_expr`），
所以换成 PG/Doris 时只改这一处，DSL 与指标定义不用动。

## 7. 本仓实测行数（20,000 次尝试，14 天）

| 表/视图 | 行数 |
|---|---|
| `ods_payment_event` | 20,600 |
| `dwd_payment_attempt` | 19,612 |
| `dwd_refund` / `dwd_chargeback` / `dwd_recon_diff` | 493 / 33 / 243 |
| `dim_merchant` / `dim_channel` / `dim_country` | 14 / 4 / 8 |
| `dim_fx_rate` / `dim_date` | 112 / 14 |
| `dws_pay_succ_1h` / `dws_merchant_day` | 13,730 / 168 |
| `ads_pay_success_rate` / `ads_channel_cost` / `ads_recon_diff` | 336 / 42 / 47 |
| `v_sem_payment` | 19,612 |

复核：`20,600(ODS) − 588(重复) − 400(脏数据) = 19,612(DWD)`，与 `docs/benchmark.md` 一致。
