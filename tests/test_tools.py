"""tools/list snapshot + error-envelope mapping tests.

No network calls: tool enumeration goes through FastMCP's in-process
list_tools(), and the error-code mapping is tested directly against
RingCentralError, independent of any real HTTP request.
"""

import pytest

from ringcentral_mcp.api_client import RingCentralError
from ringcentral_mcp.config import Settings
from ringcentral_mcp.server import create_mcp_server

EXPECTED_TOOLS = {
    "ringcentral_get_account_info": set(),
    "ringcentral_list_extensions": set(),
    "ringcentral_get_extension": set(),
    "ringcentral_list_phone_numbers": set(),
    "ringcentral_get_presence": set(),
    "ringcentral_list_queues": set(),
    "ringcentral_list_queue_members": {"queue_id"},
    "ringcentral_list_internal_contacts": set(),
    "ringcentral_list_external_contacts": set(),
    "ringcentral_list_company_call_log": set(),
    "ringcentral_list_user_call_log": set(),
    "ringcentral_get_call_recording": {"recording_id"},
    "ringcentral_download_call_recording": {"recording_id"},
}


@pytest.mark.asyncio
async def test_tools_list_snapshot():
    mcp = create_mcp_server(Settings())
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert names == set(EXPECTED_TOOLS), f"unexpected tool set: {names}"

    by_name = {t.name: t for t in tools}
    for name, expected_required in EXPECTED_TOOLS.items():
        tool = by_name[name]
        required = set(tool.inputSchema.get("required", []))
        assert required == expected_required, f"{name}: required={required}"
        assert tool.annotations is not None and tool.annotations.readOnlyHint is True
        assert len(tool.description or "") <= 500, f"{name}: description too long"
        first_line = (tool.description or "").strip().splitlines()[0]
        assert len(first_line) <= 100, f"{name}: first line too long: {first_line!r}"


@pytest.mark.asyncio
async def test_service_instructions_present_and_bounded():
    mcp = create_mcp_server(Settings())
    assert mcp.instructions
    assert len(mcp.instructions) <= 1500


@pytest.mark.parametrize(
    "status_code,expected_code,expected_retryable",
    [
        (0, "upstream_error", True),
        (400, "invalid_argument", False),
        (401, "unauthorized", False),
        (403, "unauthorized", False),
        (404, "not_found", False),
        (422, "invalid_argument", False),
        (429, "rate_limited", True),
        (500, "upstream_error", True),
        (503, "upstream_error", True),
    ],
)
def test_error_envelope_mapping(status_code, expected_code, expected_retryable):
    import json

    err = RingCentralError(status_code, "boom")
    envelope = json.loads(err.to_envelope())
    assert envelope["error"]["code"] == expected_code
    assert envelope["error"]["retryable"] is expected_retryable
    assert envelope["error"]["message"] == "boom"


# --- PRD-22877: OAuth access-token path, phone filter, reconnect message ---

import asyncio  # noqa: E402
import json  # noqa: E402

from ringcentral_mcp import api_client  # noqa: E402
from ringcentral_mcp.server import _gateway_token_var  # noqa: E402


class _FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.content = json.dumps(self._body).encode()
        self.headers = {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class _FakeHttp:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    async def request(self, method, url, headers=None, params=None, data=None, **_):
        self.calls.append({"method": method, "url": url, "headers": headers, "params": params})
        return self.resp


def _call(tool, args, resp, token="tok", server=None):
    fake = _FakeHttp(resp)

    async def run():
        mcp = create_mcp_server(Settings())
        ctx = _gateway_token_var.set((token, server))
        try:
            return await mcp.call_tool(tool, args)
        finally:
            _gateway_token_var.reset(ctx)

    orig = api_client._http_client
    api_client._http_client = fake
    try:
        out = asyncio.run(run())
    finally:
        api_client._http_client = orig
    text = out[0][0].text if isinstance(out, tuple) else out[0].text
    return fake, text


_CALLS = {
    "records": [
        {"direction": "Inbound", "from": {"phoneNumber": "+1"}, "to": {}, "result": "Accepted"}
    ]
}


def test_company_call_log_passes_phone_number_filter():
    fake, text = _call(
        "ringcentral_list_company_call_log",
        {
            "date_from": "2026-12-01T00:00:00Z",
            "date_to": "2026-12-02T00:00:00Z",
            "phone_number": "+15551234567",
        },
        _FakeResp(body=_CALLS),
    )
    p = fake.calls[0]["params"]
    assert p["phoneNumber"] == "15551234567" and p["dateFrom"] and p["dateTo"]
    assert fake.calls[0]["headers"]["Authorization"] == "Bearer tok"
    assert len(fake.calls) == 1  # no JWT exchange on the token path
    assert "Inbound" in text


def test_user_call_log_passes_phone_number_filter():
    fake, _ = _call(
        "ringcentral_list_user_call_log", {"phone_number": "+15551234567"}, _FakeResp(body=_CALLS)
    )
    assert fake.calls[0]["params"]["phoneNumber"] == "15551234567"


def test_list_extensions_returns_name_number_email():
    body = {"records": [{"name": "Ann", "extensionNumber": "101", "contact": {"email": "a@x.com"}}]}
    fake, text = _call("ringcentral_list_extensions", {}, _FakeResp(body=body))
    assert fake.calls[0]["url"].endswith("/restapi/v1.0/account/~/extension")
    assert "Ann" in text and "101" in text and "a@x.com" in text


def test_get_presence_returns_status():
    body = {"presenceStatus": "Available", "telephonyStatus": "NoCall"}
    fake, text = _call("ringcentral_get_presence", {}, _FakeResp(body=body))
    assert "Available" in text and "presence" in fake.calls[0]["url"]


def test_expired_token_asks_to_reconnect():
    fake, text = _call(
        "ringcentral_list_extensions",
        {},
        _FakeResp(401, {"errorCode": "TokenExpired", "message": "Token expired"}),
    )
    env = json.loads(text)
    assert env["error"]["code"] == "unauthorized"
    assert "reconnect RingCentral" in env["error"]["message"]


@pytest.mark.asyncio
async def test_all_tools_are_read_only():
    tools = await create_mcp_server(Settings()).list_tools()
    for t in tools:
        assert t.annotations.readOnlyHint is True
        assert not any(
            w in t.name for w in ("create", "update", "delete", "send", "ringout", "post")
        )
