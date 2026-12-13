"""FastAPI application factory.

``Deps`` is a tiny service container attached to ``app.state`` so tests can build
an app over an in-memory warehouse with a two-line fixture, while production
resolves the same dependencies from the SQLite file. No global singletons at
import time — importing this module must not touch the database.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from fastapi import FastAPI

from ..config import Settings, get_settings
from ..db.session import Warehouse
from ..lineage.graph import LineageGraph, build_graph
from ..nl2sql.executor import NLQueryEngine, detect_anchor
from ..semantic.registry import MetricRegistry, load_registry
from .routes import build_router


@dataclass
class Deps:
    warehouse: Warehouse
    registry: MetricRegistry
    settings: Settings = field(default_factory=get_settings)
    _lineage: LineageGraph | None = None
    _engine: NLQueryEngine | None = None
    _anchor: date | None = None
    _kb: Any = None
    _kb_tried: bool = False

    # -- lazy singletons -------------------------------------------------
    def anchor(self) -> date:
        if self._anchor is None:
            self._anchor = detect_anchor(self.warehouse)
        return self._anchor

    def engine(self) -> NLQueryEngine:
        if self._engine is None:
            self._engine = NLQueryEngine(self.warehouse, self.registry, anchor=self.anchor())
        return self._engine

    def lineage(self) -> LineageGraph:
        if self._lineage is None:
            self._lineage = build_graph(metrics=self.registry.all())
        return self._lineage

    def kb_retriever(self):
        """Lazily built knowledge retriever (``None`` when the KB is empty)."""
        if self._kb is None and not self._kb_tried:
            self._kb_tried = True
            try:
                from ..knowledge.retriever import build_retriever
                from ..knowledge.store import KnowledgeStore

                if KnowledgeStore(self.warehouse).stats()["chunks"] > 0:
                    self._kb = build_retriever(
                        self.warehouse,
                        requested_backend=None,
                        top_k=self.settings.rag_top_k,
                    )
            except Exception:  # noqa: BLE001 - KB is optional
                self._kb = None
        return self._kb

    # -- registration ----------------------------------------------------
    def attach(self, app: FastAPI) -> None:
        app.state.deps = self

    @classmethod
    def current(cls) -> "Deps":
        app = _current_app()
        deps = getattr(app.state, "deps", None)
        if deps is None:  # pragma: no cover - defensive
            raise RuntimeError("Deps not attached to the running app")
        return deps


_APP: FastAPI | None = None


def _current_app() -> FastAPI:
    if _APP is None:  # pragma: no cover
        raise RuntimeError("no app instance")
    return _APP


def create_app(
    warehouse: Warehouse | None = None,
    registry: MetricRegistry | None = None,
    settings: Settings | None = None,
) -> FastAPI:
    global _APP
    st = settings or get_settings()
    wh = warehouse or Warehouse.from_file(st.sqlite_path, settings=st)
    reg = registry or load_registry(st.metrics_dir)
    deps = Deps(warehouse=wh, registry=reg, settings=st)

    app = FastAPI(
        title="paymetric",
        version="0.4.0",
        description="跨境支付实时数仓 · 指标语义层 · 自然语言取数",
    )
    deps.attach(app)
    app.include_router(build_router())
    _APP = app
    return app


def app_factory() -> FastAPI:  # pragma: no cover - uvicorn entry
    return create_app()


#: ``uvicorn paymetric.api.app:app``
app = None  # created lazily by ``uvicorn --factory paymetric.api.app:app_factory``
