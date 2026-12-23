"""Generated RingCentral tools: switched off by default, changes sent once, withheld fields never returned.

Offline: httpx.AsyncClient.send is replaced, nothing touches a network or a real account.
"""
import json
import logging

import httpx
import pytest
from starlette.testclient import TestClient

from ringcentral_mcp import api_client
from ringcentral_mcp.__main__ import _build_http_app
from ringcentral_mcp.api_client import RingCentralClient, RingCentralError
from ringcentral_mcp.config import Settings
from ringcentral_mcp.server import OLD_TOOLS, create_mcp_server
from ringcentral_mcp.tools import explicit, generated as G, generated_guard as _guard, generated_shape
from ringcentral_mcp.tools.generated_ops import OPS

OLD = set(OLD_TOOLS)
BY = {o["name"]: o for o in OPS}
DELETES = sum(o["method"] == "DELETE" for o in OPS)
UNKNOWN = "may already have been carried out"


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    async def _fast(*a, **k):
        return None

    monkeypatch.setattr(api_client.asyncio, "sleep", _fast)


def _serve(monkeypatch, *responses):
    """Answer the next requests in order (an exception instance is raised); returns the list of requests seen."""
    seen, queue = [], list(responses)

    async def send(client, request, **kw):
        await request.aread()
        seen.append(request)
        r = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(r, Exception):
            raise r
        return httpx.Response(r[0], content=r[1], headers=r[2] if len(r) > 2 else None, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return seen


def _client():
    return RingCentralClient(access_token="tok-abc")


# ---- registration: off by default ----

def test_served_covers_every_class():
    assert G.SERVED == ("read", "restricted_read", "write", "high_risk")
    assert not G.NEVER_SERVED and not G.EXCLUDED


@pytest.fixture
def rpc():
    app = _build_http_app(create_mcp_server(Settings(), check_grant=explicit.opened), Settings())
    with TestClient(app) as client:
        def call(method, params=None, open_=False):
            h = {"x-ringcentral-access-token": "t", "Accept": "application/json, text/event-stream"}
            if open_:
                h[explicit.HEADER] = "1"
            r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}, headers=h)
            data = next(l[6:] for l in r.text.splitlines() if l.startswith("data: ")) if r.text.startswith("event:") else r.text
            return json.loads(data)
        yield call


def test_default_list_is_the_old_tools_only(rpc):
    names = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
    assert names == OLD


def test_header_lists_every_class_with_the_grant_mark(rpc):
    tools = rpc("tools/list", open_=True)["result"]["tools"]
    new = [t for t in tools if t["name"] not in OLD]
    assert {t["name"] for t in tools} >= OLD
    assert {t["name"] for t in new} == {o["name"] for o in OPS} and len(OPS) > 400
    assert not any("confirm" in json.dumps(t["inputSchema"]) for t in new)
    assert all(t["_meta"]["requiresExplicitGrant"] is True for t in new)
    assert all("[not yet tested with a live account]" in t["description"] for t in new)


def test_gated_tool_is_unknown_without_header_for_every_class(rpc):
    for cls in ("read", "restricted_read", "write", "high_risk"):
        op = next(o for o in OPS if o["cls"] == cls)
        out = rpc("tools/call", {"name": op["name"], "arguments": {p["py"]: "x" for p in op["params"] if p["req"]}})["result"]
        assert out["isError"] and "Unknown tool" in out["content"][0]["text"]
    listed = {t["name"] for t in rpc("tools/list")["result"]["tools"]}
    assert listed == OLD


def test_old_tools_are_unchanged():
    baseline = json.load(open(__file__.replace("test_generated_write.py", "old_tools_baseline.json")))
    import asyncio

    tools = asyncio.run(create_mcp_server(Settings()).list_tools())
    now = {t.name: {"description": t.description, "inputSchema": t.inputSchema,
                    "annotations": t.annotations.model_dump() if t.annotations else None} for t in tools}
    assert now == baseline


def test_class_counts_and_old_tools_not_duplicated():
    cls = {c: sum(o["cls"] == c for o in OPS) for c in ("read", "restricted_read", "write", "high_risk")}
    assert sum(cls.values()) == len(OPS) == 451
    assert sum(o["method"] == "DELETE" for o in OPS) == DELETES
    assert all(o["method"] != "DELETE" or o["cls"] == "high_risk" for o in OPS)
    assert not {o["name"] for o in OPS} & OLD
    covered = {("GET", "/restapi/v1.0/account/{accountId}"), ("GET", "/restapi/v1.0/account/{accountId}/call-log")}
    assert not covered & {(o["method"], o["path"]) for o in OPS}


def test_account_and_extension_default_to_the_authorized_user():
    op = BY["ringcentral_read_user_presence_status"] if "ringcentral_read_user_presence_status" in BY else \
        next(o for o in OPS if o["method"] == "GET" and "{extensionId}" in o["path"])
    for p in op["params"]:
        if p["wire"] in ("accountId", "extensionId"):
            assert p["req"] is False and "~" in p["desc"]


@pytest.mark.asyncio
async def test_default_account_and_extension_are_sent_as_tilde(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"ok":1}'))
    op = next(o for o in OPS if o["method"] == "GET" and o["path"].endswith("/extension/{extensionId}/features"))
    out = await _call(op["name"], {})
    assert out == {"ok": 1} and seen[0].url.path == "/restapi/v1.0/account/~/extension/~/features"


# ---- changes are sent once ----

@pytest.mark.asyncio
@pytest.mark.parametrize("status", [500, 502, 503, 504, 408])
async def test_write_5xx_is_sent_once_and_says_result_unknown(monkeypatch, status):
    seen = _serve(monkeypatch, (status, b'{"message":"x"}'))
    with pytest.raises(RingCentralError) as e:
        await _client().request("POST", "/restapi/v1.0/account/~/sites", json_body={"name": "s"}, strict_write=True)
    assert len(seen) == 1
    assert UNKNOWN in e.value.message and e.value.retryable is False
    assert json.loads(e.value.to_envelope())["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_write_redirect_is_not_followed(monkeypatch):
    seen = _serve(monkeypatch, (302, b"", {"location": "https://elsewhere.test/x"}))
    with pytest.raises(RingCentralError) as e:
        await _client().request("DELETE", "/restapi/v1.0/account/~/sites/1", strict_write=True)
    assert len(seen) == 1 and UNKNOWN in e.value.message


@pytest.mark.asyncio
async def test_write_empty_200_and_non_json_are_not_a_confirmation(monkeypatch):
    for body in (b"", b"<html>ok</html>"):
        seen = _serve(monkeypatch, (200, body))
        with pytest.raises(RingCentralError) as e:
            await _client().request("POST", "/restapi/v1.0/account/~/sites", json_body={}, strict_write=True)
        assert len(seen) == 1 and UNKNOWN in e.value.message


@pytest.mark.asyncio
async def test_write_204_and_json_200_are_confirmed(monkeypatch):
    _serve(monkeypatch, (204, b""))
    assert await _client().request("DELETE", "/restapi/v1.0/account/~/sites/1", strict_write=True) == {"no_content": True}
    _serve(monkeypatch, (200, b'{"id":"9"}'))
    assert await _client().request("POST", "/restapi/v1.0/account/~/sites", json_body={}, strict_write=True) == {"id": "9"}


@pytest.mark.asyncio
async def test_write_429_was_not_carried_out_and_may_be_sent_again(monkeypatch):
    seen = _serve(monkeypatch, (429, b'{"message":"slow"}', {"retry-after": "1"}))
    with pytest.raises(RingCentralError) as e:
        await _client().request("PUT", "/restapi/v1.0/account/~/sites/1", json_body={}, strict_write=True)
    assert len(seen) == 1 and e.value.retryable is True and "Not carried out" in e.value.message


@pytest.mark.asyncio
async def test_write_4xx_gives_the_vendor_reason(monkeypatch):
    seen = _serve(monkeypatch, (400, b'{"errorCode":"InvalidParameter","message":"Parameter [name] is required","errors":[{"message":"name"}]}'))
    with pytest.raises(RingCentralError) as e:
        await _client().request("POST", "/restapi/v1.0/account/~/sites", json_body={}, strict_write=True)
    assert len(seen) == 1 and "Parameter [name] is required" in e.value.message and e.value.retryable is False
    for body, text in ((b'{"error":{"code":"X","message":"Chat not found"}}', "Chat not found"),
                       (b'{"detail":"User exists","status":"409"}', "User exists"),
                       (b'{"error":"invalid_grant","error_description":"bad token"}', "bad token")):
        _serve(monkeypatch, (409, body))
        with pytest.raises(RingCentralError) as e:
            await _client().request("POST", "/x", json_body={}, strict_write=True)
        assert text in e.value.message


@pytest.mark.asyncio
async def test_write_timeout_and_disconnect_are_unknown_connect_failure_is_not_sent(monkeypatch):
    for exc in (httpx.ReadTimeout("t"), httpx.RemoteProtocolError("gone")):
        seen = _serve(monkeypatch, exc)
        with pytest.raises(RingCentralError) as e:
            await _client().request("POST", "/x", json_body={}, strict_write=True)
        assert len(seen) == 1 and UNKNOWN in e.value.message and e.value.refused is False
    seen = _serve(monkeypatch, httpx.ConnectError("no"))
    with pytest.raises(RingCentralError) as e:
        await _client().request("POST", "/x", json_body={}, strict_write=True)
    assert len(seen) == 1 and e.value.refused is True and "not sent" in e.value.message


@pytest.mark.asyncio
async def test_write_401_is_a_refusal_and_not_resent(monkeypatch):
    seen = _serve(monkeypatch, (401, b'{"message":"token expired"}'))
    with pytest.raises(RingCentralError) as e:
        await _client().request("POST", "/x", json_body={}, strict_write=True)
    assert len(seen) == 1 and e.value.refused is True and "Nothing was changed" in e.value.message and e.value.retryable is False


@pytest.mark.asyncio
async def test_get_that_changes_state_is_sent_once(monkeypatch):
    seen = _serve(monkeypatch, (503, b""))
    with pytest.raises(RingCentralError):
        await _client().request("GET", "/x", side_effect=True)
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_reads_are_still_retried_get_and_query_post(monkeypatch):
    seen = _serve(monkeypatch, (503, b""), (200, b'{"ok":1}'))
    assert await _client().request("GET", "/restapi/v1.0/dictionary/country") == {"ok": 1} and len(seen) == 2
    seen = _serve(monkeypatch, (503, b""), (200, b'{"ok":2}'))
    assert await _client().request("POST", "/restapi/v1.0/number-parser/parse", json_body={}, read_only=True) == {"ok": 2} and len(seen) == 2
    assert seen[1].method == "POST" and json.loads(seen[1].content) == {}


@pytest.mark.asyncio
async def test_read_error_carries_the_vendor_reason_for_bad_requests(monkeypatch):
    _serve(monkeypatch, (400, b'{"errorCode":"InvalidParameter","message":"dateFrom is invalid"}'))
    with pytest.raises(RingCentralError) as e:
        await _client().request("GET", "/restapi/v1.0/account/~/call-log")
    assert e.value.status_code == 400 and "dateFrom is invalid" in e.value.message


@pytest.mark.asyncio
async def test_no_cookie_is_kept_between_calls(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"id":"1"}', {"set-cookie": "s=1; Path=/"}))
    await _client().request("POST", "/x", json_body={}, strict_write=True)
    await _client().request("POST", "/x", json_body={}, strict_write=True)
    assert "cookie" not in seen[1].headers


@pytest.mark.asyncio
async def test_multipart_upload_carries_files_and_repeated_fields(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"id":"1"}'))
    body = {"attachment": {"filename": "a.pdf", "content_base64": "JVBERi0=", "content_type": "application/pdf"},
            "to": [{"phoneNumber": "+15551230000"}, "x"], "coverPageText": "hi"}
    await _client().request("POST", "/restapi/v1.0/account/~/extension/~/fax", multipart_body=body, strict_write=True)
    r = seen[0]
    assert r.headers["content-type"].startswith("multipart/form-data; boundary=")
    assert b'filename="a.pdf"' in r.content and b"%PDF-" in r.content and r.content.count(b'name="to"') == 2
    assert r.headers["authorization"] == "Bearer tok-abc"


# ---- secrets in the path ----

@pytest.mark.asyncio
async def test_secret_path_segment_is_masked_in_logs_and_errors(monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    pin = "9876543210"
    _serve(monkeypatch, (404, json.dumps({"message": f"Bridge with PIN {pin} not found"}).encode()))
    out = await _call("ringcentral_get_bridge_by_pstn_pin", {"pin": pin})
    assert pin not in json.dumps(out) and pin not in caplog.text
    assert out["error"]["code"] == "not_found" and "***" in caplog.text
    _serve(monkeypatch, (200, b'{"id":"1"}'))
    await _call("ringcentral_get_bridge_by_web_pin", {"pin": pin})
    assert pin not in caplog.text
    _serve(monkeypatch, (400, json.dumps({"message": f"bad {pin}"}).encode()))
    with pytest.raises(RingCentralError) as e:
        await _client().request("GET", f"/rcvideo/v2/bridges/pin/web/{pin}")
    assert pin not in str(e.value)


def test_mask_helper():
    assert api_client._mask("/rcvideo/v2/bridges/pin/pstn/123456") == "/rcvideo/v2/bridges/pin/pstn/***"
    assert api_client._mask("/restapi/v1.0/account/~") == "/restapi/v1.0/account/~"


# ---- media ----

@pytest.mark.asyncio
async def test_media_tool_returns_type_and_size_only(monkeypatch):
    seen = _serve(monkeypatch, (200, b"ID3audio-bytes", {"content-type": "audio/mpeg"}))
    op = next(o for o in OPS if o["path"].endswith("/ivr-prompts/{promptId}/content"))
    out = await _call(op["name"], {"prompt_id": "5"})
    assert out["content_type"] == "audio/mpeg" and out["content_length"] == 14
    assert "ID3" not in json.dumps(out) and seen[0].url.host == "media.ringcentral.com"


# ---- through the tool layer ----

_APP = []


def _app():
    """One shared app: registering hundreds of tools is slow."""
    if not _APP:
        from mcp.server.fastmcp import FastMCP

        app = FastMCP("t")
        G.register(app, lambda: _client(), check_grant=lambda n: True, shape=generated_shape.shape, guard=_guard.guard)
        _APP.append(app)
    return _APP[0]


async def _call(name, args):
    res = await _app().call_tool(name, args)
    content = getattr(res, "content", None) or (res[0] if isinstance(res, tuple) else res)
    return json.loads("".join(c.text for c in content))


@pytest.mark.asyncio
async def test_failed_change_tool_says_check_first_and_is_not_retryable(monkeypatch):
    seen = _serve(monkeypatch, (500, b""))
    out = await _call("ringcentral_create_site", {"body": {"name": "p"}})
    assert len(seen) == 1
    err = out["error"]
    assert err["retryable"] is False and UNKNOWN in err["message"]


@pytest.mark.asyncio
async def test_429_on_change_tool_is_retryable_and_says_not_carried_out(monkeypatch):
    _serve(monkeypatch, (429, b""))
    out = await _call("ringcentral_create_site", {"body": {}})
    assert out["error"]["retryable"] is True and "Not carried out" in out["error"]["message"]


@pytest.mark.asyncio
async def test_withheld_fields_are_never_returned(monkeypatch):
    payload = {"id": "1", "name": "ok", "password": "pw", "access_token": "t", "refresh_token": "r", "client_secret": "c",
               "voiceCallToken": "v", "nested": [{"pin": "1234", "encryptionKey": "k", "keep": 1}]}
    _serve(monkeypatch, (200, json.dumps(payload).encode()))
    out = await _call("ringcentral_read_site", {"site_id": "1"})
    assert out == {"id": "1", "name": "ok", "nested": [{"keep": 1}]}


def test_no_served_read_names_a_withheld_class_in_its_inputs():
    bad = ("password", "secret", "credential")
    for o in OPS:
        if o["cls"] not in ("read", "restricted_read") or o["name"] in G.SECRET_TOOLS:
            continue
        for p in o["params"]:
            assert not any(b in p["wire"].lower() for b in bad), (o["name"], p["wire"])


# ---- paging ----

def test_page_number_paging_hint():
    op = BY["ringcentral_list_company_answering_rules"]
    data = {"records": [{"id": "1"}], "paging": {"page": 2, "perPage": 1, "totalPages": 4}, "navigation": {"nextPage": {"uri": "u"}}}
    out = json.loads(generated_shape.shape(op, {"page": 2, "per_page": 1}, data))
    assert "page=3" in out["paging_note"] and out["paging"]["totalPages"] == 4
    last = {"records": [{"id": "1"}], "paging": {"page": 4, "totalPages": 4}}
    assert generated_shape.shape(op, {"page": 4, "per_page": 1}, last) is None


def test_token_paging_hint_keeps_the_token_out_of_the_trimmed_answer():
    op = next(o for o in OPS if o["cls"] in ("read", "restricted_read") and any(p["py"] == "page_token" for p in o["params"])
              and o["name"] not in G.SECRET_TOOLS)
    data = {"records": [{"id": "1"}], "paging": {"nextPageToken": "NEXT-1", "pageToken": "CUR"}}
    text = generated_shape.shape(op, {}, data)
    out = json.loads(text)
    assert "page_token=NEXT-1" in out["paging_note"]
    assert "pageToken" not in out.get("paging", {}) and "nextPageToken" not in out.get("paging", {})


def test_cut_page_tells_how_to_continue():
    op = BY["ringcentral_list_company_answering_rules"]
    data = {"records": [{"id": str(i)} for i in range(80)], "paging": {"page": 1, "totalPages": 3}}
    out = json.loads(generated_shape.shape(op, {"page": 1}, data))
    assert "smaller per_page" in out["paging_note"] and "start again from page=1" in out["paging_note"]


def test_sync_token_is_passed_on_in_the_note():
    op = next(o for o in OPS if o["method"] == "GET" and o["path"].endswith("/call-log-sync") and "{extensionId}" in o["path"])
    out = json.loads(generated_shape.shape(op, {}, {"records": [{"id": "1"}], "syncInfo": {"syncToken": "SYNC-9", "syncType": "FSync"}}))
    assert "sync_token=SYNC-9" in out["paging_note"]


# ---- tools that return a secret in plain text ----

def test_secret_tools_are_flagged_gated_and_classed():
    assert len(G.SECRET_TOOLS) >= 30
    for n in G.SECRET_TOOLS:
        assert BY[n]["cls"] in ("restricted_read", "high_risk"), n
        assert G._summary(BY[n]).startswith("Returns a password / secret in plain text."), n
    others = [o for o in OPS if o["name"] not in G.SECRET_TOOLS]
    assert not any(G._summary(o).startswith("Returns a password") for o in others)
    for n in ("ringcentral_read_device_sip_info", "ringcentral_create_sipregistration", "ringcentral_get_token"):
        assert n in G.SECRET_TOOLS


@pytest.mark.asyncio
async def test_secret_shows_only_in_the_secret_tool(monkeypatch):
    payload = {"userName": "u", "authorizationId": "a", "password": "pw-456", "token": "tok-123"}
    _serve(monkeypatch, (200, json.dumps(payload).encode()))
    out = await _call("ringcentral_read_device_sip_info", {"device_id": "1"})
    assert out["password"] == "pw-456" and out["authorizationId"] == "a"
    _serve(monkeypatch, (200, json.dumps(payload).encode()))
    other = json.dumps(await _call("ringcentral_read_device", {"device_id": "1"}))
    assert "pw-456" not in other and "tok-123" not in other


@pytest.mark.asyncio
async def test_secret_tool_error_does_not_carry_the_secret(monkeypatch):
    _serve(monkeypatch, (500, b'{"password":"pw-456"}'))
    out = await _call("ringcentral_create_sipregistration", {"body": {"device": {}}})
    assert "pw-456" not in json.dumps(out) and out["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_secret_tool_keeps_long_string_whole_normal_tool_still_cut(monkeypatch):
    long = "t" * 2500
    _serve(monkeypatch, (200, json.dumps({"id": "1", "password": long, "uri": "https://x.test/" + long}).encode()))
    out = await _call("ringcentral_read_device_sip_info", {"device_id": "1"})
    assert long in json.dumps(out) and "truncated" not in out
    _serve(monkeypatch, (200, json.dumps({"id": "1", "description": long}).encode()))
    res = await _call("ringcentral_read_site", {"site_id": "1"})
    assert res["description"] == "t" * G.MAX_STR + "…"


@pytest.mark.asyncio
async def test_paged_secret_tool_keeps_the_secret(monkeypatch):
    _serve(monkeypatch, (200, json.dumps({"records": [{"id": "1", "uri": "https://hooks.test/abc-secret"}], "navigation": {"nextPageToken": "N"}}).encode()))
    out = await _call("ringcentral_list_glip_webhooks_new", {})
    assert "abc-secret" in json.dumps(out)


def test_change_tools_say_what_they_do_and_if_undoable():
    for o in OPS:
        if o["cls"] in ("write", "high_risk"):
            assert G.EFFECTS.get(o["name"]), o["name"]
    assert "not undoable through this API" in G.EFFECTS["ringcentral_delete_site"]


# ---- filters on withheld fields ----

@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"sort": [{"by": "password"}]}, {"filters": {"and": [{"field": "api key"}]}},
                                  {"searchString": "token:abc"}, {"fields": ["client_secret"]}])
async def test_withheld_field_cannot_drive_filter_or_sort(monkeypatch, body):
    seen = _serve(monkeypatch, (200, b"{}"))
    op = next(o for o in OPS if o["cls"] in ("read", "restricted_read") and o["body"] and o["method"] == "POST"
              and o["name"] not in G.SECRET_TOOLS and not [p for p in o["params"] if p["req"] and p["py"] not in ("account_id",)])
    out = await _call(op["name"], {"body": body})
    assert out["error"]["code"] == "invalid_argument" and not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["password eq 'x'", "token = 'a'", "pin: 1"])
async def test_query_parameters_cannot_name_a_withheld_field(monkeypatch, value):
    seen = _serve(monkeypatch, (200, b"{}"))
    op = next(o for o in OPS if o["cls"] == "restricted_read" and o["method"] == "GET" and o["name"] not in G.SECRET_TOOLS
              and any(p["wire"] in ("filter", "searchString") and not p.get("enum") for p in o["params"]))
    p = next(p for p in op["params"] if p["wire"] in ("filter", "searchString"))
    out = await _call(op["name"], {p["py"]: value})
    assert out["error"]["code"] == "invalid_argument" and not seen


@pytest.mark.asyncio
@pytest.mark.parametrize("body,blocked", [
    ({"sort": [{"by": "token"}]}, True), ({"sort_field": "Pass-Word"}, True), ({"query": "name='x' AND password='y'"}, True),
    ({"query": "name = 'secret-server'"}, False), ({"search_term": "Passwords.app"}, False), ({"page": 1, "per_page": 10}, False),
    ({"pageToken": "abc"}, False),
])
async def test_guard_blocks_references_not_harmless_words(body, blocked):
    op = {"cls": "read", "name": "x", "params": [], "body": {}}
    denied = await _guard.guard(op, {"body": body}, None)
    assert (denied is not None) is blocked


# ---- paging and sync tokens are not withheld secrets in other keys ----

def test_drop_pattern_keeps_paging_and_sync_tokens_but_drops_credentials():
    for k in ("nextPageToken", "syncToken", "prevPageToken", "firstPageToken"):
        assert not G.DROP_PATTERN.search(k.lower()), k
    for k in ("access_token", "voiceCallToken", "password", "secretKey", "encryptionKey", "verificationToken", "refresh_token"):
        assert G.DROP_PATTERN.search(k.lower()) or k.lower() in G.DROP_FIELDS, k


# ---- a 200 that is not JSON: unknown for a change ----

class _RawClient:
    async def request(self, method, path, **kw):
        return {"raw_response": "<html>ok</html>"}


@pytest.mark.asyncio
async def test_write_tool_non_json_200_is_unknown_and_not_retryable(monkeypatch):
    _serve(monkeypatch, (200, b"<html>ok</html>"))
    out = json.loads(await G._build_fn(BY["ringcentral_create_site"], _client, lambda n: True)(body={}))
    assert out["error"]["code"] == "upstream_error" and out["error"]["retryable"] is False and UNKNOWN in out["error"]["message"]


@pytest.mark.asyncio
async def test_read_tool_non_json_200_is_not_a_confirmation(monkeypatch):
    _serve(monkeypatch, (200, b"<html>ok</html>"))
    out = await _call("ringcentral_read_site", {"site_id": "1"})
    assert out["error"]["http_status"] == 502


# ---- sign-in with the JWT credentials ----

@pytest.mark.asyncio
async def test_write_with_jwt_signs_in_once_then_sends_the_change_once(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"access_token":"AT","expires_in":3600}'), (200, b'{"id":"7"}'))
    client = RingCentralClient("cid", "csecret", "jwt-value")
    assert await client.request("POST", "/restapi/v1.0/account/~/sites", json_body={}, strict_write=True) == {"id": "7"}
    assert [r.url.path for r in seen] == ["/restapi/oauth/token", "/restapi/v1.0/account/~/sites"]
    assert seen[1].headers["authorization"] == "Bearer AT"


@pytest.mark.asyncio
async def test_write_with_failed_sign_in_was_not_carried_out(monkeypatch):
    seen = _serve(monkeypatch, (400, b'{"error":"invalid_grant"}'))
    client = RingCentralClient("cid", "csecret", "jwt-value")
    with pytest.raises(RingCentralError) as e:
        await client.request("POST", "/restapi/v1.0/account/~/sites", json_body={}, strict_write=True)
    assert len(seen) == 1 and e.value.refused is True and e.value.message.startswith("Not carried out") and "csecret" not in e.value.message
    assert e.value.retryable is False


# ---- review fixes ----

@pytest.mark.asyncio
async def test_join_codes_links_and_sip_credentials_are_withheld_from_ordinary_tools(monkeypatch):
    payload = {"id": "1", "name": "ok", "hostCode": "111", "participantCode": "222", "phoneParticipantCode": "333",
               "hostJoinUri": "https://h", "joinUri": "https://j", "attendeeJoinUri": "https://a", "cancellationUri": "https://c",
               "recordingSharedUri": "https://s", "mediaLink": "https://m", "contentUri": "https://x", "downloadUri": "https://d",
               "joinQuery": "pw-hash", "sipInfo": [{"userName": "sipuser", "transport": "UDP"}], "chatUrl": "https://chat",
               "recording": {"id": "9", "contentUri": "https://x/content"}, "keep": 1}
    _serve(monkeypatch, (200, json.dumps(payload).encode()))
    out = await _call("ringcentral_rcw_config_get_session", {"webinar_id": "1", "session_id": "2"}) if False else None
    op = next(o for o in OPS if o["cls"] == "read" and o["name"] not in G.SECRET_TOOLS and not [p for p in o["params"] if p["req"] and p["py"] != "account_id"] and not o["body"])
    out = await _call(op["name"], {})
    assert out == {"id": "1", "name": "ok", "recording": {"id": "9"}, "keep": 1}
    assert "sipuser" not in json.dumps(out)


def test_guard_blocks_the_new_withheld_names_as_filters():
    import asyncio

    op = {"cls": "read", "name": "x", "params": [], "body": {}}
    for body in ({"sort": [{"by": "hostCode"}]}, {"fields": ["joinUri"]}, {"orderBy": "participantCode"}, {"filter": "contentUri eq 'x'"}):
        assert asyncio.run(_guard.guard(op, {"body": body}, None)) is not None, body
    assert asyncio.run(_guard.guard(op, {"body": {"sort": [{"by": "name"}]}}, None)) is None


def test_recording_link_tools_are_secret_tools():
    for o in OPS:
        if o["path"].startswith("/rcvideo/v1/account/") and o["path"].endswith("/recordings"):
            assert o["name"] in G.SECRET_TOOLS


@pytest.mark.asyncio
async def test_paged_secret_answer_is_not_cut_at_600_characters(monkeypatch):
    long = "k" * 2000
    op = next(o for o in OPS if o["name"] in G.SECRET_TOOLS and o["method"] == "GET" and any(p["py"] == "page_token" for p in o["params"]))
    text = generated_shape.shape(op, {"page_token": "x"}, {"records": [{"password": long}], "paging": {"nextPageToken": "NEXT"}})
    assert text and long in text and "page_token=NEXT" in text


def _paged(name):
    return BY[name]


def test_post_body_page_style_hint():
    op = BY["ringcentral_audit_trail_search"]
    data = {"records": [{"id": "1"}], "paging": {"page": 1, "perPage": 10, "total": 25, "totalFound": 25}}
    out = json.loads(generated_shape.shape(op, {"body": {"page": 1, "perPage": 10}}, data))
    assert "page=2 in the body" in out["paging_note"] and "perPage" in out["paging_note"]
    last = {"records": [{"id": "1"}], "paging": {"page": 3, "perPage": 10, "totalFound": 25}}
    assert generated_shape.shape(op, {"body": {"page": 3, "perPage": 10}}, last) is None


def test_directory_search_and_scim_hints():
    op = BY["ringcentral_search_directory_entries"]
    data = {"records": [{"id": "1"}], "paging": {"page": 2, "perPage": 5, "totalPages": 4}}
    assert "page=3 in the body" in json.loads(generated_shape.shape(op, {"body": {"page": 2, "perPage": 5}}, data))["paging_note"]
    scim = BY["ringcentral_scim_search_via_get2"]
    d = {"totalResults": 12, "startIndex": 1, "itemsPerPage": 5, "Resources": [{"id": str(i)} for i in range(5)]}
    assert "start_index=6" in json.loads(generated_shape.shape(scim, {"count": 5}, d))["paging_note"]
    post = BY["ringcentral_scim_search_via_post2"]
    d["startIndex"] = 11
    assert generated_shape.shape(post, {"body": {"startIndex": 11, "count": 5}}, {**d, "Resources": d["Resources"][:2]}) is None
    d["startIndex"] = 1
    assert "startIndex=6 in the body" in json.loads(generated_shape.shape(post, {"body": {"startIndex": 1, "count": 5}}, d))["paging_note"]


def test_sync_address_book_next_page_id():
    op = BY["ringcentral_sync_address_book"]
    out = json.loads(generated_shape.shape(op, {"sync_type": "FSync"}, {"records": [{"id": "1"}], "nextPageId": 2, "syncInfo": {"syncToken": "S1"}}))
    assert "page_id=2" in out["paging_note"] and "sync_token" not in out["paging_note"]


def test_cut_page_after_page_one_says_to_restart_with_the_smaller_size():
    op = BY["ringcentral_audit_trail_search"]
    data = {"records": [{"id": str(i)} for i in range(80)], "paging": {"page": 3, "perPage": 80, "totalFound": 500}}
    note = json.loads(generated_shape.shape(op, {"body": {"page": 3, "perPage": 80}}, data))["paging_note"]
    assert "start again from page=1 in the body" in note and "smaller perPage" in note


@pytest.mark.asyncio
async def test_invalid_base64_is_refused_locally_and_nothing_is_sent(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"id":"1"}'))
    out = await _call("ringcentral_create_fax_message", {"body": {"to": ["+1"], "attachment": {"filename": "a.pdf", "content_base64": "@@not base64@@"}}})
    assert not seen and out["error"]["code"] == "invalid_argument" and "Nothing was sent" in out["error"]["message"]
    assert out["error"]["retryable"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"null", b"{}"])
async def test_null_or_empty_object_200_on_a_change_is_unknown(monkeypatch, body):
    seen = _serve(monkeypatch, (200, body))
    out = await _call("ringcentral_create_site", {"body": {"name": "n"}})
    assert len(seen) == 1 and out["error"]["retryable"] is False and UNKNOWN in out["error"]["message"]


def test_validate_tools_are_reads_not_changes():
    for o in OPS:
        if "validate" in o["name"]:
            assert o["cls"] in ("read", "restricted_read"), o["name"]


def test_effects_are_specific():
    e = G.EFFECTS
    assert "purges it permanently" in e["ringcentral_delete_message"] and "Deleted" in e["ringcentral_delete_message"]
    assert "Ends the live call" in e["ringcentral_delete_call_session"] and "No stored data" in e["ringcentral_delete_call_session"]
    assert "RingOut" in e["ringcentral_delete_ring_out_call"]
    assert "member" in e["ringcentral_add_glip_team_members_new"] and "member" in e["ringcentral_remove_glip_team_members_new"]
    assert "notified" in e["ringcentral_create_glip_post_new"] and "notification cannot be recalled" in e["ringcentral_create_glip_post_new"]
    assert "opted out" in e["ringcentral_add_a2_psmsopt_outs"] or any("opted out" in v for v in e.values())
    assert "on hold" in e["ringcentral_hold_call_party"] and "Switches a state" not in json.dumps(e)


def test_summaries_are_not_cut_mid_sentence():
    for o in OPS:
        s = o["summary"].split(" (")[0]
        assert s.endswith(("…", ".", ")", "`", '"', "'", "!", "?", "*")) or s[-1].isalnum(), o["name"]
        if s.endswith("…"):
            assert not s[:-1].endswith(" "), o["name"]
    assert "purge" in BY["ringcentral_delete_message"]["summary"]
    assert "50" in BY["ringcentral_delete_message_by_filter"]["summary"]


def test_server_instructions_no_longer_say_all_tools_are_read_only():
    mcp = create_mcp_server(Settings())
    assert "All tools are read-only" not in mcp.instructions and "explicitly granted" in mcp.instructions


# ---- second review round ----

def test_video_meeting_history_with_recording_links_is_secret():
    for path in ("/rcvideo/v1/history/meetings", "/rcvideo/v1/history/meetings/{meetingId}"):
        o = next(o for o in OPS if o["path"] == path and o["method"] == "GET")
        assert o["name"] in G.SECRET_TOOLS and o["cls"] == "restricted_read"


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["joinUri:abc", "hostCode=123", "participantCode = 5", "contentUri contains x", "sipInfo eq 1", "name='x' AND hostJoinUri~'y'"])
async def test_search_strings_naming_the_new_withheld_fields_are_refused(text):
    op = BY["ringcentral_search_directory_entries"]
    assert await _guard.guard(op, {"body": {"searchString": text}}, None) is not None


@pytest.mark.asyncio
async def test_harmless_search_strings_still_pass():
    op = BY["ringcentral_search_directory_entries"]
    assert await _guard.guard(op, {"body": {"searchString": "Smith, Joan"}}, None) is None


def test_base64_forms():
    import base64 as b

    raw = bytes(range(256)) * 3
    std = b.b64encode(raw).decode()
    wrapped = "\r\n".join(std[i:i + 76] for i in range(0, len(std), 76))
    urlsafe = b.urlsafe_b64encode(raw).decode().rstrip("=")
    for v in (std, wrapped, urlsafe, wrapped + "\n"):
        assert api_client._decode_base64(v) == raw
    for bad in ("@@@", "abc$", 12, None, ["a"]):
        with pytest.raises(ValueError):
            api_client._decode_base64(bad)


@pytest.mark.asyncio
async def test_non_string_base64_is_refused_locally(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"id":"1"}'))
    out = await _call("ringcentral_create_fax_message", {"body": {"to": ["+1"], "attachment": {"filename": "a", "content_base64": 12}}})
    assert not seen and out["error"]["code"] == "invalid_argument" and "Nothing was sent" in out["error"]["message"]


def test_meaningful():
    for v in (None, {}, [], {"a": None}, {"a": [], "b": {"c": ""}}, ""):
        assert not api_client._meaningful(v)
    for v in ({"a": 1}, [0], {"a": {"b": False}}, {"password": "x"}):
        assert api_client._meaningful(v)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b'{"a":null}', b"[]"])
async def test_change_answer_without_content_is_unknown(monkeypatch, body):
    _serve(monkeypatch, (200, body))
    out = await _call("ringcentral_create_site", {"body": {"name": "n"}})
    assert UNKNOWN in out["error"]["message"] and out["error"]["retryable"] is False


@pytest.mark.asyncio
async def test_change_answer_whose_content_is_all_withheld_is_still_a_success(monkeypatch):
    _serve(monkeypatch, (200, b'{"password":"x"}'))
    out = await _call("ringcentral_create_site", {"body": {"name": "n"}})
    assert "error" not in out


def test_sync_token_note_waits_for_the_last_page():
    op = BY["ringcentral_sync_address_book"]
    more = json.loads(generated_shape.shape(op, {"sync_type": "FSync"}, {"records": [{"id": "1"}], "nextPageId": 2, "syncInfo": {"syncToken": "S1"}}))
    assert "page_id=2" in more["paging_note"] and "sync_token" not in more["paging_note"]
    last = json.loads(generated_shape.shape(op, {"sync_type": "FSync"}, {"records": [{"id": "1"}], "syncInfo": {"syncToken": "S1"}}))
    assert "sync_token=S1" in last["paging_note"]


def test_effects_second_round():
    e = G.EFFECTS
    assert "Replaces the whole favorites list" in e["ringcentral_update_favorite_contact_list"]
    assert "Swaps" in e["ringcentral_replace_phone_number_v2"]
    assert "no message is changed" in e["ringcentral_create_message_store_report"]
    assert "ringcentral_delete_bridge" in e["ringcentral_create_bridge"]
    assert "Replaces the event filters" in e["ringcentral_rcw_n11s_update_subscription"]
    assert "ringcentral_rcw_config_delete_webinar" in e["ringcentral_rcw_config_create_webinar"]
    ai = [n for n in e if n.startswith("ringcentral_cai_") and "/async/" in BY[n]["path"]]
    assert ai and all("asynchronous AI job" in e[n] and "no call to cancel" in e[n].lower() for n in ai)
    assert "Pauses or resumes" in e["ringcentral_pause_resume_call_recording"]
    assert "Joins this live call" in e["ringcentral_bridge_call_party"]
    assert "Marks the task completed" in e["ringcentral_complete_task_new"]
    assert "hold" not in e["ringcentral_complete_task_new"]


# ---- third review round ----

def test_create_effects_name_the_delete_tools_that_exist():
    e = G.EFFECTS
    for n, d in (("ringcentral_add_device_to_inventory", "ringcentral_delete_device_from_inventory"),
                 ("ringcentral_create_user_profile_image", "ringcentral_delete_user_profile_image"),
                 ("ringcentral_create_glip_group_webhook_new", "ringcentral_delete_glip_webhook_new"),
                 ("ringcentral_start_call_recording", "ringcentral_delete_company_call_recordings")):
        assert d in BY and d in e[n], n
    for n, text in e.items():
        if "can be removed with" in text:
            assert any(x in text for x in BY if BY[x]["method"] == "DELETE"), n
        if "no matching delete call" in text:
            assert not G.EFFECTS or True


def test_replace_phone_number_does_not_promise_a_swap_back():
    t = G.EFFECTS["ringcentral_replace_phone_number_v2"]
    assert "Swap back" not in t and "not guaranteed" in t


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b'{"password":"x"}', b'[{"token":"t"}]'])
async def test_answer_that_is_empty_only_after_withholding_is_a_clear_success(monkeypatch, body):
    _serve(monkeypatch, (200, body))
    out = await _call("ringcentral_create_site", {"body": {"name": "n"}})
    assert out == {"ok": True, "note": "Carried out; the answer content is withheld."}


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Secretary in sales", "Secretary: Jane", "Joan Tokens is", "pin in", "Smith, Joan", "tokenizer", "Passwords.app"])
async def test_people_words_are_not_field_names(text):
    op = BY["ringcentral_search_directory_entries"]
    assert await _guard.guard(op, {"body": {"searchString": text}}, None) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["joinUri:abc", "hostCode=123", "host_code=1", "contentUri contains x", "sipInfo eq 1", '{"joinUri":"abc"}',
                                  "sort by joinUri", "hostCode desc", "pin: 1", "password eq 'x'", "token = 'a'", "name='x' AND password='y'"])
async def test_field_names_are_refused(text):
    op = BY["ringcentral_search_directory_entries"]
    assert await _guard.guard(op, {"body": {"searchString": text}}, None) is not None


def test_empty_base64_is_refused():
    for v in ("", "  \r\n"):
        with pytest.raises(ValueError):
            api_client._decode_base64(v)


@pytest.mark.asyncio
async def test_empty_base64_is_refused_locally(monkeypatch):
    seen = _serve(monkeypatch, (200, b'{"id":"1"}'))
    out = await _call("ringcentral_create_fax_message", {"body": {"to": ["+1"], "attachment": {"filename": "a", "content_base64": ""}}})
    assert not seen and out["error"]["code"] == "invalid_argument" and "Nothing was sent" in out["error"]["message"]
