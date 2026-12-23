"""Access token cache of the JWT path: reuse, isolation, expiry, 401 and concurrency."""

import asyncio
import base64
import logging
from urllib.parse import parse_qs

import httpx
import pytest
from starlette.testclient import TestClient

from ringcentral_mcp import api_client, token_cache
from ringcentral_mcp.__main__ import _build_http_app
from ringcentral_mcp.api_client import RingCentralClient, RingCentralError
from ringcentral_mcp.config import Settings
from ringcentral_mcp.server import (
    CLIENT_ID_HEADER,
    CLIENT_SECRET_HEADER,
    JWT_HEADER,
    create_mcp_server,
)

A = ("cid", "secret-a", "jwt-a")


class RingCentral:
    """Fake API. Each sign-in issues a new token that remembers the credentials used."""

    def __init__(self, expires_in=3600, sign_in_status=200):
        self.expires_in = expires_in
        self.sign_in_status = sign_in_status
        self.issued: dict[str, tuple] = {}
        self.revoked: set[str] = set()
        self.sign_ins = 0
        self.reads: list[tuple] = []  # credentials behind the token of each accepted read

    async def __call__(self, request):
        await asyncio.sleep(0)
        if request.method == "POST":
            self.sign_ins += 1
            token = f"issued-{self.sign_ins}"  # before the await: every sign-in is distinct
            await asyncio.sleep(0.01)
            if self.sign_in_status != 200:
                return httpx.Response(self.sign_in_status, json={"error": "invalid_grant"})
            basic = request.headers["Authorization"].removeprefix("Basic ")
            client_id, secret = base64.b64decode(basic).decode().split(":")
            jwt = parse_qs(request.content.decode())["assertion"][0]
            self.issued[token] = (client_id, secret, jwt)
            body = {"access_token": token}
            if self.expires_in is not None:
                body["expires_in"] = self.expires_in
            return httpx.Response(200, json=body)
        token = request.headers["Authorization"].removeprefix("Bearer ")
        if token in self.revoked:
            return httpx.Response(401, json={"message": f"bad token {token}"})
        self.reads.append(self.issued[token])
        return httpx.Response(200, json={"jwt": self.issued[token][2]})


@pytest.fixture
def use(monkeypatch):
    def install(fake):
        http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
        monkeypatch.setattr(api_client, "_http_client", http)
        return fake

    return install


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(token_cache, "_clock", lambda: now[0])
    return now


async def read(creds=A):
    # A new client per call, as the server does for every tool call.
    return (await RingCentralClient(*creds).get("/x"))["jwt"]


def test_twenty_calls_through_the_server_sign_in_once(use):
    fake = use(RingCentral())
    settings = Settings()
    headers = {"Accept": "application/json, text/event-stream"}
    headers |= dict(zip((CLIENT_ID_HEADER, CLIENT_SECRET_HEADER, JWT_HEADER), A, strict=True))
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "ringcentral_get_account_info", "arguments": {}},
    }
    with TestClient(_build_http_app(create_mcp_server(settings), settings)) as client:
        for _ in range(20):
            assert "jwt-a" in client.post("/mcp", json=call, headers=headers).text
    assert fake.sign_ins == 1 and len(fake.reads) == 20


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other",
    [("cid", "secret-a", "jwt-b"), ("cid", "secret-b", "jwt-a"), ("cid2", "secret-a", "jwt-a")],
)
async def test_any_different_credential_never_gets_the_cached_token(use, other):
    fake = use(RingCentral())
    for creds in (A, other, A, other):
        await read(creds)
    assert fake.reads == [A, other, A, other] and fake.sign_ins == 2


@pytest.mark.asyncio
async def test_two_customers_with_one_client_id_stay_apart_when_concurrent(use):
    fake = use(RingCentral())
    b = ("cid", "secret-a", "jwt-b")
    got = await asyncio.gather(*(read(c) for c in (A, b) * 10))
    assert got == ["jwt-a", "jwt-b"] * 10 and fake.sign_ins == 2


@pytest.mark.asyncio
async def test_wrong_secret_does_not_reuse_a_good_token(use):
    fake = use(RingCentral())
    await read()
    fake.sign_in_status = 400
    with pytest.raises(RingCentralError):
        await read(("cid", "wrong", "jwt-a"))
    assert await read() == "jwt-a"


def test_key_is_a_hash_that_covers_the_server_and_field_boundaries():
    key = token_cache.cache_key("cid", "secret-a", "jwt-a", "https://one")
    assert len(key) == 64 and not any(v in key for v in A)
    assert key != token_cache.cache_key("cid", "secret-a", "jwt-a", "https://two")
    assert token_cache.cache_key("ab", "c") != token_cache.cache_key("a", "bc")


@pytest.mark.asyncio
async def test_token_is_replaced_before_it_expires(use, clock):
    fake = use(RingCentral(expires_in=3600))
    await read()
    clock[0] += 3600 - token_cache.SAFETY_MARGIN_SECONDS - 1
    await read()
    assert fake.sign_ins == 1
    clock[0] += 1
    await read()
    assert fake.sign_ins == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("expires_in", [None, "soon", "nan", 0, -5, 120])
async def test_token_without_a_usable_lifetime_is_not_kept(use, expires_in):
    fake = use(RingCentral(expires_in=expires_in))
    await read()
    await read()
    assert fake.sign_ins == 2 and token_cache._tokens == {}


@pytest.mark.asyncio
async def test_401_with_cached_token_signs_in_again_and_retries_once(use):
    fake = use(RingCentral())
    await read()
    fake.revoked.add("issued-1")
    assert await read() == "jwt-a"
    assert fake.sign_ins == 2
    await read()
    assert fake.sign_ins == 2  # the new token is cached


@pytest.mark.asyncio
async def test_concurrent_401s_share_one_new_sign_in(use):
    fake = use(RingCentral())
    await read()
    fake.revoked.add("issued-1")
    assert await asyncio.gather(*(read() for _ in range(10))) == ["jwt-a"] * 10
    assert fake.sign_ins == 2


@pytest.mark.asyncio
async def test_second_401_is_reported_without_another_sign_in(use):
    fake = use(RingCentral())
    await read()
    fake.revoked |= {"issued-1", "issued-2"}
    with pytest.raises(RingCentralError) as err:
        await read()
    assert err.value.status_code == 401 and "issued" not in err.value.message
    assert fake.sign_ins == 2 and token_cache._tokens == {}


@pytest.mark.asyncio
async def test_concurrent_calls_sign_in_once(use):
    fake = use(RingCentral())
    await asyncio.gather(*(read() for _ in range(20)))
    assert fake.sign_ins == 1 and len(fake.reads) == 20


@pytest.mark.asyncio
async def test_failed_sign_in_is_shared_by_waiters_but_not_cached(use):
    fake = use(RingCentral(sign_in_status=400))
    results = await asyncio.gather(*(read() for _ in range(5)), return_exceptions=True)
    assert all(isinstance(r, RingCentralError) and r.status_code == 401 for r in results)
    assert len({id(r) for r in results}) == 5
    assert fake.sign_ins == 1 and token_cache._tokens == {} and token_cache._pending == {}
    fake.sign_in_status = 200
    assert await read() == "jwt-a"


@pytest.mark.asyncio
async def test_one_caller_leaving_does_not_break_the_others(use):
    fake = use(RingCentral())
    first = asyncio.create_task(read())
    second = asyncio.create_task(read())
    await asyncio.sleep(0.003)
    first.cancel()
    assert await second == "jwt-a"
    assert fake.sign_ins == 1


@pytest.mark.asyncio
async def test_number_of_entries_is_capped(use, monkeypatch):
    use(RingCentral())
    monkeypatch.setattr(token_cache, "MAX_ENTRIES", 3)
    for n in range(5):
        await read(("cid", "s", f"jwt-{n}"))
    assert len(token_cache._tokens) == 3


@pytest.mark.asyncio
async def test_nothing_secret_is_logged_or_kept_besides_the_token(use, caplog):
    caplog.set_level(logging.DEBUG)
    use(RingCentral())
    await read()
    await read()
    assert not any(v in caplog.text for v in ("secret-a", "jwt-a", "issued-1"))
    assert not any(v in repr(token_cache._tokens) for v in ("secret-a", "jwt-a"))


@pytest.mark.asyncio
async def test_access_token_header_path_is_not_cached(use):
    fake = use(RingCentral())
    fake.issued["oauth"] = A
    await RingCentralClient(access_token="oauth").get("/x")
    assert fake.sign_ins == 0 and token_cache._tokens == {}
