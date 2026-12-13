-- =============================================================================
-- paymetric · 20 · DWD (detail / cleaned)
-- -----------------------------------------------------------------------------
-- DWD is the idempotency boundary of the whole warehouse.
--
--   1. VALIDATE  — reject rows that cannot be interpreted (negative amount,
--                  missing country, unknown currency). Rejects are preserved in
--                  dwd_payment_rejected with a reason, never silently dropped.
--   2. DEDUPE    — one row per attempt_id. At-least-once delivery means the
--                  gateway redelivers; row_number() over ingest_time desc picks
--                  the newest copy of the same business fact.
--   3. FLAG LATE — a row whose ingest lag exceeds the watermark is kept and
--                  flagged (is_late=1) instead of being dropped: the ADS layer
--                  needs to explain a retroactive correction, not hide it.
--
-- Re-running this file is safe: DWD is rebuilt from ODS, and ODS is immutable.
-- =============================================================================

CREATE TABLE IF NOT EXISTS dwd_payment_attempt (
    attempt_id    TEXT PRIMARY KEY,
    merchant_id   TEXT NOT NULL,
    country       TEXT NOT NULL,
    currency      TEXT NOT NULL,
    channel       TEXT NOT NULL,
    card_scheme   TEXT NOT NULL,
    amount        REAL NOT NULL,       -- local currency
    fx_rate       REAL NOT NULL,       -- local per USD
    amount_usd    REAL NOT NULL,
    amount_bucket TEXT NOT NULL,
    status        TEXT NOT NULL,
    fail_reason   TEXT,
    latency_ms    INTEGER NOT NULL,
    is_success    INTEGER NOT NULL,
    is_failed     INTEGER NOT NULL,
    is_pending    INTEGER NOT NULL,
    event_date    TEXT NOT NULL,
    event_hour    INTEGER NOT NULL,
    event_time    TEXT NOT NULL,
    ingest_time   TEXT NOT NULL,
    ingest_lag_min REAL NOT NULL,
    is_late       INTEGER NOT NULL DEFAULT 0,
    event_id      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dwd_payment_rejected (
    event_id     TEXT,
    attempt_id   TEXT,
    reason       TEXT NOT NULL,
    payload      TEXT
);

CREATE TABLE IF NOT EXISTS dwd_refund (
    refund_id       TEXT PRIMARY KEY,
    attempt_id      TEXT NOT NULL,
    refund_amount   REAL NOT NULL,
    refund_amount_usd REAL NOT NULL,
    currency        TEXT NOT NULL,
    refund_reason   TEXT,
    event_date      TEXT NOT NULL,
    event_time      TEXT NOT NULL,
    ingest_time     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dwd_chargeback (
    chargeback_id TEXT PRIMARY KEY,
    attempt_id    TEXT NOT NULL,
    amount        REAL NOT NULL,
    amount_usd    REAL NOT NULL,
    reason_code   TEXT,
    event_date    TEXT NOT NULL,
    event_time    TEXT NOT NULL,
    ingest_time   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dwd_recon_diff (
    recon_id       TEXT PRIMARY KEY,
    attempt_id     TEXT NOT NULL,
    channel_amount REAL NOT NULL,
    internal_amount REAL NOT NULL,
    diff_amount    REAL NOT NULL,
    diff_bps       REAL NOT NULL,      -- diff in basis points of internal amount
    settle_date    TEXT NOT NULL,
    ingest_time    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_dwd_pay_date   ON dwd_payment_attempt (event_date);
CREATE INDEX IF NOT EXISTS ix_dwd_pay_dims   ON dwd_payment_attempt (country, channel, card_scheme);
CREATE INDEX IF NOT EXISTS ix_dwd_refund_att ON dwd_refund (attempt_id);
CREATE INDEX IF NOT EXISTS ix_dwd_cb_att     ON dwd_chargeback (attempt_id);
CREATE INDEX IF NOT EXISTS ix_dwd_recon_att  ON dwd_recon_diff (attempt_id);

-- -----------------------------------------------------------------------------
-- 1. validation rejects
-- -----------------------------------------------------------------------------
DELETE FROM dwd_payment_rejected;

INSERT INTO dwd_payment_rejected (event_id, attempt_id, reason, payload)
SELECT
    event_id,
    attempt_id,
    CASE
        WHEN is_dirty = 1 AND dirty_reason IS NOT NULL THEN dirty_reason
        WHEN amount IS NULL OR amount <= 0            THEN 'negative_or_null_amount'
        WHEN country IS NULL OR TRIM(country) = ''    THEN 'missing_country'
        WHEN currency IS NULL OR currency NOT IN ('USD','EUR','JPY','SGD','BRL','INR','IDR','MXN')
                                                      THEN 'invalid_currency'
        WHEN fx_rate IS NULL OR fx_rate <= 0          THEN 'invalid_fx_rate'
        WHEN status NOT IN ('SUCCESS','FAILED','PENDING') THEN 'unknown_status'
        ELSE 'unspecified'
    END AS reason,
    event_id || '|' || COALESCE(attempt_id,'') || '|' || COALESCE(CAST(amount AS TEXT),'') || '|' || COALESCE(status,'')
FROM ods_payment_event
WHERE is_dirty = 1
   OR amount IS NULL OR amount <= 0
   OR country IS NULL OR TRIM(country) = ''
   OR currency IS NULL OR currency NOT IN ('USD','EUR','JPY','SGD','BRL','INR','IDR','MXN')
   OR fx_rate IS NULL OR fx_rate <= 0
   OR status NOT IN ('SUCCESS','FAILED','PENDING');

-- -----------------------------------------------------------------------------
-- 2. dedupe + type/enrichment
-- -----------------------------------------------------------------------------
INSERT OR REPLACE INTO dwd_payment_attempt
SELECT
    attempt_id,
    merchant_id,
    country,
    currency,
    channel,
    card_scheme,
    amount,
    fx_rate,
    ROUND(amount / fx_rate, 6)                                   AS amount_usd,
    CASE
        WHEN amount / fx_rate < 10    THEN '<10'
        WHEN amount / fx_rate < 50    THEN '10-50'
        WHEN amount / fx_rate < 200   THEN '50-200'
        WHEN amount / fx_rate < 1000  THEN '200-1000'
        ELSE '>=1000'
    END                                                          AS amount_bucket,
    status,
    fail_reason,
    latency_ms,
    CASE WHEN status = 'SUCCESS' THEN 1 ELSE 0 END               AS is_success,
    CASE WHEN status = 'FAILED'  THEN 1 ELSE 0 END               AS is_failed,
    CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END               AS is_pending,
    substr(event_time, 1, 10)                                    AS event_date,
    CAST(substr(event_time, 12, 2) AS INTEGER)                   AS event_hour,
    event_time,
    ingest_time,
    ROUND((julianday(ingest_time) - julianday(event_time)) * 1440.0, 2) AS ingest_lag_min,
    CASE
        WHEN (julianday(ingest_time) - julianday(event_time)) * 1440.0 > 120 THEN 1 ELSE 0
    END                                                          AS is_late,
    event_id
FROM (
    SELECT
        e.*,
        ROW_NUMBER() OVER (
            PARTITION BY e.attempt_id
            ORDER BY e.ingest_time DESC, e.event_id DESC
        ) AS rn
    FROM ods_payment_event e
    WHERE e.is_dirty = 0
      AND e.amount IS NOT NULL AND e.amount > 0
      AND e.country IS NOT NULL AND TRIM(e.country) <> ''
      AND e.currency IN ('USD','EUR','JPY','SGD','BRL','INR','IDR','MXN')
      AND e.fx_rate IS NOT NULL AND e.fx_rate > 0
      AND e.status IN ('SUCCESS','FAILED','PENDING')
) ranked
WHERE ranked.rn = 1;

-- -----------------------------------------------------------------------------
-- 3. refund / chargeback / recon detail (same dedupe discipline)
-- -----------------------------------------------------------------------------
INSERT OR REPLACE INTO dwd_refund
SELECT
    r.refund_id,
    r.attempt_id,
    r.refund_amount,
    ROUND(r.refund_amount / COALESCE(d.fx_rate, 1.0), 6) AS refund_amount_usd,
    COALESCE(r.currency, d.currency)                     AS currency,
    r.refund_reason,
    substr(r.event_time, 1, 10)                          AS event_date,
    r.event_time,
    r.ingest_time
FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY refund_id ORDER BY ingest_time DESC) AS rn
    FROM ods_refund
) r
LEFT JOIN dwd_payment_attempt d ON d.attempt_id = r.attempt_id
WHERE r.rn = 1;

INSERT OR REPLACE INTO dwd_chargeback
SELECT
    c.chargeback_id,
    c.attempt_id,
    c.amount,
    ROUND(c.amount / COALESCE(d.fx_rate, 1.0), 6) AS amount_usd,
    c.reason_code,
    substr(c.event_time, 1, 10)                   AS event_date,
    c.event_time,
    c.ingest_time
FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY chargeback_id ORDER BY ingest_time DESC) AS rn
    FROM ods_chargeback
) c
LEFT JOIN dwd_payment_attempt d ON d.attempt_id = c.attempt_id
WHERE c.rn = 1;

INSERT OR REPLACE INTO dwd_recon_diff
SELECT
    recon_id,
    attempt_id,
    channel_amount,
    internal_amount,
    ROUND(internal_amount - channel_amount, 4)                          AS diff_amount,
    ROUND(ABS(internal_amount - channel_amount) / NULLIF(internal_amount, 0) * 10000.0, 4) AS diff_bps,
    settle_date,
    ingest_time
FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY attempt_id, settle_date ORDER BY ingest_time DESC) AS rn
    FROM ods_recon
) x
WHERE rn = 1
  AND ABS(internal_amount - channel_amount) > 0.0001;  -- tolerance: <0.01 cent is rounding
