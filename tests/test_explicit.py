"""Generated tools ship switched off: listed and run only for requests that carry the explicit header. Offline."""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from nable_rmm_mcp import __main__ as entry
from nable_rmm_mcp.__main__ import _build_http_app
from nable_rmm_mcp.config import Settings
from nable_rmm_mcp.server import create_mcp_server
from nable_rmm_mcp.tools import explicit
from nable_rmm_mcp.tools.generated_ops import EXCLUDED, OPS

OPEN = {explicit.HEADER: "1"}
CREDS = {"X-Nable-Api-Token": "key-test", "X-Nable-Server": "https://rmm.example.test"}
OK_XML = "<result status='OK'><items/></result>"
OLD = {
    "nable_rmm_get_clients", "nable_rmm_get_sites", "nable_rmm_create_client", "nable_rmm_create_site",
    "nable_rmm_get_devices_at_client", "nable_rmm_get_servers", "nable_rmm_get_workstations",
    "nable_rmm_get_agentless_assets", "nable_rmm_get_device_monitoring_details",
    "nable_rmm_get_failing_checks", "nable_rmm_get_checks", "nable_rmm_get_check_config",
    "nable_rmm_get_outages", "nable_rmm_get_drive_space_history", "nable_rmm_get_patch_list",
    "nable_rmm_get_performance_history",
}


def _result(response):
    if response.headers["content-type"].startswith("text/event-stream"):
        data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
        return json.loads(data[-1])["result"]
    return response.json()["result"]


def _tools(result):
    return {t["name"]: t for t in result["tools"]}


def _rpc_factory(monkeypatch, **server_kw):
    sent = []

    async def send(client, request, **kw):
        sent.append(request)
        return httpx.Response(200, text=OK_XML, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    settings = Settings()
    client = TestClient(_build_http_app(create_mcp_server(settings, **server_kw), settings))
    client.__enter__()

    def call(method, params=None, headers=None):
        r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
            headers={"Accept": "application/json, text/event-stream", **CREDS, **(headers or {})},
        )
        assert r.status_code == 200, r.text
        return _result(r)

    call.sent = sent
    call.close = lambda: client.__exit__(None, None, None)
    return call


@pytest.fixture
def rpc(monkeypatch):
    call = _rpc_factory(monkeypatch, check_grant=explicit.opened)
    yield call
    call.close()


@pytest.fixture
def before(monkeypatch):
    call = _rpc_factory(monkeypatch)
    yield _tools(call("tools/list"))
    call.close()


def _args(op):
    vals = {"string": "v1", "integer": 7, "number": 1.5, "boolean": True}
    return {
        p["py"]: ([vals.get(p["item"], "v1")] if p["type"] == "array" else p["enum"][0] if p.get("enum") else vals.get(p["type"], "v1"))
        for p in op["params"] if p["req"]
    }


def test_old_tools_untouched_without_header(rpc, before):
    plain = _tools(rpc("tools/list"))
    assert plain == before
    assert set(plain) == OLD


def test_listed_only_with_the_header(rpc):
    plain = _tools(rpc("tools/list"))
    opened = _tools(rpc("tools/list", headers=OPEN))
    new = set(opened) - set(plain)
    assert new == {o["name"] for o in OPS} - OLD - set(EXCLUDED)
    if OPS:
        assert new
    assert all(opened[n]["_meta"][explicit.MARK] is True for n in new)
    assert {n: opened[n] for n in plain} == plain


@pytest.mark.skipif(not OPS, reason="no ops tables yet")
def test_a_new_tool_is_refused_without_the_header(rpc):
    op = next(o for o in OPS if o["cls"] == "read" and o["name"] not in OLD)
    refused = rpc("tools/call", {"name": op["name"], "arguments": _args(op)})
    assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
    assert not rpc.sent


@pytest.mark.skipif(not OPS, reason="no ops tables yet")
def test_a_new_tool_runs_with_the_header(rpc):
    op = next(o for o in OPS if o["cls"] == "read" and o["name"] not in OLD)
    result = rpc("tools/call", {"name": op["name"], "arguments": _args(op)}, OPEN)
    assert not result.get("isError"), result
    assert len(rpc.sent) == 1
    assert f"service={op['path'].rsplit('/', 1)[-1]}" in str(rpc.sent[0].url)


@pytest.mark.parametrize("cls", ["read", "restricted_read", "write", "high_risk"])
def test_every_class_is_gated_by_the_header(rpc, cls):
    names = [o["name"] for o in OPS if o["cls"] == cls and o["name"] not in OLD]
    if not names:
        pytest.skip(f"no {cls} operations")
    assert not set(names) & set(_tools(rpc("tools/list")))
    for name in names:
        refused = rpc("tools/call", {"name": name, "arguments": {}})
        assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]
    assert not rpc.sent


def test_production_entry_passes_the_gate(monkeypatch):
    seen = {}

    def fake(settings, check_grant=None):
        seen["check_grant"] = check_grant
        return object()

    monkeypatch.setattr(entry, "create_mcp_server", fake)
    monkeypatch.setattr(entry, "_build_http_app", lambda mcp, settings: object())
    monkeypatch.setattr("uvicorn.run", lambda *a, **k: None)
    entry.main()
    assert seen["check_grant"] is explicit.opened
