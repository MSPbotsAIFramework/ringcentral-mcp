import contextvars
import logging

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from ._arguments import EnvelopeFastMCP
from .api_client import RingCentralClient
from .config import Settings

# Header names are a registered contract (SOP §3.1): X-<Vendor>-<Credential>,
# ASCII, hyphen-separated, each segment capitalized. Renaming these is a
# breaking change and must not be done silently.
CLIENT_ID_HEADER = "X-RingCentral-Client-Id"
CLIENT_SECRET_HEADER = "X-RingCentral-Client-Secret"
# MSPbots shows the form fields ordered by header name length, then alphabetically (JSONB key
# order). These names keep the form in the order a person expects: ID, Secret, JWT.
JWT_HEADER = "X-RingCentral-Jwt-Credential"
# OAuth path (PRD-22877): the gateway sends the access token it obtained for
# the connected admin, and optionally the API host (developer sandbox).
ACCESS_TOKEN_HEADER = "X-RingCentral-Access-Token"
SERVER_HEADER = "X-RingCentral-Server"

# Per-request credential isolation via contextvars.
# GatewayTokenMiddleware sets this before the MCP handler runs.
# Python asyncio copies context per task, so concurrent requests from
# different tenants are isolated from one another.
_gateway_creds_var: contextvars.ContextVar[tuple[str, str, str] | None] = contextvars.ContextVar(
    "ringcentral_gateway_creds", default=None
)
_gateway_token_var: contextvars.ContextVar[tuple[str, str | None] | None] = contextvars.ContextVar(
    "ringcentral_gateway_token", default=None
)


OLD_TOOLS = (
    "ringcentral_get_account_info",
    "ringcentral_list_extensions",
    "ringcentral_get_extension",
    "ringcentral_list_phone_numbers",
    "ringcentral_get_presence",
    "ringcentral_list_queues",
    "ringcentral_list_queue_members",
    "ringcentral_list_internal_contacts",
    "ringcentral_list_external_contacts",
    "ringcentral_list_company_call_log",
    "ringcentral_list_user_call_log",
    "ringcentral_get_call_recording",
    "ringcentral_download_call_recording",
)


def get_client_from_context(settings: Settings) -> RingCentralClient | None:
    """Resolve the active RingCentralClient for the current request context."""
    token = _gateway_token_var.get()
    if token is not None:
        return RingCentralClient(access_token=token[0], server=token[1])
    creds = _gateway_creds_var.get()
    if creds is None:
        return None
    client_id, client_secret, jwt = creds
    return RingCentralClient(client_id, client_secret, jwt)


class GatewayTokenMiddleware:
    """ASGI middleware.

    Accepts either the access-token header (OAuth, optional server header) or
    the three JWT credential headers and stores them in a contextvar. Returns
    401 if neither form is complete on /mcp requests. Credentials are never
    read from environment variables — see SOP §3.1.
    """

    def __init__(self, app: ASGIApp, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not path.startswith("/mcp"):
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        access_token = request.headers.get(ACCESS_TOKEN_HEADER.lower())
        if access_token:
            server = request.headers.get(SERVER_HEADER.lower())
            ctx_token = _gateway_token_var.set((access_token, server))
            try:
                await self.app(scope, receive, send)
            finally:
                _gateway_token_var.reset(ctx_token)
            return

        client_id = request.headers.get(CLIENT_ID_HEADER.lower())
        client_secret = request.headers.get(CLIENT_SECRET_HEADER.lower())
        jwt = request.headers.get(JWT_HEADER.lower())
        if not client_id or not client_secret or not jwt:
            response = JSONResponse(
                {
                    "error": "Missing credentials",
                    "message": (
                        f"This server requires the {ACCESS_TOKEN_HEADER} header, or "
                        f"the {CLIENT_ID_HEADER}, {CLIENT_SECRET_HEADER}, and "
                        f"{JWT_HEADER} headers"
                    ),
                    "required_headers": [
                        ACCESS_TOKEN_HEADER,
                        CLIENT_ID_HEADER,
                        CLIENT_SECRET_HEADER,
                        JWT_HEADER,
                    ],
                },
                status_code=401,
            )
            await response(scope, receive, send)
            return

        ctx_token = _gateway_creds_var.set((client_id, client_secret, jwt))
        try:
            await self.app(scope, receive, send)
        finally:
            _gateway_creds_var.reset(ctx_token)


def create_mcp_server(settings: Settings, check_grant=None) -> FastMCP:
    """Build the FastMCP server instance and register all RingCentral tools."""
    # DNS-rebinding protection is a browser-oriented safeguard that rejects
    # non-localhost Host headers with 421. Disable it so the server works
    # correctly behind a reverse proxy or docker network.
    mcp = EnvelopeFastMCP(
        name="ringcentral-mcp",
        instructions=(
            "RingCentral is a cloud phone/UCaaS platform: it provides an "
            "organization's extensions (users/queues/departments), phone "
            "numbers, presence status, call queues, directory and personal "
            "contacts, and call log/recording history. Use this server for "
            "questions about a customer's phone system — who has which "
            "extension, what numbers are provisioned, whether someone is "
            "available/on a call, who's in a call queue, or history of "
            "inbound/outbound calls and their recordings. The tools "
            "listed by default are read-only; further tools that change data or return "
            "secrets exist only where an administrator has explicitly granted them. Typical flow: ringcentral_list_extensions to find an "
            "extension, then ringcentral_get_presence or "
            "ringcentral_list_user_call_log with that extension_id; "
            "ringcentral_list_queues then ringcentral_list_queue_members to "
            "see who staffs a queue; a call-log entry's recording.id feeds "
            "ringcentral_get_call_recording / "
            "ringcentral_download_call_recording. Lists return 25 records by "
            "default: while has_more is true, pass next_page as page and "
            "next_per_page as per_page, with the same filters. Call logs "
            "cover only the last 24 hours unless date_from is given; "
            "date_range in the result says what was covered."
        ),
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        # Every request carries its own credentials, so no session may outlive it.
        stateless_http=True,
    )

    # httpx logs full URLs, and filters can be phone numbers or email addresses;
    # api_client logs each request without them.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    def client_factory() -> RingCentralClient | None:
        return get_client_from_context(settings)

    from .tools import telephony

    telephony.register(mcp, client_factory)

    # Spec-generated tools: all switched off unless the request carries the explicit-tools header.
    from .tools import generated, generated_guard, generated_shape

    generated.register(
        mcp,
        client_factory,
        check_grant=check_grant,
        existing=OLD_TOOLS,
        shape=generated_shape.shape,
        guard=generated_guard.guard,
    )

    return mcp
