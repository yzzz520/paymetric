-- =============================================================================
-- paymetric · 10 · ODS (operational data store / raw landing)
-- -----------------------------------------------------------------------------
-- Contract: ODS is append-only and *lossless*. Nothing is dropped here, not
-- even the dirty rows — they land with is_dirty=1 and a reason, because a
-- payment engineer's first question during an incident is "what did we actually
-- receive", not "what survived our filters".
--
-- In production these tables are the sink of the Kafka -> Iceberg stream:
--   topic payment.attempt.v1 -> ods_payment_event
--   topic payment.refund.v1  -> ods_refund
--   topic risk.chargeback.v1 -> ods_chargeback
--   settlement file drop     -> ods_recon
-- =============================================================================

CREATE TABLE IF NOT EXISTS ods_payment_event (
    event_id      TEXT PRIMARY KEY,
    attempt_id    TEXT NOT NULL,
    merchant_id   TEXT,
    country       TEXT,
    currency      TEXT,
    channel       TEXT,
    card_scheme   TEXT,
    amount        REAL,             -- local currency minor-unit-normalised
    fx_rate       REAL,             -- local units per 1 USD at authorisation time
    status        TEXT,             -- SUCCESS | FAILED | PENDING
    fail_reason   TEXT,
    latency_ms    INTEGER,
    event_time    TEXT NOT NULL,    -- business time, YYYY-MM-DD HH:MM:SS
    ingest_time   TEXT NOT NULL,    -- broker append time
    is_dirty      INTEGER NOT NULL DEFAULT 0,
    dirty_reason  TEXT
);

CREATE TABLE IF NOT EXISTS ods_refund (
    refund_id     TEXT PRIMARY KEY,
    attempt_id    TEXT NOT NULL,
    refund_amount REAL,
    currency      TEXT,
    refund_reason TEXT,
    event_time    TEXT NOT NULL,
    ingest_time   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ods_chargeback (
    chargeback_id TEXT PRIMARY KEY,
    attempt_id    TEXT NOT NULL,
    amount        REAL,
    reason_code   TEXT,
    event_time    TEXT NOT NULL,
    ingest_time   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ods_recon (
    recon_id        TEXT PRIMARY KEY,
    attempt_id      TEXT NOT NULL,
    channel_amount  REAL,           -- what the acquirer says settled
    internal_amount REAL,           -- what our ledger says
    settle_date     TEXT,           -- YYYY-MM-DD
    ingest_time     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_ods_payment_event_time ON ods_payment_event (event_time);
CREATE INDEX IF NOT EXISTS ix_ods_payment_attempt   ON ods_payment_event (attempt_id);
CREATE INDEX IF NOT EXISTS ix_ods_refund_attempt    ON ods_refund (attempt_id);
CREATE INDEX IF NOT EXISTS ix_ods_chargeback_attempt ON ods_chargeback (attempt_id);
CREATE INDEX IF NOT EXISTS ix_ods_recon_attempt     ON ods_recon (attempt_id);
