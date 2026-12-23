"""JWT sign-in: clear errors, one attempt, nothing leaked, nothing shared."""

import json

import httpx
import pytest
from starlette.testclient import TestClient

from ringcentral_mcp import api_client
from ringcentral_mcp.__main__ import _build_http_app
from ringcentral_mcp.config import Settings
from ringcentral_mcp.server import (
    CLIENT_ID_HEADER,
    CLIENT_SECRET_HEADER,
    JWT_HEADER,
    _gateway_creds_var,
    create_mcp_server,
)

CREDS = ("cid-111", "csecret-222", "jwt-333")


async def _tool(monkeypatch, handler):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(api_client, "_http_client", http)
    ctx = _gateway_creds_var.set(CREDS)
    try:
        out = await create_mcp_server(Settings()).call_tool("ringcentral_get_account_info", {})
    finally:
        _gateway_creds_var.reset(ctx)
    return json.loads((out[0] if isinstance(out, tuple) else out)[0].text)


@pytest.mark.asyncio
async def test_jwt_is_exchanged_then_used_as_bearer(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "issued"})
        return httpx.Response(200, json={"id": 1})

    assert await _tool(monkeypatch, handler) == {"id": 1}
    assert b"assertion=jwt-333" in seen[0].content
    assert seen[1].headers["Authorization"] == "Bearer issued"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,error,code,hint",
    [
        (401, "invalid_client", "unauthorized", "Client ID or Client Secret"),
        (400, "invalid_grant", "unauthorized", "JWT credential"),
        (400, "unauthorized_client", "unauthorized", "JWT auth flow"),
        (400, "other", "unauthorized", "HTTP 400"),
        (429, None, "rate_limited", "Wait 60 seconds"),
        (503, None, "upstream_error", "HTTP 503"),
        (200, None, "upstream_error", "unexpected"),
    ],
)
async def test_login_failures(monkeypatch, status, error, code, hint):
    calls = []

    def handler(request):
        calls.append(request)
        body = {"error": error, "error_description": " ".join(CREDS)}
        return httpx.Response(status, json=body)

    result = await _tool(monkeypatch, handler)
    assert result["error"]["code"] == code and hint in result["error"]["message"]
    assert len(calls) == 1
    assert not any(c in json.dumps(result) for c in CREDS)


@pytest.mark.asyncio
async def test_login_network_error_is_sent_once(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        raise httpx.ReadTimeout("jwt-333", request=request)

    result = await _tool(monkeypatch, handler)
    assert result["error"]["code"] == "upstream_error" and len(calls) == 1
    assert "jwt-333" not in json.dumps(result)


@pytest.mark.asyncio
async def test_shared_client_keeps_no_cookies(monkeypatch):
    monkeypatch.setattr(api_client, "_http_client", None)
    client = api_client._get_http_client()
    seen = []

    def handler(request):
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"Set-Cookie": "sid=tenant-a; Path=/"})

    client._transport = httpx.MockTransport(handler)
    client._mounts = {}
    await client.get("https://platform.ringcentral.com/a")
    await client.get("https://platform.ringcentral.com/b")
    await client.aclose()
    assert seen == [None, None]


def test_tools_list_needs_no_session():
    settings = Settings()
    headers = {"Accept": "application/json, text/event-stream"}
    headers |= dict.fromkeys((CLIENT_ID_HEADER, CLIENT_SECRET_HEADER, JWT_HEADER), "placeholder")
    with TestClient(_build_http_app(create_mcp_server(settings), settings)) as client:
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers=headers,
        )
    assert resp.status_code == 200 and "ringcentral_list_extensions" in resp.text
    assert "mcp-session-id" not in resp.headers
