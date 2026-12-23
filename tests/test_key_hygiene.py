"""The api key (in the URL query) never reaches logs, exception texts or envelopes."""
import logging

import httpx
import pytest


from nable_rmm_mcp import api_client
from nable_rmm_mcp.api_client import NableClient, NableError, scrub

KEY = "TOPSECRETKEY+/=9"


def _setup(monkeypatch, handler):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(api_client, "_write_client", http)
    monkeypatch.setattr(api_client, "_http_client", http)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(api_client.asyncio, "sleep", no_sleep)
    return NableClient(KEY, "https://rmm.example.test")


def _assert_clean(err: NableError):
    for text in (str(err), err.message, err.to_envelope(), repr(err)):
        assert KEY not in text and "TOPSECRETKEY" not in text
    assert err.__cause__ is None


def test_scrub():
    assert KEY not in scrub(f"GET https://x/api/?apikey={KEY}&service=a")
    assert "apikey=***" in scrub("https://x/?service=a&apikey=abc&x=1")


@pytest.mark.asyncio
@pytest.mark.parametrize("side_effect", [False, True])
@pytest.mark.parametrize("kind", ["network", "echo4xx", "echo5xx", "badxml"])
async def test_errors_never_carry_key(monkeypatch, side_effect, kind):
    def handler(request):
        url = str(request.url)
        if kind == "network":
            raise httpx.ConnectError(f"failed {url}", request=request)
        if kind == "echo4xx":
            return httpx.Response(400, text=f"bad request {url}")
        if kind == "echo5xx":
            return httpx.Response(500, text=f"boom {url}")
        return httpx.Response(200, text=f"<oops {url}")

    c = _setup(monkeypatch, handler)
    with pytest.raises(NableError) as e:
        await c.call("list_clients", side_effect=side_effect)
    _assert_clean(e.value)


@pytest.mark.asyncio
async def test_embedded_error_echoing_key(monkeypatch):
    body = f"<result><error><message>bad apikey={KEY} given</message></error></result>"
    c = _setup(monkeypatch, lambda r: httpx.Response(200, text=body))
    for se in (False, True):
        with pytest.raises(NableError) as e:
            await c.call("x", side_effect=se)
        _assert_clean(e.value)


@pytest.mark.asyncio
async def test_httpx_log_lines_redacted(monkeypatch, caplog):
    c = _setup(monkeypatch, lambda r: httpx.Response(200, text="<result status='OK'/>"))
    caplog.set_level(logging.DEBUG)
    logging.getLogger("httpx").setLevel(logging.INFO)  # as an operator might
    await c.call("list_clients")
    logging.getLogger("httpx").info("HTTP Request: GET https://h/api/?apikey=%s&service=a", KEY)
    assert KEY not in caplog.text


def test_key_echoed_in_vendor_error_is_masked():
    import httpx
    from nable_rmm_mcp.api_client import NableClient, NableError
    import asyncio
    key = "SeCrEtKeY-9f8e7d"
    body = f"<result status='FAIL'><error><errorcode>5</errorcode><message>bad {key} here</message></error></result>"
    import nable_rmm_mcp.api_client as ac
    for side in (False, True):
        async def run():
            transport = httpx.MockTransport(lambda r: httpx.Response(200, text=body))
            c = NableClient(key, "https://x.test")
            ac._http_client = httpx.AsyncClient(transport=transport)
            ac._write_client = httpx.AsyncClient(transport=transport, follow_redirects=False)
            return await c.call("list_clients", side_effect=side)
        try:
            asyncio.run(run())
        except NableError as e:
            assert key not in e.to_envelope() and key not in str(e)
        else:
            raise AssertionError("expected error")
