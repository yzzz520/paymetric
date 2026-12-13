-- =============================================================================
-- paymetric · 50 · ADS (application data service) + 语义视图
-- -----------------------------------------------------------------------------
-- Two consumers live here on purpose:
--
--   ads_*        — pre-aggregated dashboard tables (Doris materialised views in
--                  production; here plain tables rebuilt per batch).
--   v_sem_payment — the *semantic* source view. Every metric definition in
--                  metrics/*.yaml compiles against this one view, which is why
--                  the same question asked through the dashboard and through
--                  NL-to-SQL cannot drift apart.
--
-- v_sem_payment carries the SCD2 as-of joins and the refund/chargeback/recon
-- flags, so a metric YAML never has to embed a join. Metrics stay one-liners;
-- the joins stay in one reviewable place.
-- =============================================================================

CREATE TABLE IF NOT EXISTS ads_pay_success_rate (
    event_date    TEXT NOT NULL,
    country       TEXT NOT NULL,
    channel       TEXT NOT NULL,
    total_cnt     INTEGER NOT NULL,
    success_cnt   INTEGER NOT NULL,
    success_rate  REAL NOT NULL,
    amount_usd_sum REAL NOT NULL,
    PRIMARY KEY (event_date, country, channel)
);

CREATE TABLE IF NOT EXISTS ads_channel_cost (
    event_date   TEXT NOT NULL,
    channel      TEXT NOT NULL,
    txn_cnt      INTEGER NOT NULL,
    amount_usd   REAL NOT NULL,
    cost_usd     REAL NOT NULL,
    cost_rate    REAL NOT NULL,
    PRIMARY KEY (event_date, channel)
);

CREATE TABLE IF NOT EXISTS ads_recon_diff (
    settle_date   TEXT NOT NULL,
    channel       TEXT NOT NULL,
    recon_cnt     INTEGER NOT NULL,
    diff_cnt      INTEGER NOT NULL,
    diff_rate     REAL NOT NULL,
    diff_amount_usd REAL NOT NULL,
    PRIMARY KEY (settle_date, channel)
);

INSERT OR REPLACE INTO ads_pay_success_rate
SELECT
    event_date,
    country,
    channel,
    SUM(total_cnt)                                             AS total_cnt,
    SUM(success_cnt)                                           AS success_cnt,
    ROUND(CAST(SUM(success_cnt) AS REAL) / NULLIF(SUM(total_cnt), 0), 6) AS success_rate,
    ROUND(SUM(amount_usd_sum), 4)                              AS amount_usd_sum
FROM dws_pay_succ_1h
GROUP BY event_date, country, channel;

INSERT OR REPLACE INTO ads_channel_cost
SELECT
    event_date,
    channel,
    SUM(total_cnt)                                             AS txn_cnt,
    ROUND(SUM(amount_usd_sum), 4)                              AS amount_usd,
    ROUND(SUM(cost_usd_sum), 6)                                AS cost_usd,
    ROUND(SUM(cost_usd_sum) / NULLIF(SUM(amount_usd_sum), 0), 6) AS cost_rate
FROM dws_pay_succ_1h
GROUP BY event_date, channel;

INSERT OR REPLACE INTO ads_recon_diff
SELECT
    r.settle_date,
    COALESCE(d.channel, 'unknown')                             AS channel,
    COUNT(*)                                                   AS recon_cnt,
    SUM(CASE WHEN ABS(r.diff_amount) > 0.0001 THEN 1 ELSE 0 END) AS diff_cnt,
    ROUND(CAST(SUM(CASE WHEN ABS(r.diff_amount) > 0.0001 THEN 1 ELSE 0 END) AS REAL)
          / NULLIF(COUNT(*), 0), 6)                            AS diff_rate,
    ROUND(SUM(ABS(r.diff_amount)), 4)                          AS diff_amount_usd
FROM dwd_recon_diff r
LEFT JOIN dwd_payment_attempt d ON d.attempt_id = r.attempt_id
GROUP BY r.settle_date, COALESCE(d.channel, 'unknown');

-- -----------------------------------------------------------------------------
-- Semantic source view
-- -----------------------------------------------------------------------------
DROP VIEW IF EXISTS v_sem_payment;

CREATE VIEW v_sem_payment AS
SELECT
    d.attempt_id,
    d.merchant_id,
    COALESCE(m.merchant_name, 'unknown')                     AS merchant_name,
    COALESCE(m.industry, 'unknown')                          AS industry,
    COALESCE(m.is_internal, 0)                               AS is_internal,
    COALESCE(m.take_rate, 0.0)                               AS take_rate,
    d.country,
    COALESCE(c.country_name, d.country)                      AS country_name,
    COALESCE(c.region, 'unknown')                            AS region,
    COALESCE(c.risk_level, 'unknown')                        AS risk_level,
    d.currency,
    d.channel,
    COALESCE(ch.channel_name, d.channel)                     AS channel_name,
    COALESCE(ch.channel_type, 'unknown')                     AS channel_type,
    COALESCE(ch.cost_rate, 0.0)                              AS channel_cost_rate,
    d.card_scheme,
    d.amount,
    d.fx_rate,
    d.amount_usd,
    d.amount_bucket,
    ROUND(d.amount_usd * COALESCE(ch.cost_rate, 0.0), 6)     AS cost_usd,
    ROUND(d.amount_usd * COALESCE(m.take_rate, 0.0), 6)      AS net_revenue_usd,
    d.status,
    d.fail_reason,
    d.latency_ms,
    d.event_date,
    d.event_hour,
    d.event_time,
    d.is_success,
    d.is_failed,
    d.is_pending,
    d.is_late,
    CASE WHEN r.attempt_id IS NULL THEN 0 ELSE 1 END         AS has_refund,
    COALESCE(r.refund_cnt, 0)                                AS refund_cnt,
    COALESCE(r.refund_amount_usd, 0.0)                       AS refund_amount_usd,
    CASE WHEN cb.attempt_id IS NULL THEN 0 ELSE 1 END        AS is_chargeback,
    CASE WHEN rc.attempt_id IS NULL THEN 0 ELSE 1 END        AS has_recon_diff
FROM dwd_payment_attempt d
LEFT JOIN dim_merchant m
       ON m.merchant_id = d.merchant_id
      AND d.event_date >= m.valid_from
      AND d.event_date <  m.valid_to
LEFT JOIN dim_channel ch
       ON ch.channel = d.channel
      AND d.event_date >= ch.valid_from
      AND d.event_date <  ch.valid_to
LEFT JOIN dim_country c
       ON c.country = d.country
LEFT JOIN (
    SELECT attempt_id, COUNT(*) AS refund_cnt, SUM(refund_amount_usd) AS refund_amount_usd
    FROM dwd_refund GROUP BY attempt_id
) r ON r.attempt_id = d.attempt_id
LEFT JOIN (
    SELECT DISTINCT attempt_id FROM dwd_chargeback
) cb ON cb.attempt_id = d.attempt_id
LEFT JOIN (
    SELECT DISTINCT attempt_id FROM dwd_recon_diff
) rc ON rc.attempt_id = d.attempt_id;

INSERT OR REPLACE INTO etl_run_log (run_id, layer, row_count, elapsed_ms, note, logged_at)
VALUES (
    'ads', '50_ads',
    (SELECT COUNT(*) FROM ads_pay_success_rate)
      + (SELECT COUNT(*) FROM ads_channel_cost)
      + (SELECT COUNT(*) FROM ads_recon_diff),
    NULL,
    'semantic_view_rows=' || (SELECT COUNT(*) FROM v_sem_payment),
    datetime('now')
);
