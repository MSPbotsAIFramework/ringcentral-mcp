"""Paging text for generated RingCentral list tools: how to fetch the next page, and what to do when a page is cut.

Paging and sync tokens are not secrets, but the shared trimming withholds every field named token, so the
value is read from the raw answer and written into the note instead.
"""
import json
import re
from typing import Any

from . import generated as G

_SIZES = (("per_page", "perPage"), ("record_count", None), ("page_size", "pageSize"), ("count", "count"))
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


def _rows(data: Any) -> list | None:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return next((v for v in data.values() if isinstance(v, list)), None)
    return None


def _plan(op: dict, kw: dict, data: Any) -> tuple[str | None, str | None, str | None]:
    """(next-page instruction, how to restart from the beginning, name of the page size parameter).

    The paging values live in query parameters or, for query-by-POST tools, in the JSON body.
    """
    names = {p["py"] for p in op["params"]}
    body = kw.get("body") if isinstance(kw.get("body"), dict) else {}
    bdesc = (op.get("body") or {}).get("desc") or ""

    def has(snake: str, camel: str | None) -> bool:
        return snake in names or bool(camel and re.search(rf"\b{camel}\b", bdesc))

    def get(snake: str, camel: str | None) -> Any:
        v = kw.get(snake)
        return v if v is not None else (body.get(camel) if camel else None)

    def put(snake: str, camel: str | None, value: Any) -> str:
        return f"{snake}={value}" if snake in names else f"{camel}={value} in the body"

    size = next(((s, c) for s, c in _SIZES if has(s, c)), None)
    size_name = (size[0] if size[0] in names else size[1]) if size else None
    rows = _rows(data)
    if not isinstance(data, dict):
        return None, None, size_name
    token = _find(data, "nextPageToken")
    if token and "page_token" in names:
        return f"page_token={token} (keep the same filters and page size)", None, size_name
    pid = _find(data, "nextPageId")
    if pid and "page_id" in names:
        return f"page_id={pid} (keep per_page the same)", "page_id=1", size_name
    if "totalResults" in data and rows is not None and has("start_index", "startIndex"):  # SCIM, 1-based
        start = _int(data.get("startIndex") or get("start_index", "startIndex"), 1) or 1
        if start - 1 + len(rows) < _int(data["totalResults"]) and rows:
            return (f"{put('start_index', 'startIndex', start + len(rows))} (keep {size_name or 'count'} the same)",
                    put("start_index", "startIndex", 1), size_name)
        return None, None, size_name
    if has("page", "page"):
        paging = data.get("paging") if isinstance(data.get("paging"), dict) else {}
        nav = data.get("navigation") if isinstance(data.get("navigation"), dict) else {}
        cur = _int(paging.get("page") or get("page", "page"), 1) or 1
        per = _int(paging.get("perPage") or get("per_page", "perPage"))
        pages = paging.get("totalPages")
        found = next((paging[k] for k in ("totalFound", "totalElements", "total") if isinstance(paging.get(k), int)), None)
        if not isinstance(pages, int) and found is not None and per:
            pages = -(-found // per)
        if nav.get("nextPage") or (isinstance(pages, int) and cur < pages):
            return f"{put('page', 'page', cur + 1)} (keep {size_name or 'the page size'} the same)", put("page", "page", 1), size_name
    return None, None, size_name


def _meaningful(o: Any) -> bool:
    if isinstance(o, dict):
        return any(_meaningful(v) for v in o.values())
    if isinstance(o, list):
        return any(_meaningful(v) for v in o)
    return o is not None and o != ""


def shape(op: dict, kw: dict, data: Any) -> str | None:
    if op["cls"] in G.CHANGING and isinstance(data, (dict, list)) and op["name"] not in G.SECRET_TOOLS:
        # the answer had content (the client checked), but all of it is withheld
        if not _meaningful(json.loads(G.render(data, frozenset(), strict=True))):
            return json.dumps({"ok": True, "note": "Carried out; the answer content is withheld."})
        return None
    if op["cls"] not in ("read", "restricted_read") or not isinstance(data, (dict, list)):
        return None
    names = frozenset(p["py"] for p in op["params"])
    secret = op["name"] in G.SECRET_TOOLS
    nxt, restart, size = _plan(op, kw, data)
    notes = []
    more_pages = bool(_find(data, "nextPageId"))  # finish the pages of this sync before using its token
    sync = _find(data, "syncToken") if ("sync_token" in names or "sync_type" in names) and not more_pages else None
    if sync:
        notes.append(f"For the next incremental sync repeat the call with sync_type=ISync and sync_token={sync}.")
    if secret:  # the secret is the point: nothing withheld, no per-string cap (as in the generic secret path)
        marks = (G._RELEASED.set(frozenset(G.DROP_TYPES)), G._FULL.set(True))
        try:
            out = json.loads(G.render(data, names, strict=False))
        finally:
            G._FULL.reset(marks[1])
            G._RELEASED.reset(marks[0])
    else:
        out = json.loads(G.render(data, names, strict=True))
    if not isinstance(out, dict):
        out = {"items": out}
    rows = _rows(data)
    cut = (out.get("truncated") is True and "partial" in out) or (isinstance(rows, list) and len(rows) > G.MAX_ITEMS)
    smaller = f"a smaller {size} (for example 25)" if size else "narrower filters"
    if cut and restart:
        notes.append("This answer was cut to fit, so rows are missing. A different page size changes where each page starts, so "
                     f"start again from {restart} with {smaller} and move forward from there.")
    elif cut:
        notes.append(f"This answer was cut to fit, so rows are missing. Repeat the same call with {smaller}; "
                     "the answer then names the next page.")
    elif nxt:
        notes.append(f"There are more rows. Repeat the same call with {nxt}.")
    if not notes:
        return None
    out["paging_note"] = " ".join(notes)
    return json.dumps(out, ensure_ascii=False, separators=(",", ":"))
