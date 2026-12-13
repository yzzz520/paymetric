-- =============================================================================
-- paymetric · 60 · knowledge base (RAG)
-- -----------------------------------------------------------------------------
-- The knowledge base is a searchable half of the warehouse: business documents
-- (glossaries, metric definitions, market notes, runbooks) chunked by heading and
-- embedded, so the NL layer can ground a question in prose the schema cannot
-- express.
--
-- Storage is deliberately boring: chunks + a JSON embedding column, searched with
-- numpy cosine. At a few hundred chunks this is microseconds and has no
-- operational surface. The pgvector branch is documented (docs/knowledge-base.md)
-- but not needed at this size — see design-decision D14 for the threshold at which
-- that changes.
-- =============================================================================

CREATE TABLE IF NOT EXISTS kb_document (
    id            TEXT PRIMARY KEY,      -- sha256(path) prefix, stable across re-ingest
    path          TEXT NOT NULL UNIQUE,  -- relative to knowledge/corpus
    title         TEXT,
    content_hash  TEXT NOT NULL,         -- sha256 of the raw bytes
    mtime         TEXT,
    tags          TEXT,                  -- comma separated, derived from filename
    n_chunks      INTEGER NOT NULL DEFAULT 0,
    ingested_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS kb_chunk (
    id            TEXT PRIMARY KEY,      -- sha256(document_id + ordinal + text)
    document_id   TEXT NOT NULL,
    path          TEXT NOT NULL,         -- denormalised for cheap filtering
    ordinal       INTEGER NOT NULL,      -- position within the document
    heading_path  TEXT NOT NULL,         -- "H1 > H2 > H3"
    text          TEXT NOT NULL,
    n_chars       INTEGER NOT NULL,
    embedding     TEXT,                  -- JSON array of floats (NULL when sparse)
    dim           INTEGER,
    backend       TEXT,                  -- ollama | openai_compat | sparse
    model         TEXT
);

CREATE TABLE IF NOT EXISTS kb_retrieval_log (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    query         TEXT NOT NULL,
    method        TEXT,                  -- sparse | dense | hybrid
    backend       TEXT,
    k             INTEGER,
    topk_ids      TEXT,                  -- JSON array of chunk ids
    scores        TEXT,                  -- JSON array of floats
    latency_ms    REAL,
    created_at    TEXT NOT NULL
);

-- sparse index term statistics are recomputed from chunks at query time (the
-- corpus is small); these tables only carry the metadata needed for reporting
CREATE TABLE IF NOT EXISTS kb_meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE INDEX IF NOT EXISTS ix_kb_chunk_doc ON kb_chunk (document_id);
CREATE INDEX IF NOT EXISTS ix_kb_chunk_path ON kb_chunk (path);
