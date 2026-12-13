"""FastAPI surface via TestClient."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from paymetric.api.app import create_app


@pytest.fixture(scope="module")
def client(warehouse, registry, settings):
    app = create_app(warehouse=warehouse, registry=registry, settings=settings)
    with TestClient(app) as c:
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["metrics"] == 8
    assert body["llm_enabled"] is False


def test_list_metrics_returns_catalog_with_changelog(client):
    r = client.get("/metrics")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 8
    assert body["issues"] == []
    pay = next(m for m in body["metrics"] if m["metric"] == "pay_success_rate")
    assert pay["version"] == 3
    assert len(pay["changelog"]) == 3
    assert "country" in pay["grain"]


def test_query_endpoint_runs_the_pipeline(client):
    r = client.post("/query", json={"question": "最近7天各渠道的成功率"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["row_count"] >= 1
    assert body["columns"][0].lower() == "channel"
    assert "SELECT" in body["sql"].upper()
    assert body["plan"]["intent"] == "drilldown"


def test_query_endpoint_rejects_unknown_metric(client):
    r = client.post("/query", json={"question": "毛利率是多少"})
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "rejected"
    assert body["sql"] is None


def test_metric_query_endpoint_executes_directly(client):
    r = client.post(
        "/metrics/query",
        json={
            "metric": "refund_rate",
            "dims": ["channel"],
            "start": "2026-12-05",
            "end": "2026-12-11",
            "compare": False,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["metric"] == "refund_rate"
    assert body["rows"]
    assert body["columns"][0] == "channel"


def test_metric_query_unknown_metric_is_404(client):
    r = client.post("/metrics/query", json={"metric": "nope"})
    assert r.status_code == 404


def test_lineage_endpoint(client):
    r = client.get("/lineage/dws_pay_succ_1h")
    assert r.status_code == 200
    body = r.json()
    assert "dwd_payment_attempt" in body["upstream"]
    assert "ads_pay_success_rate" in body["downstream"]
    # metrics hang off v_sem_payment, not off the dashboard mart
    assert body["affected_metrics"] == []
    dwd = client.get("/lineage/dwd_payment_attempt").json()
    assert "pay_success_rate" in dwd["affected_metrics"]


def test_lineage_endpoint_404_for_unknown_node(client):
    assert client.get("/lineage/no_such_table").status_code == 404


def test_attribution_endpoint(client):
    r = client.get("/insight/attribution", params={"metric": "pay_success_rate", "date": "2026-12-11"})
    assert r.status_code == 200
    body = r.json()
    assert body["metric"] == "pay_success_rate"
    assert body["additivity_error"] < 1e-9
    assert body["contributions"]
    assert body["insight"]


def test_attribution_rejects_bad_date(client):
    r = client.get("/insight/attribution", params={"metric": "pay_success_rate", "date": "not-a-date"})
    assert r.status_code == 400


def test_evals_endpoint_runs_both_paths(client):
    r = client.post("/evals/run", params={"limit": 8})
    assert r.status_code == 200
    body = r.json()
    assert body["semantic"]["total"] == 8
    assert "baseline" in body
    assert body["markdown"].startswith("| 路径 |")


def test_openapi_schema_is_generated(client):
    r = client.get("/openapi.json")
    assert r.status_code == 200
    paths = r.json()["paths"]
    for path in ("/metrics", "/query", "/lineage/{table}", "/insight/attribution", "/evals/run"):
        assert path in paths
