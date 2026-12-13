-- =============================================================================
-- paymetric · 00 · schema bootstrap
-- -----------------------------------------------------------------------------
-- Portable across SQLite (local dev / CI) and PostgreSQL (compose).
-- Doris variant notes: TEXT -> VARCHAR(n)/STRING, REAL -> DECIMAL(18,4),
-- INTEGER flags -> TINYINT, and every table becomes DUPLICATE KEY or
-- UNIQUE KEY(attempt_id) depending on layer. See docs/data-model.md.
--
-- This file only creates the *landing* and *seed* tables. Business layers are
-- created by their own numbered files so a partial rebuild is possible.
-- =============================================================================

PRAGMA foreign_keys = ON;

-- -----------------------------------------------------------------------------
-- seed_*: the upstream dimension source (MDM extract). Kept as append-only
-- snapshots keyed by effective_date so 30_dim_scd2.sql can own the history
-- logic instead of Python.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS seed_merchant (
    snapshot_id    TEXT PRIMARY KEY,
    merchant_id    TEXT NOT NULL,
    merchant_name  TEXT,
    industry       TEXT,
    is_internal    INTEGER NOT NULL DEFAULT 0,
    take_rate      REAL,
    country        TEXT,
    effective_date TEXT NOT NULL           -- business-effective, YYYY-MM-DD
);

CREATE TABLE IF NOT EXISTS seed_channel (
    snapshot_id        TEXT PRIMARY KEY,
    channel            TEXT NOT NULL,
    channel_name       TEXT,
    channel_type       TEXT,
    cost_rate          REAL,
    settlement_lag_days INTEGER,
    effective_date     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seed_country (
    country      TEXT PRIMARY KEY,
    country_name TEXT,
    region       TEXT,
    risk_level   TEXT,
    currency     TEXT
);

-- -----------------------------------------------------------------------------
-- Pipeline audit. Every layer run appends one row: this is what makes
-- "scan how much / how long" questions answerable from inside the warehouse.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS etl_run_log (
    run_id      TEXT PRIMARY KEY,
    layer       TEXT NOT NULL,
    row_count   INTEGER,
    elapsed_ms  REAL,
    note        TEXT,
    logged_at   TEXT NOT NULL
);
