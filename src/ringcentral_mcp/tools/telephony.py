"""RingCentral telephony/contacts/call-log tools.

Tool naming convention: ringcentral_<action>_<resource>

`accountId` and `extensionId` path segments default to "~" (the current
authorized account/extension) per RingCentral's own convention, so tools
below don't expose them as parameters unless targeting a *different*
extension than the authenticated one.
"""

from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
from pydantic import Field

from ..api_client import RingCentralClient
from ._common import (
    CallPhoneNumber,
    ClientFactory,
    DateFrom,
    DateTo,
    ExtensionId,
    PageNumber,
    PerPage,
    RecordingId,
    date_range,
    digits,
    page_result,
    path_id,
    run_tool,
)

_RO_IDEMPOTENT = ToolAnnotations(readOnlyHint=True, idempotentHint=True)
_ACCOUNT = "/restapi/v1.0/account/~"


def register(mcp: FastMCP, client_factory: ClientFactory) -> None:
    async def _get(name: str, path: Any) -> str:
        """``path`` is a function, so an invalid ID is reported like every other error."""

        async def action(client: RingCentralClient) -> dict:
            return await client.get(f"{_ACCOUNT}{path()}")

        return await run_tool(name, client_factory, action)

    async def _list(
        name: str, path: Any, params: dict, page: int | None, per_page: int | None
    ) -> str:
        async def action(client: RingCentralClient) -> dict:
            return page_result(await client.list(f"{_ACCOUNT}{path()}", params, page, per_page))

        return await run_tool(name, client_factory, action)

    async def _call_log(
        name: str,
        path: Any,
        params: dict,
        dates: tuple[str | None, str | None],
        phone_number: str | None,
        page: int | None,
        per_page: int | None,
    ) -> str:
        async def action(client: RingCentralClient) -> dict:
            start, end, note = date_range(*dates)
            query = params | {
                "dateFrom": start,
                "dateTo": end,
                "phoneNumber": digits(phone_number, "phone_number"),
            }
            result = await client.list(f"{_ACCOUNT}{path()}", query, page, per_page)
            return page_result(result, date_range={"from": start, "to": end}, note=note)

        return await run_tool(name, client_factory, action)

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_get_account_info() -> str:
        """Get basic company/account information for the current account."""
        return await _get("ringcentral_get_account_info", lambda: "")

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_extensions(
        type: Annotated[
            str | None,
            Field(description='Extension type, e.g. "User", "Department", "Announcement".'),
        ] = None,
        status: Annotated[
            str | None,
            Field(description='Extension status, e.g. "Enabled", "Disabled", "NotActivated".'),
        ] = None,
        extension_number: Annotated[
            str | None, Field(description="Extension short number.")
        ] = None,
        email: Annotated[str | None, Field(description="Extension email address.")] = None,
        page: PageNumber = None,
        per_page: PerPage = None,
    ) -> str:
        """List extensions (users, queues, departments) on the account."""
        params = {
            "type": type,
            "status": status,
            "extensionNumber": extension_number,
            "email": email,
        }
        return await _list(
            "ringcentral_list_extensions", lambda: "/extension", params, page, per_page
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_get_extension(extension_id: ExtensionId = "~") -> str:
        """Get a single extension's details."""
        return await _get(
            "ringcentral_get_extension",
            lambda: f"/extension/{path_id(extension_id, 'extension_id', own=True)}",
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_phone_numbers(
        usage_type: Annotated[
            str | None,
            Field(description='Usage type filter, e.g. "DirectNumber", "CompanyNumber".'),
        ] = None,
        status: Annotated[
            str | None,
            Field(description="Normal, Pending, PortedIn, Temporary or Unknown."),
        ] = None,
        page: PageNumber = None,
        per_page: PerPage = None,
    ) -> str:
        """List company and extension phone numbers on the account."""
        params = {"usageType": usage_type, "status": status}
        return await _list(
            "ringcentral_list_phone_numbers", lambda: "/phone-number", params, page, per_page
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_get_presence(extension_id: ExtensionId = "~") -> str:
        """Get an extension's presence, telephony, and do-not-disturb status."""
        return await _get(
            "ringcentral_get_presence",
            lambda: f"/extension/{path_id(extension_id, 'extension_id', own=True)}/presence",
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_queues(page: PageNumber = None, per_page: PerPage = None) -> str:
        """List call queues on the account."""
        return await _list("ringcentral_list_queues", lambda: "/call-queues", {}, page, per_page)

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_queue_members(
        queue_id: Annotated[str, Field(description="The call queue's extension ID.")],
        page: PageNumber = None,
        per_page: PerPage = None,
    ) -> str:
        """List the members of a call queue."""
        return await _list(
            "ringcentral_list_queue_members",
            lambda: f"/call-queues/{path_id(queue_id, 'queue_id')}/members",
            {},
            page,
            per_page,
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_internal_contacts(
        type: Annotated[str | None, Field(description="Filter by directory entry type.")] = None,
        site_id: Annotated[
            str | None, Field(description="Filter by business site ID (multi-site accounts).")
        ] = None,
        page: PageNumber = None,
        per_page: PerPage = None,
    ) -> str:
        """List company directory entries (corporate users/extensions).

        If the account is in a federation, entries of the other linked accounts are included.
        """
        return await _list(
            "ringcentral_list_internal_contacts",
            lambda: "/directory/entries",
            {"type": type, "siteId": site_id},
            page,
            per_page,
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_external_contacts(
        extension_id: ExtensionId = "~",
        starts_with: Annotated[
            str | None, Field(description="Filter to contacts whose name starts with this string.")
        ] = None,
        phone_number: Annotated[
            str | None,
            Field(description="Filter by phone number with country code, e.g. +15551234567."),
        ] = None,
        page: PageNumber = None,
        per_page: PerPage = None,
    ) -> str:
        """List an extension's personal address-book contacts."""

        async def action(client: RingCentralClient) -> dict:
            number = digits(phone_number, "phone_number")
            # Unlike the call log, this endpoint takes E.164 with the plus sign.
            params = {"startsWith": starts_with, "phoneNumber": f"+{number}" if number else None}
            extension = path_id(extension_id, "extension_id", own=True)
            path = f"{_ACCOUNT}/extension/{extension}/address-book/contact"
            return page_result(await client.list(path, params, page, per_page))

        return await run_tool("ringcentral_list_external_contacts", client_factory, action)

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_company_call_log(
        date_from: DateFrom = None,
        date_to: DateTo = None,
        view: Annotated[str | None, Field(description='"Simple" or "Detailed".')] = None,
        direction: Annotated[str | None, Field(description='"Inbound" or "Outbound".')] = None,
        type: Annotated[str | None, Field(description='Call type: "Voice" or "Fax".')] = None,
        phone_number: CallPhoneNumber = None,
        page: PageNumber = None,
        per_page: PerPage = None,
    ) -> str:
        """List account-wide call log records; only the last 24 hours unless date_from is set.

        date_range in the result is the period covered; repeat it as date_from/date_to with
        next_page.
        """
        return await _call_log(
            "ringcentral_list_company_call_log",
            lambda: "/call-log",
            {"view": view, "direction": direction, "type": type},
            (date_from, date_to),
            phone_number,
            page,
            per_page,
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_list_user_call_log(
        extension_id: ExtensionId = "~",
        date_from: DateFrom = None,
        date_to: DateTo = None,
        view: Annotated[str | None, Field(description='"Simple" or "Detailed".')] = None,
        direction: Annotated[str | None, Field(description='"Inbound" or "Outbound".')] = None,
        phone_number: CallPhoneNumber = None,
        page: PageNumber = None,
        per_page: PerPage = None,
    ) -> str:
        """List one extension's call log records; only the last 24 hours unless date_from is set.

        date_range in the result is the period covered; repeat it as date_from/date_to with
        next_page.
        """
        return await _call_log(
            "ringcentral_list_user_call_log",
            lambda: f"/extension/{path_id(extension_id, 'extension_id', own=True)}/call-log",
            {"view": view, "direction": direction},
            (date_from, date_to),
            phone_number,
            page,
            per_page,
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_get_call_recording(recording_id: RecordingId) -> str:
        """Get a call recording's metadata.

        Its contentUri needs a RingCentral access token; it does not open in a browser by itself.
        """
        return await _get(
            "ringcentral_get_call_recording",
            lambda: f"/recording/{path_id(recording_id, 'recording_id')}",
        )

    @mcp.tool(annotations=_RO_IDEMPOTENT)
    async def ringcentral_download_call_recording(recording_id: RecordingId) -> str:
        """Check a call recording's media content type and size (not the audio itself).

        The audio cannot be returned as text. To listen to it, open the call in RingCentral.
        """

        async def action(client: RingCentralClient) -> dict:
            path = f"{_ACCOUNT}/recording/{path_id(recording_id, 'recording_id')}/content"
            return await client.media_info(path)

        return await run_tool("ringcentral_download_call_recording", client_factory, action)
