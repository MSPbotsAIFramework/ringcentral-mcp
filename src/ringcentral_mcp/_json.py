"""Token-economical JSON serialization for tool results.

Compact (no indent), non-ASCII preserving, and capped at MAX_CHARS so one
tool call can never flood the agent's context.
"""

import json
from typing import Any

MAX_CHARS = 20_000


def compact(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=str)


def dump_json_capped(data: Any, max_chars: int = MAX_CHARS) -> str:
    """Serialize ``data`` within ``max_chars`` without ever skipping records.

    When the result is too large, the biggest list field is reduced in two steps:

    1. Long text and long nested lists inside its records are shortened, step by
       step. If every record then fits, all of them are returned (with
       ``fields_truncated``), so paging fields stay correct.
    2. Otherwise only the first records that fit are returned: ``count`` becomes
       the number returned (``original_count`` keeps the page size), and the
       next-page fields are removed, because continuing from them would skip the
       records that were cut. ``retry_page_size`` says how many records fit. A list
       helper whose API accepts any start offset can pass
       ``_resume: {"key": <next field>, "start": <offset of this page>}``; the next
       offset is then set to just after the last record returned. A filtered list
       passes ``"positions"`` instead (where to continue after each returned record). An
       API paged by page number passes ``{"page_start": <records before this page>}``;
       ``next_page`` and ``next_per_page`` then start right after the last record.

    ``_resume`` is never part of the output.
    """
    resume = None
    if isinstance(data, dict) and _RESUME in data:
        resume = data[_RESUME]
        data = {k: v for k, v in data.items() if k != _RESUME}
    text = compact(data)
    if len(text) <= max_chars:
        return text

    if isinstance(data, list):
        data = {"items": data}

    if isinstance(data, dict):
        list_keys = [k for k, v in data.items() if isinstance(v, list)]
        if list_keys:
            key = max(list_keys, key=lambda k: len(compact(data[k])))
            items = data[key]

            # Step 1: shorten long values inside the records, keeping every record.
            shortened = items
            for text_limit, list_limit in _SHRINK_STEPS:
                shortened = [_shrink(item, text_limit, list_limit) for item in items]
                candidate = dict(data)
                candidate[key] = shortened
                candidate["fields_truncated"] = True
                candidate["note"] = _note(
                    data,
                    "Long fields were shortened to fit the response size limit; "
                    "a smaller page size shows more of each record.",
                )
                result = compact(candidate)
                if len(result) <= max_chars:
                    return result

            # Step 2: return only the records that fit, without a skipping continuation.
            def build(n: int) -> dict:
                if resume and "page_start" in resume and n == len(items):
                    # Every record is there, only shortened: the page's own next page is right.
                    note = _note(data, "Long fields were shortened to fit the response size limit.")
                    return dict(data) | {key: shortened, "fields_truncated": True, "note": note}
                candidate = {k: v for k, v in data.items() if k not in _CONTINUATION_KEYS}
                candidate[key] = shortened[:n]
                if "count" in data:
                    candidate["count"] = n
                candidate["original_count"] = len(items)
                candidate["has_more"] = True
                candidate["truncated"] = True
                candidate["truncated_field"] = key
                resume_at = None
                if resume and resume.get("key"):
                    positions = resume.get("positions")
                    if isinstance(positions, list) and 0 < n <= len(positions):
                        resume_at = positions[n - 1]  # filtered lists: after the n-th match
                    elif isinstance(resume.get("start"), int):
                        resume_at = resume["start"] + n
                if resume and "page_start" in resume:
                    position = resume["page_start"] + n
                    size = next(s for s in range(n, 0, -1) if position % s == 0)
                    candidate["next_page"] = position // size + 1
                    candidate["next_per_page"] = size
                    candidate["note"] = _note(
                        data,
                        f"Only {n} of {len(items)} records fit the response size limit. To "
                        "continue right after the last one, pass next_page as page and "
                        "next_per_page as per_page, both, with the same filters.",
                    )
                elif resume_at is not None:
                    candidate[resume["key"]] = resume_at
                    candidate["note"] = _note(
                        data,
                        f"Only {n} of {len(items)} records fit the response size limit; "
                        f"continue from {resume['key']}, right after the last record returned.",
                    )
                else:
                    candidate["retry_page_size"] = max(n, 1)
                    candidate["note"] = _note(
                        data,
                        f"Only {n} of {len(items)} records fit the response size limit, so the "
                        f"next-page fields were removed (they would skip records). Call again with "
                        f"a page size of {max(n, 1)} and the same filters and starting point.",
                    )
                return candidate

            lo, hi = 0, len(items)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(compact(build(mid))) <= max_chars:
                    lo = mid
                else:
                    hi = mid - 1
            if lo > 0:
                if resume and "page_start" in resume and lo < len(items):
                    lo = _page_cut(resume["page_start"], lo)
                result = compact(build(lo))
                if len(result) <= max_chars:
                    return result
            # Step 2b: not even one record fits (e.g. a record with very large nested objects).
            # Return it alone with its nested objects cut to their first keys, so the next-page
            # field still continues with the next record instead of the result being dropped.
            if lo == 0 and items:
                first = shortened[0]
                for key_limit in _KEY_STEPS:
                    shortened = [_trim_keys(first, key_limit)] + list(shortened[1:])
                    result = compact(build(1) | {"fields_truncated": True})
                    if len(result) <= max_chars:
                        return result

    # Step 3: a single record (or what is left around a list) is still too large, e.g. one
    # ticket with a long description. Shorten its long values rather than return nothing.
    if isinstance(data, dict):
        whole = {k: v for k, v in data.items() if k not in _CONTINUATION_KEYS}
        for text_limit, list_limit in _SHRINK_STEPS:
            candidate = _shrink(whole, text_limit, list_limit)
            candidate["fields_truncated"] = True
            candidate["note"] = _note(
                data,
                "Long fields were shortened to fit the response size limit "
                "(marked ...[truncated] / ...[N more]); the other fields are complete.",
            )
            result = compact(candidate)
            if len(result) <= max_chars:
                return result

    return compact(
        {
            "truncated": True,
            "note": (
                f"Result too large to return ({len(text)} chars); narrow the query "
                "with filters or a smaller page size."
            ),
        }
    )


def _note(data: dict, text: str) -> str:
    """``text`` after the note the tool itself put in the result, if any."""
    own = data.get("note")
    return f"{own} {text}" if isinstance(own, str) and own else text


def _page_cut(start: int, fits: int) -> int:
    """How many of the ``fits`` records to return so that the rest starts on a page boundary.

    The next page of size ``s`` can only start at a multiple of ``s``; this picks the count
    that keeps both this result and the next page large.
    """

    def score(count: int) -> tuple[int, int]:
        size = next(s for s in range(count, 0, -1) if (start + count) % s == 0)
        return size, count

    return max(range(1, fits + 1), key=score)


# Fields that point to the next page. When records are cut they would skip them.
_CONTINUATION_KEYS = frozenset(
    {
        "next_page", "next_offset", "next_skip", "next_cursor", "next_page_token", "next_token",
        "starting_after", "next", "next_link", "nextPageAfter", "next_start", "nextPage",
        "next_page_url", "next_step", "next_per_page",
    }
)
_RESUME = "_resume"
# (max characters per text value, max items per nested list), mildest first.
_SHRINK_STEPS = ((2000, 50), (500, 20), (200, 10), (80, 5))


def _shrink(value: Any, text_limit: int, list_limit: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= text_limit else value[:text_limit] + "...[truncated]"
    if isinstance(value, list):
        kept = [_shrink(v, text_limit, list_limit) for v in value[:list_limit]]
        return kept + ([f"...[{len(value) - list_limit} more]"] if len(value) > list_limit else [])
    if isinstance(value, dict):
        return {k: _shrink(v, text_limit, list_limit) for k, v in value.items()}
    return value


def error_envelope(code: str, message: str, retryable: bool) -> str:
    return compact({"error": {"code": code, "message": message, "retryable": retryable}})


# Keys kept per nested object when one record alone is too large, mildest first.
_KEY_STEPS = (50, 20, 10, 5, 2)


def _trim_keys(value: Any, key_limit: int) -> Any:
    if isinstance(value, dict):
        pairs = list(value.items())
        kept = {k: _trim_keys(v, key_limit) for k, v in pairs[:key_limit]}
        if len(pairs) > key_limit:
            kept["..."] = f"[{len(pairs) - key_limit} more keys]"
        return kept
    if isinstance(value, list):
        return [_trim_keys(v, key_limit) for v in value]
    return value
