"""Paging text for generated RingCentral list tools: how to fetch the next page, and what to do when a page is cut.

Paging and sync tokens are not secrets, but the shared trimming withholds every field named token, so the
value is read from the raw answer and written into the note instead.
"""
import json
from typing import Any

from . import generated as G

_SIZE = ("per_page", "record_count", "page_size", "count")
_CONTAINERS = ("paging", "navigation", "pagination", "syncInfo")


def _find(data: Any, key: str) -> Any:
    """A value stored under ``key`` at the top level or in one of the paging containers."""
    if not isinstance(data, dict):
        return None
    if data.get(key):
        return data[key]
    for name in _CONTAINERS:
        inner = data.get(name)
        if isinstance(inner, dict) and inner.get(key):
            return inner[key]
    return None


def _int(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _next(op: dict, kw: dict, data: Any) -> str | None:
    names = {p["py"] for p in op["params"]}
    size = next((n for n in _SIZE if n in names), None)
    keep = f" (keep the same filters and {size})" if size else " (keep the same filters)"
    token = _find(data, "nextPageToken")
    if token and "page_token" in names:
        return f"page_token={token}{keep}"
    if "page" in names and isinstance(data, dict):
        paging = data.get("paging") if isinstance(data.get("paging"), dict) else {}
        nav = data.get("navigation") if isinstance(data.get("navigation"), dict) else {}
        cur = _int(paging.get("page") or kw.get("page"), 1) or 1
        total = paging.get("totalPages")
        if nav.get("nextPage") or (isinstance(total, int) and cur < total):
            return f"page={cur + 1}{keep}"
    return None


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if op["cls"] not in ("read", "restricted_read") or not isinstance(data, (dict, list)):
        return None
    names = frozenset(p["py"] for p in op["params"])
    strict = op["name"] not in G.SECRET_TOOLS
    nxt = _next(op, kw, data)
    notes = []
    sync = _find(data, "syncToken") if "sync_token" in names or "sync_type" in names else None
    if sync:
        notes.append(f"For the next incremental sync repeat the call with sync_type=ISync and sync_token={sync}.")
    out = json.loads(G.render(data, names, strict=strict))
    if not isinstance(out, dict):
        out = {"items": out}
    rows = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), None)
    cut = (out.get("truncated") is True and "partial" in out) or (isinstance(rows, list) and len(rows) > G.MAX_ITEMS)
    if cut:
        notes.append("This answer was cut to fit, so rows are missing. Repeat the same call with a smaller page size, "
                     "for example 25" + (f"; after that continue with {nxt}." if nxt else "."))
    elif nxt:
        notes.append(f"There are more rows. Repeat the same call with {nxt}.")
    if not notes:
        return None
    out["paging_note"] = " ".join(notes)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
