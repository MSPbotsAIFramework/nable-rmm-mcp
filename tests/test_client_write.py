"""Changing calls are sent once, never redirected, and classified by outcome. Offline (MockTransport)."""
import json

import httpx
import pytest


from nable_rmm_mcp import api_client
from nable_rmm_mcp.api_client import NableClient, NableError

pytestmark = pytest.mark.asyncio

KEY = "SECRETKEY123"
OK = "<result status='OK'><itemid>7</itemid></result>"


def _client(monkeypatch, handler, *, follow=False):
    calls = []

    def wrapped(request):
        calls.append(request)
        return handler(request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapped), follow_redirects=follow)
    monkeypatch.setattr(api_client, "_write_client", http)
    monkeypatch.setattr(api_client, "_http_client", http)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(api_client.asyncio, "sleep", no_sleep)
    return NableClient(KEY, "https://rmm.example.test"), calls


async def _write(c):
    return await c.request("GET", "/api/add_client", params={"name": "x"}, side_effect=True)


def _env(e):
    return json.loads(e.to_envelope())["error"]


def _unknown(e):
    env = _env(e.value)
    assert "may already have been carried out; check first" in env["message"]
    assert env["retryable"] is False
    assert e.value.retryable is False
    assert KEY not in env["message"]


@pytest.mark.parametrize("status", [500, 502, 503, 504, 302, 301, 307, 408])
async def test_unknown_statuses_sent_once(monkeypatch, status):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(status, headers={"location": "http://evil.test/"}))
    with pytest.raises(NableError) as e:
        await _write(c)
    _unknown(e)
    assert len(calls) == 1


@pytest.mark.parametrize("body", ["", "   \n", "<html><b>oops</html>", "not xml at all", "{\"a\":1}"])
async def test_unknown_bodies(monkeypatch, body):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(200, text=body))
    with pytest.raises(NableError) as e:
        await _write(c)
    _unknown(e)
    assert len(calls) == 1


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.ConnectError("c"), httpx.RemoteProtocolError("p")])
async def test_unknown_network(monkeypatch, exc):
    def boom(request):
        raise exc

    c, calls = _client(monkeypatch, boom)
    with pytest.raises(NableError) as e:
        await _write(c)
    _unknown(e)
    assert len(calls) == 1


async def test_redirect_not_followed(monkeypatch):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(302, headers={"location": "https://other.test/?apikey=" + KEY}))
    with pytest.raises(NableError) as e:
        await _write(c)
    _unknown(e)
    assert len(calls) == 1


async def test_429_not_run_retryable(monkeypatch):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(429, headers={"Retry-After": "1"}))
    with pytest.raises(NableError) as e:
        await _write(c)
    env = _env(e.value)
    assert e.value.status_code == 429
    assert env["retryable"] is True and env["code"] == "rate_limited"
    assert "Not carried out" in env["message"]
    assert len(calls) == 1


async def test_4xx_vendor_reason(monkeypatch):
    c, _ = _client(monkeypatch, lambda r: httpx.Response(403, text="Forbidden for this key"))
    with pytest.raises(NableError) as e:
        await _write(c)
    env = _env(e.value)
    assert e.value.status_code == 403 and "Forbidden for this key" in env["message"]
    assert env["retryable"] is False and e.value.refused is True


async def test_embedded_error_is_refusal(monkeypatch):
    body = "<result><error><errorcode>5</errorcode><message>Client name already exists</message></error></result>"
    c, calls = _client(monkeypatch, lambda r: httpx.Response(200, text=body))
    with pytest.raises(NableError) as e:
        await _write(c)
    env = _env(e.value)
    assert "Client name already exists" in env["message"] and env["retryable"] is False
    assert "may already" not in env["message"]
    assert e.value.refused is True and e.value.write is True
    assert len(calls) == 1


async def test_success(monkeypatch):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(200, text=OK))
    out = await _write(c)
    assert out["itemid"] == "7"
    q = dict(calls[0].url.params)
    assert q["service"] == "add_client" and q["name"] == "x" and q["apikey"] == KEY


async def test_request_maps_path_and_drops_none(monkeypatch):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(200, text="<result status='OK'/>"))
    await c.request("GET", "/api/list_sites", params={"clientid": 3, "x": None})
    q = dict(calls[0].url.params)
    assert q["service"] == "list_sites" and "x" not in q


# reads keep their retry behaviour
async def test_read_retries_5xx_then_ok(monkeypatch):
    seq = [httpx.Response(503), httpx.Response(200, text="<result status='OK'><a>1</a></result>")]
    c, calls = _client(monkeypatch, lambda r: seq.pop(0))
    assert (await c.request("GET", "/api/list_clients"))["a"] == "1"
    assert len(calls) == 2


async def test_read_5xx_exhausted_is_retryable(monkeypatch):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(500))
    with pytest.raises(NableError) as e:
        await c.call("list_clients")
    assert len(calls) == 4
    assert _env(e.value)["retryable"] is True


async def test_read_embedded_error_unchanged(monkeypatch):
    body = "<result><error><errorcode>3</errorcode><message>Unknown client</message></error></result>"
    c, _ = _client(monkeypatch, lambda r: httpx.Response(200, text=body))
    with pytest.raises(NableError) as e:
        await c.call("list_sites", {"clientid": 1})
    assert _env(e.value)["code"] == "not_found"


async def test_old_create_tools_use_write_once(monkeypatch):
    from mcp.server.fastmcp import FastMCP

    from nable_rmm_mcp.tools import clients_sites

    c, calls = _client(monkeypatch, lambda r: httpx.Response(503, text="down"))
    mcp = FastMCP("t")
    clients_sites.register(mcp, lambda: c)
    out = json.loads(await mcp._tool_manager.get_tool("nable_rmm_create_client").fn(name="n"))
    assert out["error"]["retryable"] is False and "may already have been carried out; check first" in out["error"]["message"]
    out = json.loads(await mcp._tool_manager.get_tool("nable_rmm_create_site").fn(clientid=1, sitename="s"))
    assert out["error"]["retryable"] is False and "check first" in out["error"]["message"]
    assert len(calls) == 2

    c, _ = _client(monkeypatch, lambda r: httpx.Response(429))
    mcp = FastMCP("t")
    clients_sites.register(mcp, lambda: c)
    out = json.loads(await mcp._tool_manager.get_tool("nable_rmm_create_client").fn(name="n"))
    assert out["error"]["retryable"] is True and "Not carried out" in out["error"]["message"]


@pytest.mark.skipif(not __import__("nable_rmm_mcp.tools.generated_ops", fromlist=["OPS"]).OPS, reason="no ops")
async def test_generated_write_envelope_agrees(monkeypatch):
    from mcp.server.fastmcp import FastMCP

    from nable_rmm_mcp.tools import generated

    op = next(o for o in generated.OPS if o["cls"] in ("write", "high_risk"))
    c, calls = _client(monkeypatch, lambda r: httpx.Response(500, text="x"))
    mcp = FastMCP("t")
    generated.register(mcp, lambda: c, check_grant=lambda n: True)
    args = {p["py"]: 1 if p["type"] == "integer" else "v" for p in op["params"] if p["req"]}
    out = json.loads(await mcp._tool_manager.get_tool(op["name"]).fn(**args))
    assert out["error"]["retryable"] is False and "may already have been carried out" in out["error"]["message"]
    assert len(calls) == 1


@pytest.mark.parametrize("body", [
    "<result/>",
    "<result><foo>bar</foo></result>",
    "<html><body>Login</body></html>",
    "<result status='FAIL'/>",
    "<result status=''><x>1</x></result>",
])
async def test_200_without_ok_status_is_unknown(monkeypatch, body):
    c, calls = _client(monkeypatch, lambda r: httpx.Response(200, text=body))
    with pytest.raises(NableError) as e:
        await _write(c)
    _unknown(e)
    assert len(calls) == 1


async def test_200_with_ok_status_case_insensitive(monkeypatch):
    c, _ = _client(monkeypatch, lambda r: httpx.Response(200, text="<result status='ok'><itemid>7</itemid></result>"))
    assert (await _write(c))["itemid"] == "7"
