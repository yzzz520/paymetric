"""MCP server: real subprocess, real JSON-RPC over stdio.

A unit test that calls ``handle()`` directly would not prove the transport works.
This test starts the server as a child process, writes newline-delimited JSON-RPC
requests into its stdin and asserts on what comes back — the same thing an MCP
client does.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

SERVER_BOOT = """
import sys
sys.path.insert(0, {src!r})
from datetime import date
from paymetric.db.session import Warehouse
from paymetric.events import build_dataset, load_dataset
from paymetric.mcp.server import PaymetricMCP
from paymetric.semantic import load_registry

wh = Warehouse.in_memory()
wh.build(reset=False)
ds, _ = build_dataset(n_attempts=400, days=4, seed=1234, defects=None, end_date=date(2026, 12, 11))
load_dataset(wh, ds)
wh.build(reset=False)
PaymetricMCP(wh, load_registry()).serve()
"""


@pytest.fixture(scope="module")
def mcp_session():
    boot = SERVER_BOOT.format(src=str(REPO / "src"))
    # Pin the child's stdio encoding: on Windows the default console code page
    # would emit GBK bytes and the parent would fail to decode them, making the
    # test depend on the ambient shell instead of on the server.
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"}
    proc = subprocess.Popen(
        [sys.executable, "-c", boot],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(REPO),
    )
    try:
        yield proc
    finally:
        proc.stdin.close()  # type: ignore[union-attr]
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()


def _rpc(proc, payload: dict) -> dict:
    proc.stdin.write(json.dumps(payload) + "\n")
    proc.stdin.flush()
    line = proc.stdout.readline()
    assert line, "server closed the stream"
    return json.loads(line)


def test_initialize_returns_capabilities(mcp_session):
    resp = _rpc(mcp_session, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert resp["id"] == 1
    assert resp["result"]["protocolVersion"]
    assert resp["result"]["serverInfo"]["name"] == "paymetric"
    assert "tools" in resp["result"]["capabilities"]


def test_notifications_produce_no_response(mcp_session):
    # send the notification, then a ping; only the ping may answer
    mcp_session.stdin.write(
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
    )
    mcp_session.stdin.flush()
    resp = _rpc(mcp_session, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
    assert resp["id"] == 2


def test_tools_list_exposes_all_tools(mcp_session):
    resp = _rpc(mcp_session, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    names = {t["name"] for t in resp["result"]["tools"]}
    assert names == {"query_metric", "drilldown", "get_lineage", "search_knowledge"}
    for tool in resp["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"


def test_query_metric_returns_rows_and_sql(mcp_session):
    resp = _rpc(
        mcp_session,
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {
                "name": "query_metric",
                "arguments": {
                    "name": "pay_success_rate",
                    "dims": ["country"],
                    "time_range": {"start": "2026-12-05", "end": "2026-12-11"},
                },
            },
        },
    )
    assert resp["result"]["isError"] is False
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["metric"] == "pay_success_rate"
    assert payload["row_count"] >= 2
    assert payload["columns"][0] == "country"


def test_drilldown_applies_filters(mcp_session):
    resp = _rpc(
        mcp_session,
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "drilldown",
                "arguments": {
                    "metric": "pay_success_rate",
                    "dim": "channel",
                    "filters": ["channel = 'card'"],
                    "time_range": {"start": "2026-12-05", "end": "2026-12-11"},
                },
            },
        },
    )
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["row_count"] == 1
    assert payload["rows"][0][0] == "card"


def test_get_lineage_returns_upstream_and_columns(mcp_session):
    resp = _rpc(
        mcp_session,
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "get_lineage", "arguments": {"node": "v_sem_payment"}},
        },
    )
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["table"] == "v_sem_payment"
    assert "dwd_payment_attempt" in payload["upstream"]
    assert payload["affected_metrics"]


def test_unknown_tool_is_a_protocol_error_not_a_crash(mcp_session):
    resp = _rpc(
        mcp_session,
        {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "nope"}},
    )
    assert resp["error"]["code"] == -32602


def test_tool_level_error_is_reported_as_content(mcp_session):
    resp = _rpc(
        mcp_session,
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "query_metric", "arguments": {"name": "does_not_exist"}},
        },
    )
    assert resp["result"]["isError"] is True
    assert "does_not_exist" in resp["result"]["content"][0]["text"]


def test_unknown_method_returns_minus_32601(mcp_session):
    resp = _rpc(mcp_session, {"jsonrpc": "2.0", "id": 9, "method": "resources/list"})
    assert resp["error"]["code"] == -32601
