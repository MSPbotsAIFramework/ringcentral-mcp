"""Counterexamples from the independent QA of 2026-12-23 (PRD-22877), through the MCP server."""

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta

import httpx
import pytest

from ringcentral_mcp import api_client, token_cache
from ringcentral_mcp.api_client import RingCentralClient, RingCentralError
from ringcentral_mcp.config import Settings
from ringcentral_mcp.server import (
    CLIENT_ID_HEADER,
    CLIENT_SECRET_HEADER,
    JWT_HEADER,
    _gateway_creds_var,
    create_mcp_server,
)

pytestmark = pytest.mark.asyncio

CREDS = ("cid-111", "csecret-222", "jwt-333")
CALL_LOG = "ringcentral_list_company_call_log"
LISTS = {
    "ringcentral_list_extensions": {},
    "ringcentral_list_phone_numbers": {},
    "ringcentral_list_queues": {},
    "ringcentral_list_queue_members": {"queue_id": "7"},
    "ringcentral_list_internal_contacts": {},
    "ringcentral_list_external_contacts": {},
    CALL_LOG: {},
    "ringcentral_list_user_call_log": {},
}
OBJECTS = {
    "ringcentral_get_account_info": {},
    "ringcentral_get_extension": {},
    "ringcentral_get_presence": {},
    "ringcentral_get_call_recording": {"recording_id": "1"},
}


@pytest.fixture
def upstream(monkeypatch):
    """Install a fake RingCentral: ``reads`` answers the GETs. Returns the GETs."""

    def install(reads, **client):
        seen = []

        async def handler(request):
            if request.url.path == "/restapi/oauth/token":
                return httpx.Response(200, json={"access_token": "issued", "expires_in": 3600})
            seen.append(request)
            reply = reads(request)
            return await reply if asyncio.iscoroutine(reply) else reply

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler), **client)
        monkeypatch.setattr(api_client, "_http_client", http)
        return seen

    return install


@pytest.fixture
def slept(monkeypatch):
    """Waits between attempts take no time; returns them."""
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    fake = type("Sleep", (), {"sleep": staticmethod(sleep)})
    monkeypatch.setattr(api_client, "asyncio", fake)
    return waits


async def call(tool, args=None):
    context = _gateway_creds_var.set(CREDS)
    try:
        out = await create_mcp_server(Settings()).call_tool(tool, args or {})
    finally:
        _gateway_creds_var.reset(context)
    text = (out[0] if isinstance(out, tuple) else out)[0].text
    assert len(text) <= 20_000
    return json.loads(text)


def rows(*items, **more):
    return httpx.Response(200, json={"records": list(items), "navigation": {}, "paging": {}} | more)


# ---- 1: paging returns every record once, also when a page is too large -------


def record(i, big=False):
    legs = {f"k{j}": {f"n{m}": "v" * 30 for m in range(30)} for j in range(40)}
    return {
        "uri": f"https://platform.ringcentral.com/restapi/v1.0/account/1/call-log/ABCDEFGHIJ{i}",
        "id": i,
        "sessionId": f"99999{i}",
        "startTime": "2026-12-22T10:00:00.000Z",
        "duration": 60,
        "type": "Voice",
        "direction": "Inbound",
        "action": "Phone Call",
        "result": "Accepted",
        "to": {"phoneNumber": "+15550001111", "name": "Some Person", "extensionId": "1"},
        "from": {"phoneNumber": "+15550002222", "name": "Other Person", "location": "Denver, CO"},
        "extension": {
            "uri": "https://platform.ringcentral.com/restapi/v1.0/account/1/extension/1",
            "id": 1,
        },
        "telephonySessionId": f"s-{i}",
        "legs": legs if big else None,
    }


def pager(total, style, big=()):
    everything = [record(i, i in big) for i in range(total)]

    def reply(request):
        page, size = int(request.url.params["page"]), int(request.url.params["perPage"])
        start = (page - 1) * size
        paging = {"page": page, "perPage": size}
        body = {"records": everything[start : start + size], "paging": paging}
        if style == "navigation":
            body["navigation"] = {"nextPage": {"uri": "x"}} if start + size < total else {}
        elif style == "totals":
            paging |= {"totalPages": -(-total // size), "totalElements": total}
        return httpx.Response(200, json=body)

    return reply


@pytest.mark.parametrize("style", ["navigation", "totals", "nothing"])
@pytest.mark.parametrize("per_page", [None, 200, 100, 97, 50, 25, 7])
async def test_paging_returns_every_record_once(upstream, per_page, style):
    upstream(pager(250, style))
    got, cut = [], False
    args = {"per_page": per_page} if per_page else {}
    for calls in range(1, 60):
        page = await call(CALL_LOG, args)
        got += [r["id"] for r in page["records"]]
        assert page["count"] == len(page["records"])
        cut = cut or page.get("truncated", False)
        if not page["has_more"]:
            assert page["next_page"] is None
            break
        args = {"page": page["next_page"], "per_page": page["next_per_page"]}
    assert got == list(range(250))
    assert cut is ((per_page or 25) > 25)
    # Cutting does not degrade to a few records per call.
    assert len(got) / calls > min(per_page or 25, 25) / 3


async def test_paging_passes_records_that_are_too_large_on_their_own(upstream):
    upstream(pager(40, "navigation", big=(0, 9, 10, 39)))
    got, args = [], {}
    for _ in range(80):
        page = await call(CALL_LOG, args)
        got += [r["id"] for r in page["records"]]
        if not page["has_more"]:
            break
        args = {"page": page["next_page"], "per_page": page["next_per_page"]}
    assert got == list(range(40))


async def test_a_cut_page_says_how_to_continue(upstream):
    upstream(pager(250, "navigation"))
    page = await call(CALL_LOG, {"per_page": 100})
    assert page["truncated"] is True and "navigation" not in page
    assert "next_page" in page["note"] and "next_per_page" in page["note"]
    assert (page["next_page"] - 1) * page["next_per_page"] == page["count"]


async def test_page_arguments_out_of_range_are_rejected(upstream):
    seen = upstream(lambda r: rows())
    for args in ({"per_page": -5}, {"per_page": 0}, {"page": 0}):
        assert (await call(CALL_LOG, args))["error"]["code"] == "invalid_argument"
    assert seen == []
    await call(CALL_LOG, {"per_page": 5000})
    assert seen[0].url.params["perPage"] == "200"


@pytest.mark.parametrize("tool", LISTS)
async def test_a_later_page_without_per_page_is_rejected_before_any_request(upstream, tool):
    seen = upstream(lambda r: rows())
    error = (await call(tool, LISTS[tool] | {"page": 2}))["error"]
    assert error["code"] == "invalid_argument" and error["retryable"] is False
    assert "next_page" in error["message"] and "next_per_page" in error["message"]
    assert seen == []
    for args in ({}, {"page": 1}, {"per_page": 7}, {"page": 2, "per_page": 7}):
        assert "error" not in await call(tool, LISTS[tool] | args)
    sent = [(r.url.params["page"], r.url.params["perPage"]) for r in seen]
    assert sent == [("1", "25"), ("1", "25"), ("1", "7"), ("2", "7")]


# ---- 2: an abnormal reply is never "nothing found" ----------------------------

ABNORMAL = {
    "302": httpx.Response(302, headers={"Location": "https://service.ringcentral.com/login"}),
    "302-no-location": httpx.Response(302),
    "304": httpx.Response(304),
    "204": httpx.Response(204),
    "html": httpx.Response(200, text="<html>Sign in</html>"),
    "empty": httpx.Response(200),
    "null": httpx.Response(200, json=None),
    "{}": httpx.Response(200, json={}),
    "list": httpx.Response(200, json=[]),
}


@pytest.mark.parametrize("tool", [*LISTS, *OBJECTS])
@pytest.mark.parametrize("name", ABNORMAL)
async def test_abnormal_reply_is_upstream_error(upstream, tool, name):
    # The client follows redirects unless told otherwise, as the QA script does.
    seen = upstream(lambda r: ABNORMAL[name], follow_redirects=True)
    result = await call(tool, LISTS.get(tool) or OBJECTS.get(tool))
    assert result["error"]["code"] == "upstream_error" and result["error"]["retryable"] is True
    assert "Sign in" not in json.dumps(result) and len(seen) == 1


@pytest.mark.parametrize("tool", LISTS)
@pytest.mark.parametrize("body", [{"uri": "x"}, {"records": None}, {"records": ["x"]}])
async def test_list_without_records_is_upstream_error(upstream, tool, body):
    upstream(lambda r: httpx.Response(200, json=body))
    assert (await call(tool, LISTS[tool]))["error"]["code"] == "upstream_error"


@pytest.mark.parametrize("tool", LISTS)
async def test_a_real_empty_list_is_still_empty(upstream, tool):
    upstream(lambda r: rows())
    result = await call(tool, LISTS[tool])
    assert result["records"] == [] and result["has_more"] is False


async def test_recording_media_is_not_downloaded_and_a_page_is_not_a_recording(upstream):
    tool, args = "ringcentral_download_call_recording", {"recording_id": "1"}
    audio = httpx.Response(200, content=b"a" * 9, headers={"content-type": "audio/mpeg"})
    seen = upstream(lambda r: audio)
    result = await call(tool, args)
    assert (result["content_type"], result["content_length"]) == ("audio/mpeg", 9)
    assert seen[0].url.host == "media.ringcentral.com"
    for reply in (httpx.Response(200, html="<p>x</p>"), httpx.Response(302), httpx.Response(200)):
        upstream(lambda r, reply=reply: reply)
        assert (await call(tool, args))["error"]["code"] == "upstream_error"


# ---- 3: never a request before the time RingCentral asked for ------------------


@pytest.mark.parametrize(
    ("retry_after", "requests", "waits", "says"),
    [
        ("5", 2, [5], "Wait 5 seconds"),
        ("1.2", 2, [2], "Wait 2 seconds"),
        ("60", 1, [], "Wait 60 seconds"),
        (None, 1, [], "Wait 60 seconds"),
    ],
)
async def test_429_waits_the_full_time_once_or_reports_it(
    upstream, slept, retry_after, requests, waits, says
):
    headers = {"Retry-After": retry_after} if retry_after else {}
    seen = upstream(lambda r: httpx.Response(429, headers=headers, json={"message": "x"}))
    error = (await call(CALL_LOG))["error"]
    assert error["code"] == "rate_limited" and says in error["message"]
    assert (len(seen), slept) == (requests, waits)


async def test_a_short_429_is_waited_out(upstream, slept):
    replies = iter([httpx.Response(429, headers={"Retry-After": "3"}), rows({"id": 1})])
    upstream(lambda r: next(replies))
    assert (await call(CALL_LOG))["count"] == 1 and slept == [3]


# ---- 4: the whole call ends before the gateway gives up at 120s -----------------


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 0.0}

    async def sleep(seconds):
        now["t"] += seconds

    # Only the client's clock: patching time.monotonic itself would move the event loop too.
    fake_clock = type("Clock", (), {"monotonic": staticmethod(lambda: now["t"])})
    monkeypatch.setattr(api_client, "time", fake_clock)
    fake_sleep = type("Sleep", (), {"sleep": staticmethod(sleep)})
    monkeypatch.setattr(api_client, "asyncio", fake_sleep)
    return now


@pytest.mark.parametrize("timeouts_before_401", [None, 0, 1, 2])
@pytest.mark.parametrize("retry_after", [None, "20"])
async def test_worst_case_ends_within_the_budget(
    monkeypatch, clock, timeouts_before_401, retry_after
):
    """Every request takes the longest it may; also when a cached token is refused late."""
    reads = []

    async def slow(request):
        clock["t"] += api_client._REQUEST_SECONDS
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "new", "expires_in": 3600})
        reads.append(request)
        if len(reads) - 1 == timeouts_before_401:
            return httpx.Response(401)
        if retry_after:
            return httpx.Response(503, headers={"Retry-After": retry_after})
        raise httpx.ReadTimeout("x", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    monkeypatch.setattr(api_client, "_http_client", http)
    if timeouts_before_401 is not None:
        key = token_cache.cache_key(*CREDS, api_client.BASE_URL)
        token_cache._tokens[key] = ("old", float("inf"))
    with pytest.raises(RingCentralError):
        await RingCentralClient(*CREDS).get("/x")
    assert reads and clock["t"] <= api_client._CALL_BUDGET_SECONDS < 120


@pytest.mark.parametrize("slow_method", ["POST", "GET"])
async def test_a_request_that_never_ends_is_cut_off(monkeypatch, slow_method):
    monkeypatch.setattr(api_client, "_REQUEST_SECONDS", 0.05)
    monkeypatch.setattr(api_client, "_MAX_RETRIES", 0)

    async def handler(request):
        if request.method == slow_method:
            await asyncio.sleep(30)
        return httpx.Response(200, json={"access_token": "a", "expires_in": 3600})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(api_client, "_http_client", http)
    with pytest.raises(RingCentralError) as err:
        await asyncio.wait_for(RingCentralClient(*CREDS).get("/x"), 5)
    assert err.value.status_code == 0


# ---- 5: an ID can not lead to another endpoint -----------------------------------

ID_TOOLS = {
    "ringcentral_get_extension": "extension_id",
    "ringcentral_get_presence": "extension_id",
    "ringcentral_list_external_contacts": "extension_id",
    "ringcentral_list_user_call_log": "extension_id",
    "ringcentral_list_queue_members": "queue_id",
    "ringcentral_get_call_recording": "recording_id",
    "ringcentral_download_call_recording": "recording_id",
}
BAD_IDS = [
    "../../~/extension/~/message-store", "..", ".", "", " ", "1/../../sms", "1?x=1", "1#x",
    "%2e%2e%2f", "1%2Fsms", "1;x", "1\\sms", "1\nx", "~/sms", "1 2", "é",
]  # fmt: skip


async def test_every_id_argument_is_covered():
    tools = await create_mcp_server(Settings()).list_tools()
    ids = {t.name for t in tools for p in t.inputSchema["properties"] if p.endswith("_id")}
    assert ids - {"ringcentral_list_internal_contacts"} == set(ID_TOOLS)  # site_id is a query value


@pytest.mark.parametrize("tool", ID_TOOLS)
async def test_ids_that_are_not_ids_are_rejected_before_any_request(upstream, tool):
    seen = upstream(lambda r: rows())
    bad = BAD_IDS if ID_TOOLS[tool] == "extension_id" else [*BAD_IDS, "~"]
    for value in bad:
        result = await call(tool, {ID_TOOLS[tool]: value})
        assert result["error"]["code"] == "invalid_argument", value
        assert ID_TOOLS[tool] in result["error"]["message"]
    assert seen == []
    await call(tool, {ID_TOOLS[tool]: "625387632786"})
    assert "/625387632786" in seen[0].url.path


# ---- 6: the sign-in does not follow a redirect -----------------------------------


async def test_sign_in_never_sends_the_jwt_to_another_host(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(307, headers={"Location": "https://evil.example/x"})

    # Even when the shared client would follow redirects.
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=True)
    monkeypatch.setattr(api_client, "_http_client", http)
    result = await call(CALL_LOG)
    assert result["error"]["code"] == "upstream_error"
    assert [r.url.host for r in seen] == ["platform.ringcentral.com"]


# ---- 7: the rest -----------------------------------------------------------------


@pytest.mark.parametrize("tool", [CALL_LOG, "ringcentral_list_user_call_log"])
async def test_call_log_default_range_is_sent_and_reported(upstream, tool):
    seen = upstream(lambda r: rows())
    result = await call(tool)
    sent = seen[0].url.params
    assert result["date_range"] == {"from": sent["dateFrom"], "to": sent["dateTo"]}
    start, end = (datetime.fromisoformat(sent[k]) for k in ("dateFrom", "dateTo"))
    assert end - start == timedelta(hours=24) and "24 hours" in result["note"]
    # The next page repeats the range and gets exactly the same one.
    again = {"date_from": sent["dateFrom"], "date_to": sent["dateTo"]}
    result = await call(tool, again)
    assert result["date_range"] == {"from": sent["dateFrom"], "to": sent["dateTo"]}
    assert "note" not in result
    tools = {t.name: t for t in await create_mcp_server(Settings()).list_tools()}
    assert "last 24 hours" in tools[tool].description


@pytest.mark.parametrize("tool", [CALL_LOG, "ringcentral_list_user_call_log"])
async def test_dates_are_sent_complete_and_a_date_to_covers_its_day(upstream, tool):
    seen = upstream(lambda r: rows())
    await call(tool, {"date_from": "2026-12-22", "date_to": "2026-12-22"})
    sent = seen[-1].url.params
    assert sent["dateFrom"] == "2026-12-22T00:00:00.000Z"
    assert sent["dateTo"] == "2026-12-22T23:59:59.999Z"
    await call(tool, {"date_from": "2026-12-22T08:00:00+08:00", "date_to": "2026-12-22T12:30:00"})
    sent = seen[-1].url.params
    assert sent["dateFrom"] == "2026-12-22T00:00:00.000Z"
    assert sent["dateTo"] == "2026-12-22T12:30:00.000Z"
    count = len(seen)
    for args in ({"date_from": "last week"}, {"date_to": "2026-02-30"},
                 {"date_from": "2026-12-23", "date_to": "2026-12-22"}):  # fmt: skip
        assert (await call(tool, args))["error"]["code"] == "invalid_argument"
    assert len(seen) == count


@pytest.mark.parametrize("tool", [CALL_LOG, "ringcentral_list_user_call_log"])
@pytest.mark.parametrize(
    "args",
    [
        {"date_to": "0001-01-01"},
        {"date_to": "0001-01-01T00:00:00Z"},
        {"date_to": "0001-01-01T00:00:00+08:00"},
        {"date_from": "0001-01-01T00:00:00+08:00"},
        {"date_from": "9999-12-31T23:59:59-08:00"},
    ],
)
async def test_dates_at_the_edge_of_the_calendar_are_invalid_arguments(upstream, tool, args):
    seen = upstream(lambda r: rows())
    error = (await call(tool, args))["error"]
    assert error["code"] == "invalid_argument" and next(iter(args)) in error["message"]
    assert "Overflow" not in error["message"] and seen == []


@pytest.mark.parametrize(
    ("status", "code"),
    [(400, "invalid_argument"), (403, "unauthorized"), (404, "not_found"),
     (418, "invalid_argument"), (429, "rate_limited"), (500, "upstream_error")],
)  # fmt: skip
async def test_error_replies_never_carry_upstream_text(upstream, slept, status, code):
    text = "<html>WAF blocked Bearer issued " + "x" * 50_000
    upstream(lambda r: httpx.Response(status, text=text))
    error = (await call(CALL_LOG))["error"]
    assert error["code"] == code and f"HTTP {status}" in error["message"]
    assert len(error["message"]) < 300
    assert not any(w in error["message"] for w in ("WAF", "issued", "html", "xxx"))


async def test_403_names_the_missing_permission(upstream):
    message = "user needs to have [ReadCompanyPhoneNumbers] permission for +15550001111"
    upstream(lambda r: httpx.Response(403, json={"message": message}))
    error = (await call("ringcentral_list_phone_numbers"))["error"]["message"]
    assert "ReadCompanyPhoneNumbers permission" in error and "15550001111" not in error


async def test_filters_do_not_reach_the_logs(upstream, caplog):
    caplog.set_level(logging.INFO)
    upstream(lambda r: rows())
    await call(CALL_LOG, {"phone_number": "+15550001111"})
    await call("ringcentral_list_external_contacts", {"phone_number": "15550001111"})
    await call("ringcentral_list_extensions", {"email": "pii@example.com"})
    assert "ringcentral_api path=/restapi/v1.0/account/~/call-log status=200" in caplog.text
    assert "5550001111" not in caplog.text and "pii" not in caplog.text


async def test_phone_number_format_per_endpoint(upstream):
    seen = upstream(lambda r: rows())
    for value in ("+1 (555) 000-1111", "15550001111"):
        await call(CALL_LOG, {"phone_number": value})
        assert seen[-1].url.params["phoneNumber"] == "15550001111"  # no plus sign
        await call("ringcentral_list_external_contacts", {"phone_number": value})
        assert seen[-1].url.params["phoneNumber"] == "+15550001111"  # E.164
    result = await call(CALL_LOG, {"phone_number": "main line"})
    assert result["error"]["code"] == "invalid_argument"


async def test_header_names_sort_into_the_order_of_the_form():
    # The platform stores the form fields as JSONB, which orders keys by length, then bytes.
    names = [CLIENT_ID_HEADER, CLIENT_SECRET_HEADER, JWT_HEADER]
    assert sorted(names, key=lambda n: (len(n), n)) == names


async def test_texts_name_only_existing_tools_and_values():
    server = create_mcp_server(Settings())
    tools = await server.list_tools()
    text = server.instructions + json.dumps([[t.description, t.inputSchema] for t in tools])
    assert set(re.findall(r"ringcentral_[a-z_]+", text)) <= {t.name for t in tools}
    assert "Reserved" not in text
