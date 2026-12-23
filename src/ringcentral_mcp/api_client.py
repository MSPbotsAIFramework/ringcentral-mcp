import asyncio
import base64
from http.cookiejar import CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.parse import urlparse

import httpx

from . import token_cache
from ._json import error_envelope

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
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}
_MAX_RETRIES = 3
_MAX_BACKOFF_SECONDS = 20.0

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
            cookies=CookieJar(policy=_RejectAllCookies()), timeout=_TIMEOUT, follow_redirects=True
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
    def __init__(self, status_code: int, message: str):
        self.status_code = status_code
        self.message = message
        super().__init__(f"RingCentral API error {status_code}: {message}")

    def to_envelope(self) -> str:
        code, retryable = _classify(self.status_code)
        return error_envelope(code, self.message, retryable)


_FIX_CREDENTIALS = "Ask the user to correct the RingCentral credentials in MSPbots."


def _login_error(resp: httpx.Response, oauth_error: Any) -> RingCentralError:
    """Fixed texts only: RingCentral's own message repeats the submitted Client ID."""
    status = resp.status_code
    if status == 429:
        wait = str(resp.headers.get("Retry-After") or "")
        seconds = wait if wait.isdigit() else "60"
        return RingCentralError(
            429,
            "RingCentral is limiting sign-ins (HTTP 429, about 5 per user per minute). "
            f"Wait {seconds} seconds before the next call; calling sooner restarts the wait.",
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
            resp = await _get_http_client().request(
                "POST",
                TOKEN_URL,
                headers={
                    "Authorization": f"Basic {basic}",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                data={"grant_type": JWT_GRANT_TYPE, "assertion": self._jwt},
            )
        except httpx.RequestError as e:
            raise RingCentralError(
                0, f"Could not reach RingCentral to sign in: {type(e).__name__}"
            ) from None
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

    async def get(self, path: str, params: dict | None = None, media: bool = False) -> Any:
        if self._access_token:
            api_base, media_base = resolve_server(self._server)
            url = f"{media_base if media else api_base}{path}"
            try:
                return await self._get_with(self._access_token, url, params, media)
            except RingCentralError as e:
                if e.status_code == 401:
                    raise RingCentralError(401, RECONNECT_MESSAGE) from e
                raise

        url = f"{MEDIA_BASE_URL if media else BASE_URL}{path}"
        key = token_cache.cache_key(self._client_id, self._client_secret, self._jwt, BASE_URL)
        token = token_cache.cached(key)
        if token:
            try:
                return await self._get_with(token, url, params, media)
            except RingCentralError as e:
                if e.status_code != 401:
                    raise
                # Revoked or expired early: sign in again and retry once (reads only).
                token_cache.discard(key, token)
        token = token_cache.cached(key) or await self._sign_in(key)
        try:
            return await self._get_with(token, url, params, media)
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

    async def _get_with(self, token: str, url: str, params: dict | None, media: bool) -> Any:
        return await self._send(
            "GET",
            url,
            headers={"Authorization": f"Bearer {token}"},
            params=self._clean_params(params),
            media=media,
        )

    async def _send(
        self,
        method: str,
        url: str,
        headers: dict,
        params: dict | None = None,
        data: dict | None = None,
        media: bool = False,
    ) -> Any:
        client = _get_http_client()
        last_exc: Exception | None = None
        for attempt in range(_MAX_RETRIES + 1):
            try:
                resp = await client.request(method, url, headers=headers, params=params, data=data)
            except httpx.RequestError as e:
                last_exc = e
                if attempt < _MAX_RETRIES:
                    await asyncio.sleep(min(2**attempt, _MAX_BACKOFF_SECONDS))
                    continue
                raise RingCentralError(0, f"{e or type(e).__name__} (url={url})") from e

            if resp.status_code in _RETRYABLE_STATUS and attempt < _MAX_RETRIES:
                delay = self._retry_delay(resp, attempt)
                await asyncio.sleep(delay)
                continue

            self._raise_for_status(resp)
            return self._parse_body(resp, media=media)

        # Unreachable in practice (loop always returns or raises above), but
        # keeps type checkers happy and guards against future edits.
        if last_exc:
            raise RingCentralError(0, f"{last_exc}") from last_exc
        raise RingCentralError(0, "request failed with no response")

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        retry_after = resp.headers.get("Retry-After")
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except ValueError:
                pass
        return min(2**attempt, _MAX_BACKOFF_SECONDS)

    def _parse_body(self, resp: httpx.Response, media: bool) -> Any:
        if media:
            return {
                "content_type": resp.headers.get("content-type"),
                "content_length": len(resp.content),
                "note": (
                    "Binary media content — this tool returns metadata only, not the raw bytes."
                ),
            }
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return {"raw_response": resp.text}

    def _raise_for_status(self, resp: httpx.Response) -> None:
        if resp.status_code >= 400:
            try:
                detail = resp.json()
                if isinstance(detail, dict):
                    msg = (
                        detail.get("message")
                        or detail.get("error_description")
                        or detail.get("error")
                        or str(detail)
                    )
                else:
                    msg = str(detail)
            except ValueError:
                msg = resp.text
            raise RingCentralError(resp.status_code, msg)
