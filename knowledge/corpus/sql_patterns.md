# 典型查询模式（SQL Patterns）

本文件是取数时的"招式库"。所有示例都基于语义视图 `v_sem_payment`，
时间窗用命名参数 `:p_start` / `:p_end`（YYYY-MM-DD 字符串）。

## 单指标单值

```sql
SELECT CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL)
       / NULLIF(COUNT(*), 0) AS value
FROM v_sem_payment
WHERE event_date BETWEEN :p_start AND :p_end
  AND NOT (is_internal = 1);
```

注意 `NULLIF`：零流量切片返回 NULL 而不是 0。0% 成功率和"没有流量"是两件事。

## 多维下钻

```sql
SELECT country, channel, COUNT(*) AS n,
       CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL)
       / NULLIF(COUNT(*), 0) AS value
FROM v_sem_payment
WHERE event_date BETWEEN :p_start AND :p_end AND NOT (is_internal = 1)
GROUP BY country, channel
ORDER BY value ASC
LIMIT 50;
```

下钻顺序建议：`country` → `channel` → `card_scheme` → `amount_bucket`。
先粗后细，避免一上来按商户拆导致样本过碎（每格 < 30 笔时成功率没有统计意义）。

## 同环比（period over period）

```sql
WITH cur AS (
  SELECT country, CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL)
         / NULLIF(COUNT(*), 0) AS value
  FROM v_sem_payment WHERE event_date BETWEEN :p_start AND :p_end
    AND NOT (is_internal = 1) GROUP BY country
), prev AS (
  SELECT country, CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL)
         / NULLIF(COUNT(*), 0) AS value
  FROM v_sem_payment WHERE event_date BETWEEN :p_prev_start AND :p_prev_end
    AND NOT (is_internal = 1) GROUP BY country
)
SELECT cur.country, cur.value, prev.value AS prev_value,
       cur.value - prev.value AS delta,
       CASE WHEN prev.value IS NULL OR prev.value = 0 THEN NULL
            ELSE (cur.value - prev.value) / prev.value END AS delta_pct
FROM cur LEFT JOIN prev ON cur.country = prev.country;
```

上一周期 = **等长、紧接在前面**的窗口。`LEFT JOIN` 保留"当期有、基期无"的组合，
`delta` 为 NULL 表示基期无数据，不是"没有变化"。

## 分位数（P95 耗时）

SQLite 没有 `percentile_cont`，用组内秩实现：

```sql
SELECT channel,
       MIN(CASE WHEN rn * 100 >= 95 * cnt THEN latency_ms END) AS p95
FROM (
  SELECT channel, latency_ms,
         ROW_NUMBER() OVER (PARTITION BY channel ORDER BY latency_ms) AS rn,
         COUNT(*)     OVER (PARTITION BY channel)                     AS cnt
  FROM v_sem_payment
  WHERE event_date BETWEEN :p_start AND :p_end
    AND NOT (latency_ms IS NULL) AND NOT (latency_ms <= 0)
) t
GROUP BY channel;
```

`rn * 100 >= 95 * cnt` 是整数比较，避免浮点在边界判错。
PostgreSQL 可直接写 `percentile_cont(0.95) WITHIN GROUP (ORDER BY latency_ms)`。

## Top-N 贡献

找出对整体成功率拉低最多的 5 个维度组合：

```sql
WITH base AS (
  SELECT country, channel, COUNT(*) AS den,
         SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS num
  FROM v_sem_payment WHERE event_date BETWEEN :p_start AND :p_end
    AND NOT (is_internal = 1) GROUP BY country, channel
), tot AS (SELECT SUM(den) AS D, SUM(num) AS N FROM base)
SELECT country, channel, den,
       CAST(num AS REAL) / NULLIF(den, 0) AS rate,
       -- 对整体成功率的绝对贡献（负值 = 拉低）
       (CAST(num AS REAL) / (SELECT D FROM tot))
       - (CAST((SELECT N FROM tot) AS REAL) / (SELECT D FROM tot))
       * (CAST(den AS REAL) / (SELECT D FROM tot)) AS contribution_pt
FROM base ORDER BY contribution_pt ASC LIMIT 5;
```

## 明细查询（drill-through）

汇总数字异常后，下一步永远是看具体交易：

```sql
SELECT attempt_id, event_date, country, channel, card_scheme, amount_usd,
       status, fail_reason, latency_ms, merchant_id
FROM v_sem_payment
WHERE event_date BETWEEN :p_start AND :p_end
  AND status = 'FAILED'
ORDER BY event_time DESC, attempt_id DESC
LIMIT 50;
```

`ORDER BY` 必须带 `attempt_id` 作为 tie-break：同一秒内可能有多笔，
只按 `event_time` 排序会导致两次查询返回不同的"前 50 笔"。

## 失败原因分布

```sql
SELECT fail_reason, COUNT(*) AS n,
       ROUND(100.0 * COUNT(*) / SUM(COUNT(*)) OVER (), 2) AS pct
FROM v_sem_payment
WHERE event_date BETWEEN :p_start AND :p_end
  AND status = 'FAILED' AND NOT (is_internal = 1)
GROUP BY fail_reason
ORDER BY n DESC;
```

对比两个日期的分布差异，是区分"渠道故障"与"我们自己的问题"最快的方法。

## 金额段分布

```sql
SELECT amount_bucket, COUNT(*) AS n,
       CAST(SUM(CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END) AS REAL)
       / NULLIF(COUNT(*), 0) AS rate
FROM v_sem_payment
WHERE event_date BETWEEN :p_start AND :p_end AND NOT (is_internal = 1)
GROUP BY amount_bucket
ORDER BY CASE amount_bucket
           WHEN '<10' THEN 1 WHEN '10-50' THEN 2 WHEN '50-200' THEN 3
           WHEN '200-1000' THEN 4 ELSE 5 END;
```

`amount_bucket` 是文本列，排序必须显式指定顺序，否则会按字典序排成
`<10, 10-50, 200-1000, 50-200, >=1000`——这是最常见的报表低级错误。
