"""SQLAlchemy Core definitions for the write path.

The *model* layer (``warehouse/*.sql``) owns DDL: column types deliberately stay
portable across SQLite / PostgreSQL / Doris. These Table objects exist for the
ingest path (bulk insert of generated events and dimension seeds) and for the
query validator's table whitelist, so app code never hand-writes INSERT text.
"""

from __future__ import annotations

from sqlalchemy import (
    Column,
    Float,
    Integer,
    MetaData,
    Table,
    Text,
)

metadata = MetaData()

# --------------------------------------------------------------------------
# ODS: raw landing tables. Everything is TEXT/REAL/INTEGER so the identical
# DDL runs on SQLite (local dev) and PostgreSQL (compose). Doris uses
# DUPLICATE KEY + VARCHAR/DECIMAL; see docs/data-model.md for the mapping.
# --------------------------------------------------------------------------

ods_payment_event = Table(
    "ods_payment_event",
    metadata,
    Column("event_id", Text, primary_key=True),
    Column("attempt_id", Text, nullable=False),
    Column("merchant_id", Text),
    Column("country", Text),
    Column("currency", Text),
    Column("channel", Text),
    Column("card_scheme", Text),
    Column("amount", Float),
    Column("fx_rate", Float),
    Column("status", Text),
    Column("fail_reason", Text),
    Column("latency_ms", Integer),
    Column("event_time", Text),
    Column("ingest_time", Text),
    Column("is_dirty", Integer, nullable=False, server_default="0"),
    Column("dirty_reason", Text),
)

ods_refund = Table(
    "ods_refund",
    metadata,
    Column("refund_id", Text, primary_key=True),
    Column("attempt_id", Text, nullable=False),
    Column("refund_amount", Float),
    Column("currency", Text),
    Column("refund_reason", Text),
    Column("event_time", Text),
    Column("ingest_time", Text),
)

ods_chargeback = Table(
    "ods_chargeback",
    metadata,
    Column("chargeback_id", Text, primary_key=True),
    Column("attempt_id", Text, nullable=False),
    Column("amount", Float),
    Column("reason_code", Text),
    Column("event_time", Text),
    Column("ingest_time", Text),
)

ods_recon = Table(
    "ods_recon",
    metadata,
    Column("recon_id", Text, primary_key=True),
    Column("attempt_id", Text, nullable=False),
    Column("channel_amount", Float),
    Column("internal_amount", Float),
    Column("settle_date", Text),
    Column("ingest_time", Text),
)

# --------------------------------------------------------------------------
# Dimension seeds. The SCD2 transformation itself lives in SQL
# (warehouse/30_dim_scd2.sql); Python only supplies the source snapshots.
# --------------------------------------------------------------------------

seed_merchant = Table(
    "seed_merchant",
    metadata,
    Column("snapshot_id", Text, primary_key=True),
    Column("merchant_id", Text, nullable=False),
    Column("merchant_name", Text),
    Column("industry", Text),
    Column("is_internal", Integer),
    Column("take_rate", Float),
    Column("country", Text),
    Column("effective_date", Text, nullable=False),
)

seed_channel = Table(
    "seed_channel",
    metadata,
    Column("snapshot_id", Text, primary_key=True),
    Column("channel", Text, nullable=False),
    Column("channel_name", Text),
    Column("channel_type", Text),
    Column("cost_rate", Float),
    Column("settlement_lag_days", Integer),
    Column("effective_date", Text, nullable=False),
)

seed_country = Table(
    "seed_country",
    metadata,
    Column("country", Text, primary_key=True),
    Column("country_name", Text),
    Column("region", Text),
    Column("risk_level", Text),
    Column("currency", Text),
)

# --------------------------------------------------------------------------
# Knowledge base (RAG). Mirror of warehouse/60_kb.sql, used by the ingest path.
# --------------------------------------------------------------------------

kb_document = Table(
    "kb_document",
    metadata,
    Column("id", Text, primary_key=True),
    Column("path", Text, nullable=False, unique=True),
    Column("title", Text),
    Column("content_hash", Text, nullable=False),
    Column("mtime", Text),
    Column("tags", Text),
    Column("n_chunks", Integer, nullable=False, server_default="0"),
    Column("ingested_at", Text, nullable=False),
)

kb_chunk = Table(
    "kb_chunk",
    metadata,
    Column("id", Text, primary_key=True),
    Column("document_id", Text, nullable=False),
    Column("path", Text, nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("heading_path", Text, nullable=False),
    Column("text", Text, nullable=False),
    Column("n_chars", Integer, nullable=False),
    Column("embedding", Text),
    Column("dim", Integer),
    Column("backend", Text),
    Column("model", Text),
)

ALL_TABLES = {
    t.name: t
    for t in (
        ods_payment_event,
        ods_refund,
        ods_chargeback,
        ods_recon,
        seed_merchant,
        seed_channel,
        seed_country,
        kb_document,
        kb_chunk,
    )
}
