"""Gateway credential middleware tests: missing-header 401, and header
values correctly reaching the per-request contextvar (no global-state
leakage across requests).
"""

from starlette.testclient import TestClient

from ringcentral_mcp.__main__ import _build_http_app
from ringcentral_mcp.config import Settings
from ringcentral_mcp.server import (
    CLIENT_ID_HEADER,
    CLIENT_SECRET_HEADER,
    JWT_HEADER,
    create_mcp_server,
    get_client_from_context,
)


def _make_app():
    settings = Settings()
    mcp = create_mcp_server(settings)
    return _build_http_app(mcp, settings), settings


def test_health_is_local_and_does_not_require_credentials():
    app, _ = _make_app()
    with TestClient(app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json() == {"status": "ok"}


def test_missing_header_returns_401_with_required_headers_listed():
    app, _ = _make_app()
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert resp.status_code == 401
        body = resp.json()
        assert CLIENT_ID_HEADER in body["required_headers"]
        assert CLIENT_SECRET_HEADER in body["required_headers"]
        assert JWT_HEADER in body["required_headers"]


def test_partial_headers_still_returns_401():
    app, _ = _make_app()
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers={
                "Accept": "application/json, text/event-stream",
                CLIENT_ID_HEADER: "id-only",
            },
        )
        assert resp.status_code == 401


def test_header_present_reaches_request_context(monkeypatch):
    # Directly exercises the middleware's contextvar plumbing without a full
    # MCP protocol round-trip: confirms the header values that arrive on the
    # request are exactly what get_client_from_context sees, and that they're
    # reset afterward (no leakage to the next request).
    import asyncio

    from ringcentral_mcp.server import GatewayTokenMiddleware, _gateway_creds_var

    settings = Settings()
    seen = {}

    async def fake_app(scope, receive, send):
        seen["creds"] = _gateway_creds_var.get()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    middleware = GatewayTokenMiddleware(fake_app, settings)

    async def run():
        scope = {
            "type": "http",
            "path": "/mcp",
            "headers": [
                (CLIENT_ID_HEADER.lower().encode(), b"test-client-id"),
                (CLIENT_SECRET_HEADER.lower().encode(), b"test-client-secret"),
                (JWT_HEADER.lower().encode(), b"test-jwt"),
            ],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        sent = []

        async def send(message):
            sent.append(message)

        await middleware(scope, receive, send)

    asyncio.run(run())
    assert seen["creds"] == ("test-client-id", "test-client-secret", "test-jwt")
    # After the request completes, the contextvar must be reset — a fresh
    # get() outside any request context sees no leftover credential.
    assert _gateway_creds_var.get() is None


def test_client_factory_returns_none_without_context():
    settings = Settings()
    assert get_client_from_context(settings) is None


# --- PRD-22877 ---


def test_access_token_header_is_accepted():
    import asyncio

    from ringcentral_mcp.server import (
        ACCESS_TOKEN_HEADER,
        GatewayTokenMiddleware,
        _gateway_token_var,
    )

    seen = {}

    async def fake_app(scope, receive, send):
        seen["tok"] = _gateway_token_var.get()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    mw = GatewayTokenMiddleware(fake_app, Settings())

    async def run():
        scope = {
            "type": "http",
            "path": "/mcp",
            "headers": [(ACCESS_TOKEN_HEADER.lower().encode(), b"t1")],
        }

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            seen.setdefault("status", m.get("status"))

        await mw(scope, receive, send)

    asyncio.run(run())
    assert seen["tok"] == ("t1", None) and seen["status"] == 200
    assert _gateway_token_var.get() is None
    # neither form -> 401 listing the access-token header too
    app, _ = _make_app()
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Accept": "application/json, text/event-stream"},
        )
        assert resp.status_code == 401
        assert ACCESS_TOKEN_HEADER in resp.json()["required_headers"]


def test_server_header_host_allowlist():
    from ringcentral_mcp.api_client import RingCentralError, resolve_server

    assert resolve_server(None)[0] == "https://platform.ringcentral.com"
    assert resolve_server("https://platform.devtest.ringcentral.com") == (
        "https://platform.devtest.ringcentral.com",
        "https://media.devtest.ringcentral.com",
    )
    for bad in (
        "http://platform.ringcentral.com",
        "https://evil.example.com",
        "https://ringcentral.com.evil.com",
        "https://evilringcentral.com",
        "https://user@platform.ringcentral.com",
        "https://platform.ringcentral.com:8443",
        "ftp://platform.ringcentral.com",
    ):
        try:
            resolve_server(bad)
        except RingCentralError as e:
            assert e.status_code == 400
        else:
            raise AssertionError(bad)
