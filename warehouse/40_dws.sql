-- =============================================================================
-- paymetric · 40 · DWS (data warehouse summary / 轻度汇总)
-- -----------------------------------------------------------------------------
-- dws_pay_succ_1h is the workhorse wide table: country x channel x card_scheme
-- x amount_bucket x hour. Every dashboard drill-down in the ADS layer is a
-- roll-up of this table, so it carries both the counters and the distribution
-- statistics that cannot be recovered after aggregation (p95 latency).
--
-- p95 without a percentile function: rank each latency inside its own group and
-- take the first row whose rank reaches 95% of the group size. Integer
-- arithmetic (rn*100 >= 95*cnt) avoids float rounding at the boundary. On Doris
-- this collapses to PERCENTILE_APPROX(latency_ms, 0.95); on PostgreSQL,
-- percentile_cont. Kept explicit here so the logic is portable and reviewable.
-- =============================================================================

CREATE TABLE IF NOT EXISTS dws_pay_succ_1h (
    event_date     TEXT NOT NULL,
    event_hour     INTEGER NOT NULL,
    country        TEXT NOT NULL,
    channel        TEXT NOT NULL,
    card_scheme    TEXT NOT NULL,
    amount_bucket  TEXT NOT NULL,
    total_cnt      INTEGER NOT NULL,
    success_cnt    INTEGER NOT NULL,
    failed_cnt     INTEGER NOT NULL,
    pending_cnt    INTEGER NOT NULL,
    late_cnt       INTEGER NOT NULL,
    amount_usd_sum REAL NOT NULL,
    cost_usd_sum   REAL NOT NULL,
    latency_p95_ms INTEGER,
    latency_avg_ms REAL,
    merchant_cnt   INTEGER NOT NULL,
    PRIMARY KEY (event_date, event_hour, country, channel, card_scheme, amount_bucket)
);

CREATE TABLE IF NOT EXISTS dws_merchant_day (
    event_date          TEXT NOT NULL,
    merchant_id         TEXT NOT NULL,
    merchant_name       TEXT,
    industry            TEXT,
    is_internal         INTEGER NOT NULL,
    total_cnt           INTEGER NOT NULL,
    success_cnt         INTEGER NOT NULL,
    amount_usd_sum      REAL NOT NULL,
    net_revenue_usd_sum REAL NOT NULL,
    refund_cnt          INTEGER NOT NULL,
    chargeback_cnt      INTEGER NOT NULL,
    PRIMARY KEY (event_date, merchant_id)
);

CREATE INDEX IF NOT EXISTS ix_dws_grain ON dws_pay_succ_1h (event_date, country, channel);

INSERT OR REPLACE INTO dws_pay_succ_1h
WITH ranked AS (
    SELECT
        d.event_date,
        d.event_hour,
        d.country,
        d.channel,
        d.card_scheme,
        d.amount_bucket,
        d.latency_ms,
        d.is_success,
        d.is_failed,
        d.is_pending,
        d.is_late,
        d.amount_usd,
        d.merchant_id,
        COALESCE(ch.cost_rate, 0.0) AS cost_rate,
        ROW_NUMBER() OVER (
            PARTITION BY d.event_date, d.event_hour, d.country, d.channel,
                         d.card_scheme, d.amount_bucket
            ORDER BY d.latency_ms
        ) AS rn,
        COUNT(*) OVER (
            PARTITION BY d.event_date, d.event_hour, d.country, d.channel,
                         d.card_scheme, d.amount_bucket
        ) AS cnt
    FROM dwd_payment_attempt d
    LEFT JOIN dim_channel ch
           ON ch.channel = d.channel
          AND d.event_date >= ch.valid_from
          AND d.event_date <  ch.valid_to      -- SCD2 as-of join, not is_current
)
SELECT
    event_date,
    event_hour,
    country,
    channel,
    card_scheme,
    amount_bucket,
    COUNT(*)                                        AS total_cnt,
    SUM(is_success)                                 AS success_cnt,
    SUM(is_failed)                                  AS failed_cnt,
    SUM(is_pending)                                 AS pending_cnt,
    SUM(is_late)                                    AS late_cnt,
    ROUND(SUM(amount_usd), 4)                       AS amount_usd_sum,
    ROUND(SUM(amount_usd * cost_rate), 6)           AS cost_usd_sum,
    MIN(CASE WHEN rn * 100 >= 95 * cnt THEN latency_ms END) AS latency_p95_ms,
    ROUND(AVG(latency_ms), 2)                       AS latency_avg_ms,
    COUNT(DISTINCT merchant_id)                     AS merchant_cnt
FROM ranked
GROUP BY event_date, event_hour, country, channel, card_scheme, amount_bucket;

INSERT OR REPLACE INTO dws_merchant_day
SELECT
    d.event_date,
    d.merchant_id,
    m.merchant_name,
    m.industry,
    COALESCE(m.is_internal, 0)                                  AS is_internal,
    COUNT(*)                                                    AS total_cnt,
    SUM(d.is_success)                                           AS success_cnt,
    ROUND(SUM(d.amount_usd), 4)                                 AS amount_usd_sum,
    ROUND(SUM(d.amount_usd * COALESCE(m.take_rate, 0.0)), 6)     AS net_revenue_usd_sum,
    (SELECT COUNT(*) FROM dwd_refund r
      WHERE r.attempt_id IN (SELECT attempt_id FROM dwd_payment_attempt dd
                              WHERE dd.merchant_id = d.merchant_id AND dd.event_date = d.event_date))
                                                                AS refund_cnt,
    (SELECT COUNT(*) FROM dwd_chargeback c
      WHERE c.attempt_id IN (SELECT attempt_id FROM dwd_payment_attempt dd
                              WHERE dd.merchant_id = d.merchant_id AND dd.event_date = d.event_date))
                                                                AS chargeback_cnt
FROM dwd_payment_attempt d
LEFT JOIN dim_merchant m
       ON m.merchant_id = d.merchant_id
      AND d.event_date >= m.valid_from
      AND d.event_date <  m.valid_to
GROUP BY d.event_date, d.merchant_id, m.merchant_name, m.industry, m.is_internal;

INSERT OR REPLACE INTO etl_run_log (run_id, layer, row_count, elapsed_ms, note, logged_at)
VALUES (
    'dws', '40_dws',
    (SELECT COUNT(*) FROM dws_pay_succ_1h) + (SELECT COUNT(*) FROM dws_merchant_day),
    NULL,
    'grain_rows=' || (SELECT COUNT(*) FROM dws_pay_succ_1h)
      || ';merchant_day_rows=' || (SELECT COUNT(*) FROM dws_merchant_day),
    datetime('now')
);
