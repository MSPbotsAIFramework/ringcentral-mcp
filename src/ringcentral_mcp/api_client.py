import asyncio
import base64
import json
import logging
import math
import re
import time
from asyncio import timeout
from dataclasses import dataclass
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.parse import unquote, urlparse

import httpx

from . import token_cache
from ._json import error_envelope

logger = logging.getLogger("ringcentral_mcp.api")

BASE_URL = "https://platform.ringcentral.com"
MEDIA_BASE_URL = "https://media.ringcentral.com"
TOKEN_URL = f"{BASE_URL}/restapi/oauth/token"
JWT_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:jwt-bearer"
_ALLOWED_HOST_SUFFIX = "ringcentral.com"
RECONNECT_MESSAGE = (
    "RingCentral connection expired or was revoked; reconnect RingCentral in MSPbots Connect."
)
TOKEN_REFUSED_MESSAGE = (
    "RingCentral accepted the sign-in but refused the request (HTTP 401). Ask the user to check "
    "that the RingCentral user who created the JWT is active and the app is enabled."
)


def resolve_server(server: str | None) -> tuple[str, str]:
    """Validate the X-RingCentral-Server value; return (api_base, media_base).

    The bearer token is sent to this host, so only https ringcentral.com hosts
    (and subdomains, e.g. the developer sandbox) are accepted (PRD-22877).
    """
    if not server:
        return BASE_URL, MEDIA_BASE_URL
    parsed = urlparse(server.strip())
    try:
        port = parsed.port
    except ValueError:
        port = -1
    host = (parsed.hostname or "").lower()
    ok_host = host == _ALLOWED_HOST_SUFFIX or host.endswith("." + _ALLOWED_HOST_SUFFIX)
    if (
        parsed.scheme != "https"
        or not ok_host
        or port not in (None, 443)
        or parsed.username
        or parsed.password
    ):
        raise RingCentralError(400, "X-RingCentral-Server must be an https ringcentral.com host.")
    media_host = "media." + host[len("platform.") :] if host.startswith("platform.") else host
    return f"https://{host}", f"https://{media_host}"


_TIMEOUT = httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=5.0)
_MAX_RETRIES = 2
# A wait asked for by the API (Retry-After) up to this long is waited out once, in full; a longer
# one is reported at once. No request is ever sent before that time is over: RingCentral restarts
# the waiting period with every request it gets while limiting.
_MAX_WAIT_SECONDS = 20
# Hard limit for one HTTP request, start to end (the httpx read timeout only limits the gap
# between two chunks).
_REQUEST_SECONDS = 35.0
# Whole-call budget: sign-in, every attempt and the waits between them. The gateway times a tool
# call out at 120s. A retry starts only when it would still end inside the budget.
_CALL_BUDGET_SECONDS = 110.0

DEFAULT_PER_PAGE = 25
MAX_PER_PAGE = 200

# One shared connection pool for the process lifetime. No credentials are
# ever stored on it — client_id/client_secret/jwt are passed per-request via
# headers supplied by the gateway middleware (see server.py's contextvar-based
# credential isolation, which is what actually keeps tenants apart), so
# sharing this pool across tenants/requests is safe.
_http_client: httpx.AsyncClient | None = None


class _RejectAllCookies(DefaultCookiePolicy):
    """Never store or send a cookie: the HTTP client is shared by every tenant."""

    def set_ok(self, cookie, request) -> bool:
        return False

    def return_ok(self, cookie, request) -> bool:
        return False


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None:
        _http_client = httpx.AsyncClient(
            cookies=CookieJar(policy=_RejectAllCookies()), timeout=_TIMEOUT
        )
    return _http_client


# status_code -> (error code, retryable). status_code 0 means a network/
# connection-level failure (no response at all).
_STATUS_TO_CODE: dict[int, tuple[str, bool]] = {
    0: ("upstream_error", True),
    400: ("invalid_argument", False),
    401: ("unauthorized", False),
    403: ("unauthorized", False),
    404: ("not_found", False),
    422: ("invalid_argument", False),
    429: ("rate_limited", True),
}


def _classify(status_code: int) -> tuple[str, bool]:
    if status_code in _STATUS_TO_CODE:
        return _STATUS_TO_CODE[status_code]
    if status_code >= 500:
        return "upstream_error", True
    return "invalid_argument", False


class RingCentralError(Exception):
    """``write`` marks a failed change: it is never reported as retryable (except a 429)."""

    def __init__(
        self, status_code: int, message: str, *, write: bool = False, refused: bool | None = None
    ):
        self.status_code = status_code
        self.message = message
        self.write = write
        # True when RingCentral is known not to have changed anything (a refusal, or never sent)
        self.refused = refused
        super().__init__(f"RingCentral API error {status_code}: {message}")

    @property
    def retryable(self) -> bool:
        return _classify(self.status_code)[1] and (not self.write or self.status_code == 429)

    def to_envelope(self) -> str:
        code, _ = _classify(self.status_code)
        if self.write and self.refused is False:
            code = "upstream_error"  # outcome unknown: not a bad-input error
        return error_envelope(code, self.message, self.retryable)


# Path segments that are secrets themselves (a meeting PIN looks a bridge up): never logged or echoed.
_SECRET_SEGMENT = re.compile(r"(/bridges/pin/(?:pstn|web)/)([^/?#]+)")
# Binary media the generated tools describe (type and size) instead of returning.
_MEDIA_PATH = re.compile(
    r"/(recording/[^/]+/content|greeting/[^/]+/content|ivr-prompts/[^/]+/content"
    r"|message-store/[^/]+/content/[^/]+|profile-image(/[^/]+)?)$"
)
# A change that failed this way never reached RingCentral; any other failure without an answer may have.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _mask(path: str) -> str:
    """The path with secret segments replaced by ***, for logs and messages."""
    return _SECRET_SEGMENT.sub(r"\1***", path)


def _scrub(text: str, path: str) -> str:
    """Remove the secret segments of ``path`` (raw and decoded) from a text taken from an answer."""
    for m in _SECRET_SEGMENT.finditer(path):
        for raw in {m.group(2), unquote(m.group(2))}:
            if raw:
                text = text.replace(raw, "***")
    return text


UNEXPECTED_MESSAGE = (
    "RingCentral returned an unexpected response (HTTP {status}) instead of data. This does not "
    "mean there is nothing. Try again later; if it keeps happening, contact MSPbots support."
)
# Permission names RingCentral puts in a 403. Only these fixed names are repeated to the caller.
_PERMISSIONS = (
    "ReadAccounts",
    "ReadPresence",
    "ReadCallLog",
    "ReadContacts",
    "ReadCallRecording",
    "ReadCompanyInfo",
    "ReadExtensions",
    "ReadCompanyPhoneNumbers",
    "ReadPresenceStatus",
    "FullCompanyCallLog",
    "ReadPersonalContacts",
)

_FIX_CREDENTIALS = "Ask the user to correct the RingCentral credentials in MSPbots."


def _login_error(resp: httpx.Response, oauth_error: Any) -> RingCentralError:
    """Fixed texts only: RingCentral's own message repeats the submitted Client ID."""
    status = resp.status_code
    if status == 429:
        return RingCentralError(
            429,
            "RingCentral is limiting sign-ins (HTTP 429, about 5 per user per minute). "
            f"{_wait_hint(resp)}",
        )
    if oauth_error == "invalid_client":
        return RingCentralError(
            401, f"RingCentral rejected the Client ID or Client Secret. {_FIX_CREDENTIALS}"
        )
    if oauth_error == "invalid_grant":
        return RingCentralError(
            401,
            "RingCentral rejected the JWT credential: it is wrong, expired, revoked, or not "
            f"allowed for this app. {_FIX_CREDENTIALS}",
        )
    if oauth_error == "unauthorized_client":
        return RingCentralError(
            401,
            "This RingCentral app may not sign in with a JWT; its authentication type must be "
            f"JWT auth flow. {_FIX_CREDENTIALS}",
        )
    if status in (400, 401, 403):
        return RingCentralError(
            401, f"RingCentral rejected the sign-in (HTTP {status}). {_FIX_CREDENTIALS}"
        )
    if status >= 500:
        return RingCentralError(status, f"RingCentral sign-in is unavailable (HTTP {status}).")
    return RingCentralError(
        502, f"RingCentral sign-in returned an unexpected response (HTTP {status})."
    )


@dataclass
class Page:
    """One page of a list endpoint, with RingCentral's own paging values."""

    records: list
    page: int
    per_page: int
    total: int | None
    has_more: bool


class RingCentralClient:
    """Async httpx client wrapping the RingCentral REST API.

    Auth: JWT bearer flow (server-to-server, no user browser redirect). A JWT
    credential — issued to a "service user" in the RingCentral admin console —
    is exchanged for a short-lived access token via HTTP Basic Auth of the
    app's client_id/client_secret on POST /restapi/oauth/token. RingCentral
    allows only about 5 exchanges per user per minute, so the access token is
    reused until shortly before it expires (see token_cache.py). The access
    token header (OAuth path) is used as sent and never cached.

    Reuses the module-level connection pool (see _get_http_client) across
    every call made through this instance, rather than opening a new
    connection per request.
    """

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        jwt: str | None = None,
        *,
        access_token: str | None = None,
        server: str | None = None,
    ):
        self._client_id = client_id
        self._client_secret = client_secret
        self._jwt = jwt
        # OAuth path: the gateway supplies an already-issued access token.
        self._access_token = access_token
        self._server = server

    async def _login(self) -> tuple[str, Any]:
        """Exchange the JWT for (access token, expires_in). Sent once, never retried.

        RingCentral allows about 5 token requests per user per minute, and a
        request sent while limited restarts the waiting period.
        """
        basic = base64.b64encode(f"{self._client_id}:{self._client_secret}".encode()).decode()
        try:
            async with timeout(_REQUEST_SECONDS):
                resp = await _get_http_client().request(
                    "POST",
                    TOKEN_URL,
                    headers={
                        "Authorization": f"Basic {basic}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    data={"grant_type": JWT_GRANT_TYPE, "assertion": self._jwt},
                    follow_redirects=False,  # the JWT goes to RingCentral's sign-in host only
                )
        except (httpx.RequestError, TimeoutError) as e:
            logger.info("ringcentral_sign_in status=0 error=%s", type(e).__name__)
            raise RingCentralError(
                0, f"Could not reach RingCentral to sign in: {type(e).__name__}"
            ) from None
        logger.info("ringcentral_sign_in status=%s", resp.status_code)
        try:
            body = resp.json()
        except ValueError:
            body = None
        body = body if isinstance(body, dict) else {}
        if resp.status_code == 200 and body.get("access_token"):
            return body["access_token"], body.get("expires_in")
        raise _login_error(resp, body.get("error"))

    def _clean_params(self, params: dict | None) -> dict:
        if not params:
            return {}
        return {k: v for k, v in params.items() if v is not None}

    async def get(self, path: str, params: dict | None = None) -> dict:
        """One JSON object."""
        body = await self._call(path, params, media=False)
        if not isinstance(body, dict) or not body:
            raise RingCentralError(502, UNEXPECTED_MESSAGE.format(status=200))
        return body

    async def media_info(self, path: str) -> dict:
        """Type and size of a media file; the bytes are not downloaded."""
        return await self._call(path, None, media=True)

    async def list(
        self, path: str, params: dict | None, page: int | None, per_page: int | None
    ) -> Page:
        """One page of a list endpoint: ``{records, paging, navigation}``."""
        if page is not None and page > 1 and per_page is None:
            # The size may have changed since page 1 (a page cut to size), and a page number
            # means another position with another size: guessing would skip records silently.
            raise ValueError(
                f"page={page} also needs per_page: pass both next_page as page and next_per_page "
                "as per_page, exactly as the previous result returned them. If there is no "
                "previous result, start without page."
            )
        query = dict(params or {})
        query["page"] = page or 1
        query["perPage"] = min(per_page or DEFAULT_PER_PAGE, MAX_PER_PAGE)
        body = await self.get(path, query)
        records = body.get("records")
        # Without a list of records this is no answer: it must not read as "nothing found".
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise RingCentralError(502, UNEXPECTED_MESSAGE.format(status=200))
        paging = body.get("paging") if isinstance(body.get("paging"), dict) else {}
        number = _positive(paging.get("page")) or query["page"]
        size = _positive(paging.get("perPage")) or query["perPage"]
        pages, navigation = paging.get("totalPages"), body.get("navigation")
        if isinstance(navigation, dict) and navigation.get("nextPage"):
            more = True
        elif isinstance(pages, int):
            more = number < pages
        elif isinstance(navigation, dict):
            more = False
        else:  # RingCentral did not say; a full page may have a successor
            more = len(records) >= size
        total = paging.get("totalElements")
        return Page(records, number, size, total if isinstance(total, int) else None, more)

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json_body: Any = None,
        form_body: dict | None = None,
        multipart_body: dict | None = None,
        content: Any = None,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
        side_effect: bool = False,
        strict_write: bool = False,
        read_only: bool = False,
        **_unused: Any,
    ) -> Any:
        """Call used by the spec-generated tools.

        A read (GET, or a POST that only queries) is retried like the hand-written tools. A change
        (``strict_write`` or ``side_effect``) is sent once, redirects are not followed, and its
        outcome is worded as it is known.
        """
        method = method.upper()
        # "~" is RingCentral's name for the authorized account / extension.
        path = path.replace("{accountId}", "~").replace("{extensionId}", "~")
        path = path.replace("%2C", ",")  # several IDs in one segment are separated by commas
        try:
            body = self._body_kwargs(json_body, form_body, multipart_body, content, content_type)
        except ValueError:  # base64 that cannot be decoded: nothing was sent
            raise RingCentralError(
                400,
                "A file part's content_base64 is not valid base64. Nothing was sent.",
                write=True,
                refused=True,
            ) from None
        if not (strict_write or side_effect):
            media = method == "GET" and bool(_MEDIA_PATH.search(path))
            return await self._call(
                path, params, media, method=method, body=body, extra=headers, detail=True
            )
        return await self._write(method, path, params, body, headers)

    @staticmethod
    def _body_kwargs(json_body, form_body, multipart_body, content, content_type) -> dict:
        if form_body is not None:
            return {
                "data": {k: v if isinstance(v, str) else json.dumps(v) for k, v in form_body.items()}
            }
        if multipart_body is not None:
            # Every field is a part; arrays repeat the part; file objects carry filename + content.
            parts: list[tuple[str, tuple]] = []
            for key, val in multipart_body.items():
                for item in val if isinstance(val, list) else [val]:
                    if isinstance(item, dict) and "filename" in item and (
                        "content" in item or "content_base64" in item
                    ):
                        raw = (
                            _decode_base64(item["content_base64"])
                            if "content_base64" in item
                            else str(item["content"]).encode()
                        )
                        kind = item.get("content_type") or "application/octet-stream"
                        parts.append((key, (item["filename"], raw, kind)))
                    else:
                        parts.append((key, (None, item if isinstance(item, str) else json.dumps(item))))
            return {"files": parts}
        if content is not None:
            text = content if isinstance(content, (bytes, str)) else json.dumps(content)
            return {"content": text, "_content_type": content_type or "text/plain"}
        if json_body is not None:
            return {"json": json_body}
        return {}

    async def _write_token(self) -> tuple[str, str, str | None]:
        """(token, API base, cache key). Nothing is sent to change anything yet: a failure here is a refusal."""
        try:
            if self._access_token:
                return self._access_token, resolve_server(self._server)[0], None
            key = token_cache.cache_key(self._client_id, self._client_secret, self._jwt, BASE_URL)
            return token_cache.cached(key) or await self._sign_in(key), BASE_URL, key
        except RingCentralError as e:
            raise RingCentralError(
                e.status_code, f"Not carried out: {e.message}", write=True, refused=True
            ) from None

    async def _write(
        self, method: str, path: str, params: dict | None, body: dict, headers: dict | None
    ) -> Any:
        token, base, key = await self._write_token()
        shown = _mask(path)
        send_headers = {**(headers or {}), "Authorization": f"Bearer {token}"}
        body = dict(body)
        if "_content_type" in body:
            send_headers["Content-Type"] = body.pop("_content_type")
        t0 = time.monotonic()
        status = 0
        try:
            try:
                async with timeout(_REQUEST_SECONDS):
                    resp = await _get_http_client().request(
                        method,
                        f"{base}{path}",
                        headers=send_headers,
                        params=self._clean_params(params),
                        follow_redirects=False,
                        **body,
                    )
            except (httpx.RequestError, TimeoutError) as e:
                if isinstance(e, _NOT_SENT):
                    raise RingCentralError(
                        0,
                        "Could not connect to RingCentral. The request was not sent.",
                        write=True,
                        refused=True,
                    ) from None
                raise _unknown(0) from None
            status = resp.status_code
            if status == 429:
                raise RingCentralError(
                    429,
                    "Not carried out: RingCentral is rate limiting (HTTP 429). Nothing was changed. "
                    + _wait_hint(resp),
                    write=True,
                    refused=True,
                )
            if status == 401:
                if key:
                    token_cache.discard(key, token)
                raise RingCentralError(
                    401,
                    (RECONNECT_MESSAGE if self._access_token else TOKEN_REFUSED_MESSAGE)
                    + " Nothing was changed.",
                    write=True,
                    refused=True,
                )
            if status >= 500 or status in (408,) or status < 200 or 300 <= status < 400:
                raise _unknown(status)
            if status >= 400:
                raise RingCentralError(
                    status, _scrub(_vendor_text(resp), path), write=True, refused=True
                )
            if status == 204:
                return {"no_content": True}
            if not resp.content:
                raise _unknown(status)  # an empty answer confirms nothing
            try:
                data = resp.json()
            except ValueError:
                raise _unknown(status) from None
            if not _meaningful(data):  # null, {}, [] or only empty values confirm nothing
                raise _unknown(status)
            return data
        finally:
            logger.info(
                "ringcentral_api method=%s path=%s status=%s ms=%d",
                method,
                shown,
                status,
                (time.monotonic() - t0) * 1000,
            )

    async def _call(
        self,
        path: str,
        params: dict | None,
        media: bool,
        *,
        method: str = "GET",
        body: dict | None = None,
        extra: dict | None = None,
        detail: bool = False,
    ) -> Any:
        started = time.monotonic()
        send = dict(method=method, body=body, extra=extra, detail=detail)
        if self._access_token:
            api_base, media_base = resolve_server(self._server)
            url = f"{media_base if media else api_base}{path}"
            try:
                return await self._read(self._access_token, url, params, media, started, **send)
            except RingCentralError as e:
                if e.status_code == 401:
                    raise RingCentralError(401, RECONNECT_MESSAGE) from None
                raise

        url = f"{MEDIA_BASE_URL if media else BASE_URL}{path}"
        key = token_cache.cache_key(self._client_id, self._client_secret, self._jwt, BASE_URL)
        token = token_cache.cached(key)
        if token:
            try:
                return await self._read(token, url, params, media, started, **send)
            except RingCentralError as e:
                if e.status_code != 401:
                    raise
                # Revoked or expired early: sign in again and retry once (reads only).
                token_cache.discard(key, token)
            if time.monotonic() - started + 2 * _REQUEST_SECONDS > _CALL_BUDGET_SECONDS:
                raise RingCentralError(0, "RingCentral answered too slowly. Try again.")
        token = token_cache.cached(key) or await self._sign_in(key)
        try:
            return await self._read(token, url, params, media, started, **send)
        except RingCentralError as e:
            if e.status_code == 401:
                token_cache.discard(key, token)
                raise RingCentralError(401, TOKEN_REFUSED_MESSAGE) from None
            raise

    async def _sign_in(self, key: str) -> str:
        try:
            return await token_cache.sign_in_once(key, self._login)
        except RingCentralError as e:
            # Callers that waited together share one exception object; give each its own.
            raise RingCentralError(e.status_code, e.message) from None

    async def _read(
        self,
        token: str,
        url: str,
        params: dict | None,
        media: bool,
        started: float,
        *,
        method: str = "GET",
        body: dict | None = None,
        extra: dict | None = None,
        detail: bool = False,
    ) -> Any:
        """GET (or a POST that only queries) with retries. ``started`` is when the whole call began."""
        headers = {**(extra or {}), "Authorization": f"Bearer {token}"}
        path = urlparse(url).path
        shown = _mask(path)
        attempt = 0
        rate_limited = False
        while True:
            t0 = time.monotonic()
            resp: httpx.Response | None = None
            result: Any = None
            error: RingCentralError | None = None
            try:
                async with timeout(_REQUEST_SECONDS):
                    resp, result = await self._send(
                        url, headers, self._clean_params(params), media, method, body
                    )
                status = resp.status_code
            except (httpx.TimeoutException, TimeoutError):
                status, error = 0, RingCentralError(0, "RingCentral did not answer in time.")
            except httpx.RequestError as e:
                status = 0
                error = RingCentralError(0, f"Could not reach RingCentral: {type(e).__name__}")

            # No query string: filters can be phone numbers or email addresses.
            logger.info(
                "ringcentral_api path=%s status=%s ms=%d attempt=%d",
                shown,
                status,
                (time.monotonic() - t0) * 1000,
                attempt,
            )

            # Reads only, so a failure that may pass is retried: 5xx, network, one short 429.
            delay = _retry_delay(status, resp, attempt, rate_limited)
            rate_limited = rate_limited or status == 429
            elapsed = time.monotonic() - started
            if delay is not None and elapsed + delay + _REQUEST_SECONDS <= _CALL_BUDGET_SECONDS:
                attempt += 1
                await asyncio.sleep(delay)
                continue
            if error is not None:
                raise error
            assert resp is not None
            if resp.status_code >= 400:
                text = _error_message(resp)
                if detail and resp.status_code in (400, 404, 409, 422):
                    text += _vendor_reason(resp, path)
                raise RingCentralError(resp.status_code, text)
            if resp.status_code != 200:  # redirects, 204, 304: no data
                raise RingCentralError(502, UNEXPECTED_MESSAGE.format(status=resp.status_code))
            return result if media else _parse_body(resp)

    async def _send(
        self,
        url: str,
        headers: dict,
        params: dict,
        media: bool,
        method: str = "GET",
        body: dict | None = None,
    ) -> tuple[httpx.Response, dict | None]:
        client = _get_http_client()
        if not media:
            resp = await client.request(
                method, url, headers=headers, params=params, follow_redirects=False, **(body or {})
            )
            return resp, None
        async with client.stream(
            "GET", url, headers=headers, params=params, follow_redirects=False
        ) as resp:
            if resp.status_code != 200:
                await resp.aread()
                return resp, None
            return resp, await _media_info(resp)


async def _media_info(resp: httpx.Response) -> dict:
    kind = resp.headers.get("content-type", "")
    if not kind or kind.startswith(("text/", "application/json")):  # a page, not a recording
        raise RingCentralError(502, UNEXPECTED_MESSAGE.format(status=200))
    length = resp.headers.get("content-length", "")
    size = int(length) if length.isdigit() else sum([len(c) async for c in resp.aiter_bytes()])
    return {
        "content_type": kind,
        "content_length": size,
        "note": "Binary media content: this tool returns metadata only, not the raw bytes.",
    }


def _positive(value: Any) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


def _retry_after(resp: httpx.Response | None) -> int | None:
    """Seconds the API asked to wait, rounded up; None when it did not say."""
    try:
        seconds = float(resp.headers.get("Retry-After", "")) if resp is not None else math.nan
    except ValueError:
        return None
    return math.ceil(seconds) if math.isfinite(seconds) and seconds >= 0 else None


def _wait_hint(resp: httpx.Response) -> str:
    wait = _retry_after(resp)
    seconds = 60 if wait is None else wait
    return f"Wait {seconds} seconds before the next call; calling sooner restarts the wait."


def _retry_delay(
    status: int, resp: httpx.Response | None, attempt: int, rate_limited: bool
) -> float | None:
    """Seconds to wait before one more attempt, or None to report the failure now."""
    if attempt >= _MAX_RETRIES or (status == 429 and rate_limited):
        return None
    if status != 429 and status != 0 and status < 500:
        return None
    wait = _retry_after(resp)
    if wait is not None:
        return float(wait) if wait <= _MAX_WAIT_SECONDS else None
    return None if status == 429 else float(2**attempt)


def _parse_body(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except ValueError:  # a maintenance or login page, or an empty body
        raise RingCentralError(502, UNEXPECTED_MESSAGE.format(status=200)) from None


def _error_message(resp: httpx.Response) -> str:
    """Fixed text per status; RingCentral's own text is never passed on."""
    status = resp.status_code
    if status == 429:
        return f"RingCentral is limiting requests (HTTP 429). {_wait_hint(resp)}"
    if status >= 500:
        return f"RingCentral is unavailable (HTTP {status}). Try again later."
    if status in (400, 422):
        return (
            f"RingCentral did not accept the request (HTTP {status}). Check the IDs, dates "
            "and filters."
        )
    if status == 401:
        return "RingCentral rejected the access token (HTTP 401)."  # replaced by the caller
    if status == 403:
        text = resp.text[:5000]
        names = [p for p in _PERMISSIONS if re.search(rf"\b{p}\b", text)]
        needed = f"the {' and '.join(names)} permission" if names else "a permission for it"
        return (
            f"RingCentral refused access to this data (HTTP 403): the app or the user lacks "
            f"{needed}. Ask the user to add it in RingCentral."
        )
    if status == 404:
        return "RingCentral did not find this (HTTP 404). Check the ID."
    return f"RingCentral refused the request (HTTP {status}). Do not retry it unchanged."


def _decode_base64(value: Any) -> bytes:
    """Standard or URL-safe base64, with or without padding or line breaks; anything else is refused (ValueError)."""
    if not isinstance(value, str):
        raise ValueError("content_base64 must be a string")
    text = re.sub(r"\s+", "", value).replace("-", "+").replace("_", "/")
    if not text:
        raise ValueError("content_base64 is empty")
    return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)


def _meaningful(data: Any) -> bool:
    """True when the answer holds at least one value that is not null, empty text, [] or {}."""
    if isinstance(data, dict):
        return any(_meaningful(v) for v in data.values())
    if isinstance(data, list):
        return any(_meaningful(v) for v in data)
    return data is not None and data != ""


def _unknown(status: int) -> RingCentralError:
    what = f"RingCentral answered HTTP {status}" if status else "RingCentral did not answer"
    return RingCentralError(
        status,
        f"Result unknown: {what}. The change may already have been carried out. "
        "Check in RingCentral first; do not run it again before that.",
        write=True,
        refused=False,
    )


def _reason_of(detail: Any) -> str:
    """RingCentral's own reason out of its error shapes (REST, team messaging, SCIM, OAuth)."""
    if isinstance(detail, str):
        return detail
    if not isinstance(detail, dict):
        return ""
    err = detail.get("error")
    if isinstance(err, dict):
        detail = {**detail, **err}
    elif isinstance(err, str) and not detail.get("message"):
        detail = {**detail, "message": detail.get("error_description") or err}
    parts = [str(detail[k]) for k in ("errorCode", "code") if isinstance(detail.get(k), (str, int))][:1]
    msg = detail.get("message") or detail.get("detail") or detail.get("error_description")
    if msg:
        parts.append(str(msg))
    errors = detail.get("errors") or detail.get("parameters")
    if isinstance(errors, list):
        parts += [
            str(x.get("message") or x.get("description") or x.get("errorCode") or "")
            for x in errors[:5]
            if isinstance(x, dict)
        ]
    return ": ".join(p for p in parts if p)


def _vendor_text(resp: httpx.Response) -> str:
    """The reason RingCentral gave for refusing a change (at most 500 characters)."""
    try:
        reason = _reason_of(resp.json())
    except ValueError:
        reason = (resp.text or "").strip()[:300]
    return (reason.strip() or f"RingCentral refused the request (HTTP {resp.status_code}).")[:500]


def _vendor_reason(resp: httpx.Response, path: str) -> str:
    try:
        reason = _scrub(_reason_of(resp.json()).strip(), path)
    except ValueError:
        return ""
    return f" RingCentral says: {reason[:300]}" if reason else ""
