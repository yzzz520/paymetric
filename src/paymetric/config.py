"""Runtime configuration. Every path resolves from the repository root so the
package works from an editable install, a wheel, or a bare ``PYTHONPATH=src``.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="PAYMETRIC_", env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    # --- storage -------------------------------------------------------
    sqlite_path: Path = Field(default=PROJECT_ROOT / "data" / "paymetric.db")
    warehouse_dir: Path = Field(default=PROJECT_ROOT / "warehouse")
    metrics_dir: Path = Field(default=PROJECT_ROOT / "metrics")
    evals_path: Path = Field(default=PROJECT_ROOT / "evals" / "text2sql_cases.json")
    kb_dir: Path = Field(default=PROJECT_ROOT / "knowledge" / "corpus")
    kb_cases_path: Path = Field(default=PROJECT_ROOT / "evals" / "kb_cases.json")

    # --- knowledge base / RAG ------------------------------------------
    #: ollama | openai_compat | sparse | auto (probe in that order)
    embed_backend: str = "auto"
    embed_model: str = "nomic-embed-text"
    embed_base_url: str = "https://api.openai.com/v1"
    embed_api_key: str | None = None
    ollama_base_url: str = "http://127.0.0.1:11434"
    #: retrieval method for the pipeline. Measured on evals/kb_cases.json:
    #: sparse recall@5 = 100% vs dense 53% vs hybrid 84% on this Chinese corpus,
    #: so sparse is the default; see docs/knowledge-base.md and benchmark §6.
    rag_method: str = "sparse"
    #: kb = retrieve then corroborate; static = control arm (alias table only)
    vocab_source: str = "kb"
    rag_top_k: int = 3
    rag_context_chars: int = 1200

    # --- query safety --------------------------------------------------
    max_rows: int = 1000
    max_retries: int = 1

    # --- LLM (optional; absent key -> deterministic mock planner) ------
    openai_api_key: str | None = None
    openai_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_s: float = 20.0

    @property
    def llm_enabled(self) -> bool:
        return bool(self.openai_api_key or os.getenv("OPENAI_API_KEY"))

    @property
    def effective_api_key(self) -> str | None:
        return self.openai_api_key or os.getenv("OPENAI_API_KEY")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


#: Physical tables and views a generated query may touch. The validator rejects
#: anything outside this set, which is what makes "越权表" cases fail closed
#: instead of silently executing against whatever the model hallucinated.
GUARDED_TABLES: tuple[str, ...] = (
    "ods_payment_event",
    "ods_refund",
    "ods_chargeback",
    "ods_recon",
    "dwd_payment_attempt",
    "dwd_refund",
    "dwd_chargeback",
    "dwd_recon_diff",
    "dim_merchant",
    "dim_channel",
    "dim_country",
    "dim_fx_rate",
    "dim_date",
    "dws_pay_succ_1h",
    "dws_merchant_day",
    "ads_pay_success_rate",
    "ads_channel_cost",
    "ads_recon_diff",
    "v_sem_payment",
    "seed_merchant",
    "seed_channel",
    "seed_country",
)

#: Tables the NL layer is allowed to read. Internal staging tables are excluded
#: so a prompt-injected question cannot enumerate seeds.
QUERYABLE_TABLES: tuple[str, ...] = tuple(
    t for t in GUARDED_TABLES if not t.startswith("seed_")
)

#: DDL/DML keywords rejected anywhere in a generated statement.
FORBIDDEN_KEYWORDS: tuple[str, ...] = (
    "insert", "update", "delete", "drop", "create", "alter", "truncate",
    "attach", "detach", "pragma", "vacuum", "replace", "grant", "revoke",
    "copy", "merge", "call", "exec", "execute",
)
