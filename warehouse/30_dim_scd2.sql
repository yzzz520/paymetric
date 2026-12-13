-- =============================================================================
-- paymetric · 30 · DIM (star schema + SCD2)
-- -----------------------------------------------------------------------------
-- dim_merchant and dim_channel are Type-2: every attribute change opens a new
-- version and closes the previous one. Facts join them **as-of** their own
-- business date (see 50_ads.sql / v_sem_payment), never on is_current — a
-- backfilled refund from three weeks ago must be priced with the take rate that
-- was in force on that day, otherwise every historical revenue number silently
-- rewrites itself whenever sales renegotiates a fee.
--
-- The merge below is the incremental pattern, not a truncate-and-reload:
--   step 1  insert versions that do not exist yet (open-ended, is_current=1)
--   step 2  close any open version that has a successor snapshot
-- Running the file twice changes nothing (step 1 becomes a no-op, step 2 finds
-- no open row with a successor), which is what makes it safe to re-run.
-- =============================================================================

CREATE TABLE IF NOT EXISTS dim_merchant (
    merchant_sk  TEXT PRIMARY KEY,   -- surrogate: merchant_id @ valid_from
    merchant_id  TEXT NOT NULL,
    merchant_name TEXT,
    industry     TEXT,
    is_internal  INTEGER NOT NULL,
    take_rate    REAL NOT NULL,
    country      TEXT,
    valid_from   TEXT NOT NULL,
    valid_to     TEXT NOT NULL,      -- '9999-12-31' while current
    is_current   INTEGER NOT NULL,
    version      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dim_channel (
    channel_sk   TEXT PRIMARY KEY,
    channel      TEXT NOT NULL,
    channel_name TEXT,
    channel_type TEXT,
    cost_rate    REAL NOT NULL,
    settlement_lag_days INTEGER,
    valid_from   TEXT NOT NULL,
    valid_to     TEXT NOT NULL,
    is_current   INTEGER NOT NULL,
    version      INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS dim_country (
    country      TEXT PRIMARY KEY,
    country_name TEXT,
    region       TEXT,
    risk_level   TEXT,
    currency     TEXT
);

CREATE TABLE IF NOT EXISTS dim_fx_rate (
    rate_date    TEXT NOT NULL,
    currency     TEXT NOT NULL,
    fx_rate      REAL NOT NULL,      -- local units per USD, daily close
    prev_fx_rate REAL,
    dod_pct      REAL,               -- day-over-day change, %
    PRIMARY KEY (rate_date, currency)
);

CREATE TABLE IF NOT EXISTS dim_date (
    date_key    TEXT PRIMARY KEY,    -- YYYY-MM-DD
    year        INTEGER,
    month       INTEGER,
    day         INTEGER,
    iso_week    INTEGER,
    quarter     INTEGER,
    is_weekend  INTEGER,
    year_month  TEXT,
    month_label TEXT
);

CREATE INDEX IF NOT EXISTS ix_dim_merchant_asof ON dim_merchant (merchant_id, valid_from, valid_to);
CREATE INDEX IF NOT EXISTS ix_dim_channel_asof  ON dim_channel (channel, valid_from, valid_to);

-- -----------------------------------------------------------------------------
-- SCD2 · merchant
-- -----------------------------------------------------------------------------
INSERT INTO dim_merchant
    (merchant_sk, merchant_id, merchant_name, industry, is_internal,
     take_rate, country, valid_from, valid_to, is_current, version)
SELECT
    s.merchant_id || '@' || s.effective_date,
    s.merchant_id,
    s.merchant_name,
    s.industry,
    s.is_internal,
    COALESCE(s.take_rate, 0.0),
    s.country,
    s.effective_date,
    '9999-12-31',
    1,
    (SELECT COUNT(*) FROM seed_merchant s2
      WHERE s2.merchant_id = s.merchant_id AND s2.effective_date <= s.effective_date)
FROM seed_merchant s
WHERE NOT EXISTS (
    SELECT 1 FROM dim_merchant d
    WHERE d.merchant_id = s.merchant_id AND d.valid_from = s.effective_date
);

UPDATE dim_merchant
SET valid_to = (
        SELECT MIN(s2.effective_date) FROM seed_merchant s2
        WHERE s2.merchant_id = dim_merchant.merchant_id
          AND s2.effective_date > dim_merchant.valid_from
    ),
    is_current = 0
WHERE valid_to = '9999-12-31'
  AND EXISTS (
        SELECT 1 FROM seed_merchant s2
        WHERE s2.merchant_id = dim_merchant.merchant_id
          AND s2.effective_date > dim_merchant.valid_from
    );

-- -----------------------------------------------------------------------------
-- SCD2 · channel
-- -----------------------------------------------------------------------------
INSERT INTO dim_channel
    (channel_sk, channel, channel_name, channel_type, cost_rate,
     settlement_lag_days, valid_from, valid_to, is_current, version)
SELECT
    s.channel || '@' || s.effective_date,
    s.channel,
    s.channel_name,
    s.channel_type,
    COALESCE(s.cost_rate, 0.0),
    s.settlement_lag_days,
    s.effective_date,
    '9999-12-31',
    1,
    (SELECT COUNT(*) FROM seed_channel s2
      WHERE s2.channel = s.channel AND s2.effective_date <= s.effective_date)
FROM seed_channel s
WHERE NOT EXISTS (
    SELECT 1 FROM dim_channel d
    WHERE d.channel = s.channel AND d.valid_from = s.effective_date
);

UPDATE dim_channel
SET valid_to = (
        SELECT MIN(s2.effective_date) FROM seed_channel s2
        WHERE s2.channel = dim_channel.channel
          AND s2.effective_date > dim_channel.valid_from
    ),
    is_current = 0
WHERE valid_to = '9999-12-31'
  AND EXISTS (
        SELECT 1 FROM seed_channel s2
        WHERE s2.channel = dim_channel.channel
          AND s2.effective_date > dim_channel.valid_from
    );

-- -----------------------------------------------------------------------------
-- dim_country (Type-1: stable reference data)
-- -----------------------------------------------------------------------------
INSERT OR REPLACE INTO dim_country (country, country_name, region, risk_level, currency)
SELECT country, country_name, region, risk_level, currency FROM seed_country;

-- -----------------------------------------------------------------------------
-- dim_fx_rate: derived from the rates the events actually settled at, so the
-- rate table can never disagree with the fact table.
-- -----------------------------------------------------------------------------
DELETE FROM dim_fx_rate;

INSERT INTO dim_fx_rate (rate_date, currency, fx_rate, prev_fx_rate, dod_pct)
SELECT
    rate_date,
    currency,
    fx_rate,
    prev_fx_rate,
    CASE WHEN prev_fx_rate IS NULL OR prev_fx_rate = 0 THEN NULL
         ELSE ROUND((fx_rate - prev_fx_rate) / prev_fx_rate * 100.0, 4)
    END AS dod_pct
FROM (
    SELECT
        event_date AS rate_date,
        currency,
        ROUND(AVG(fx_rate), 6) AS fx_rate,
        LAG(ROUND(AVG(fx_rate), 6)) OVER (PARTITION BY currency ORDER BY event_date) AS prev_fx_rate
    FROM dwd_payment_attempt
    GROUP BY event_date, currency
) daily;

-- -----------------------------------------------------------------------------
-- dim_date: contiguous calendar over the fact range (no sparse gaps, so
-- window functions over dates never need a "+1 day" hack downstream).
-- -----------------------------------------------------------------------------
DELETE FROM dim_date;

INSERT INTO dim_date
    (date_key, year, month, day, iso_week, quarter, is_weekend, year_month, month_label)
WITH RECURSIVE series(d) AS (
    SELECT (SELECT MIN(event_date) FROM dwd_payment_attempt)
    UNION ALL
    SELECT date(d, '+1 day') FROM series
    WHERE d < (SELECT MAX(event_date) FROM dwd_payment_attempt)
)
SELECT
    d,
    CAST(strftime('%Y', d) AS INTEGER),
    CAST(strftime('%m', d) AS INTEGER),
    CAST(strftime('%d', d) AS INTEGER),
    CAST(strftime('%W', d) AS INTEGER),
    (CAST(strftime('%m', d) AS INTEGER) - 1) / 3 + 1,
    CASE WHEN strftime('%w', d) IN ('0','6') THEN 1 ELSE 0 END,
    strftime('%Y-%m', d),
    strftime('%Y-%m', d)
FROM series
WHERE d IS NOT NULL;

-- -----------------------------------------------------------------------------
-- audit
-- -----------------------------------------------------------------------------
INSERT OR REPLACE INTO etl_run_log (run_id, layer, row_count, elapsed_ms, note, logged_at)
VALUES (
    'dim_scd2', '30_dim_scd2',
    (SELECT COUNT(*) FROM dim_merchant) + (SELECT COUNT(*) FROM dim_channel),
    NULL,
    'merchant_versions=' || (SELECT COUNT(*) FROM dim_merchant)
      || ';channel_versions=' || (SELECT COUNT(*) FROM dim_channel)
      || ';fx_rows=' || (SELECT COUNT(*) FROM dim_fx_rate),
    datetime('now')
);
