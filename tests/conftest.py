"""Shared fixtures.

The whole suite is offline: one in-memory SQLite warehouse is generated and built
once per session, and every test reads from it. Building takes a few hundred
milliseconds; regenerating per test would dominate runtime without adding coverage.
"""

from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from paymetric.config import Settings, get_settings  # noqa: E402
from paymetric.db.session import Warehouse  # noqa: E402
from paymetric.events import DefectConfig, build_dataset, load_dataset  # noqa: E402
from paymetric.events.defects import ChannelDrop  # noqa: E402
from paymetric.semantic.registry import load_registry  # noqa: E402

#: Anchor used for every deterministic assertion.
END_DATE = date(2026, 12, 11)


@pytest.fixture(scope="session", autouse=True)
def hermetic_llm_env():
    """Keep the whole suite offline.

    A developer's ``.env`` holds a live API key. Environment variables outrank the
    dotenv file in pydantic-settings, so forcing the variable to an empty string
    makes ``llm_enabled`` False for every test, and any test that wants an LLM must
    inject a fake client explicitly. Without this, the suite would silently spend
    money and be non-deterministic.
    """
    keys = ("PAYMETRIC_OPENAI_API_KEY", "OPENAI_API_KEY")
    previous = {k: os.environ.get(k) for k in keys}
    os.environ["PAYMETRIC_OPENAI_API_KEY"] = ""
    os.environ.pop("OPENAI_API_KEY", None)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
    for k, v in previous.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    get_settings.cache_clear()


def make_settings() -> Settings:
    return Settings(
        warehouse_dir=ROOT / "warehouse",
        metrics_dir=ROOT / "metrics",
        evals_path=ROOT / "evals" / "text2sql_cases.json",
        max_rows=500,
        openai_api_key=None,
    )


@pytest.fixture(scope="session")
def settings() -> Settings:
    return make_settings()


@pytest.fixture(scope="session")
def registry(settings: Settings):
    return load_registry(settings.metrics_dir)


@pytest.fixture(scope="session")
def dataset():
    """16,000 attempts over 8 days, with every defect enabled.

    Volume is deliberate: the injected BR/card drop has to survive single-day
    sampling noise for the attribution assertion to be a real falsification rather
    than a coin flip. 2,000 attempts/day puts ~135 in the BR/card cell, so a
    20-point injection is ~5x the binomial standard error.
    """
    defects = DefectConfig(
        channel_drop=ChannelDrop(
            country="BR",
            channel="card",
            start_date="2026-12-11",
            end_date="2026-12-11",
            drop_points=0.20,
        ),
        duplicate_rate=0.03,
        out_of_order_rate=0.30,
        dirty_rate=0.02,
        late_rate=0.05,
        seed=11,
    )
    ds, report = build_dataset(n_attempts=16000, days=8, seed=424242, defects=defects, end_date=END_DATE)
    return ds, report


@pytest.fixture(scope="session")
def warehouse(settings: Settings, dataset) -> Warehouse:
    ds, _ = dataset
    wh = Warehouse.in_memory(settings=settings)
    wh.build(reset=False)  # create empty shells from warehouse/*.sql
    load_dataset(wh, ds)
    wh.build(reset=False)  # populate marts
    yield wh
    wh.close()


@pytest.fixture(scope="session")
def anchor() -> date:
    return END_DATE


@pytest.fixture()
def clean_warehouse(settings: Settings) -> Warehouse:
    """Empty shell for tests that insert their own rows."""
    wh = Warehouse.in_memory(settings=settings)
    wh.build(reset=False)
    yield wh
    wh.close()
