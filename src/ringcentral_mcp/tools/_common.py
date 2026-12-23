"""Shared argument types, validation, page results and the error-handling wrapper."""

import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from datetime import time as day_time
from typing import Annotated, Any

from pydantic import Field

from .._json import dump_json_capped, error_envelope
from ..api_client import (
    DEFAULT_PER_PAGE,
    MAX_PER_PAGE,
    Page,
    RingCentralClient,
    RingCentralError,
)

logger = logging.getLogger("ringcentral_mcp.tools")

ClientFactory = Callable[[], RingCentralClient | None]

NO_TOKEN = error_envelope(
    "not_configured",
    "No RingCentral credentials. Connect RingCentral in MSPbots Connect "
    "(X-RingCentral-Access-Token), or send the X-RingCentral-Client-Id, "
    "X-RingCentral-Client-Secret, and X-RingCentral-Jwt-Credential headers.",
    False,
)

PageNumber = Annotated[
    int | None,
    Field(
        ge=1,
        description="Page number (1-based); pass next_page from the previous result. Above 1, "
        "per_page is required too.",
    ),
]
# SOP §2.5: default <=50, hard cap <=200. RingCentral's own maximums are higher everywhere. The
# default is 25 because about 25 call records fill one size-capped result.
PerPage = Annotated[
    int | None,
    Field(
        ge=1,
        description=f"Results per page (default {DEFAULT_PER_PAGE}, max {MAX_PER_PAGE}); with "
        "page above 1 pass next_per_page from the previous result.",
    ),
]
ExtensionId = Annotated[
    str, Field(description='Extension ID, or "~" for the authenticated extension.')
]
RecordingId = Annotated[
    str, Field(description="The recording ID, from a call-log entry's recording.id field.")
]
DateFrom = Annotated[
    str | None,
    Field(
        description="ISO 8601 start (UTC if no offset). Default: 24 hours before date_to, so set "
        "it to see older calls."
    ),
]
DateTo = Annotated[
    str | None,
    Field(
        description="ISO 8601 end (UTC if no offset; default now). A date alone, e.g. "
        "2026-06-30, includes that whole UTC day."
    ),
]
CallPhoneNumber = Annotated[
    str | None,
    Field(
        description="Only calls from or to this number, with country code, e.g. 15551234567 "
        "(a leading + is accepted)."
    ),
]

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def path_id(value: str, field: str, *, own: bool = False) -> str:
    """An ID that is safe as one path segment; ``own`` also allows ``~``.

    IDs go into the URL path, so anything else (slashes, dots, ``?``, ``%``) could reach an
    endpoint outside this server's tools.
    """
    text = value.strip()
    if (own and text == "~") or _ID.fullmatch(text):
        return text
    allowed = ' or "~"' if own else ""
    raise ValueError(f"{field} must be an ID from a previous result{allowed}.")


def digits(value: str | None, field: str) -> str | None:
    """A phone number as digits only; blank means no filter."""
    if value is None or not value.strip():
        return None
    number = re.sub(r"\D", "", value)
    if not number:
        raise ValueError(f"{field} must be a phone number with country code, e.g. 15551234567.")
    return number


def _moment(value: str | None, field: str, *, end: bool) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        day = date.fromisoformat(text)
    except ValueError:
        pass
    else:
        return datetime.combine(day, day_time.max if end else day_time.min, UTC)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as e:
        raise ValueError(
            f'{field} must be an ISO 8601 date or timestamp, e.g. "2026-06-01T00:00:00Z".'
        ) from e
    try:
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except OverflowError as e:
        raise ValueError(f"{field} is outside the supported range of dates.") from e


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def date_range(date_from: str | None, date_to: str | None) -> tuple[str, str, str | None]:
    """The exact range to ask for (from, to) and a note when the 24-hour default applies.

    RingCentral's own defaults are the same; sending them makes the range visible in the result
    and keeps it fixed while paging.
    """
    end = _moment(date_to, "date_to", end=True) or datetime.now(UTC)
    start = _moment(date_from, "date_from", end=False)
    note = None
    if start is None:
        try:
            start = end - timedelta(hours=24)
        except OverflowError as e:
            raise ValueError("date_to is outside the supported range of dates.") from e
        note = (
            "No date_from was given, so this covers only the 24 hours in date_range. "
            "Set date_from to see older calls."
        )
    if start > end:
        raise ValueError("date_from must not be after date_to.")
    return _iso(start), _iso(end), note


def page_result(page: Page, **extra: Any) -> dict:
    """List result; when it is cut to size, next_page/next_per_page start after the last record."""
    result = {
        "records": page.records,
        "count": len(page.records),
        "total": page.total,
        "page": page.page,
        "per_page": page.per_page,
        "has_more": page.has_more,
        "next_page": page.page + 1 if page.has_more else None,
        "next_per_page": page.per_page if page.has_more else None,
        "_resume": {"page_start": (page.page - 1) * page.per_page},
    }
    return result | {k: v for k, v in extra.items() if v is not None}


async def run_tool(
    name: str,
    client_factory: ClientFactory,
    action: Callable[[RingCentralClient], Awaitable[dict]],
) -> str:
    """Resolve the caller's client, run ``action``, and always return a string.

    Errors never escape as exceptions: they become the standard error envelope.
    """
    client = client_factory()
    if client is None:
        return NO_TOKEN
    started = time.monotonic()
    try:
        result = await action(client)
    except RingCentralError as e:
        logger.info("tool=%s outcome=error status=%s ms=%d", name, e.status_code, _ms(started))
        return e.to_envelope()
    except ValueError as e:
        logger.info("tool=%s outcome=invalid_argument ms=%d", name, _ms(started))
        return error_envelope("invalid_argument", str(e), False)
    except Exception as e:  # noqa: BLE001 - tools must never raise
        kind = type(e).__name__
        logger.warning("tool=%s outcome=unexpected error=%s ms=%d", name, kind, _ms(started))
        return error_envelope("upstream_error", f"Unexpected error: {kind}", True)
    logger.info("tool=%s outcome=ok ms=%d", name, _ms(started))
    return dump_json_capped(result)


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
