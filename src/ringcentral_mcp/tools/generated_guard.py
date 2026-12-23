"""Request guard for generated read tools: a withheld field must not be usable as a filter, sort key or search term."""
import json
import re
import unicodedata
from typing import Any

from . import generated as G

_FIELDISH = re.compile(r"(sort|order|field|column|include|select|audit|fact|filter|group|aggregat|facet|attr|prop|by$)", re.I)
_EXTRA = frozenset(("text", "default_value", "policy_values", "script", "scripts"))
_TEXTY = re.compile(r"(query|search|prompt|text|expression|where|^q$)", re.I)
_ZERO = re.compile("[\u200b-\u200f\u2060\ufeff]")
# a withheld name used as a field in a query string: "password:abc", "token = 'x'", "password contains x"
_REF = re.compile(r"(?<![a-z0-9])(%s)(?![a-z0-9])\s*(:|=|!=|~|<|>|\b(contains|like|eq|ne|in|starts|ends|exists|is)\b)", re.I)


def _norm(s: str) -> str:
    s = _ZERO.sub("", unicodedata.normalize("NFKC", s)).strip()
    return re.sub(r"[\s-]+", "_", s)


def _hit(s: str) -> bool:
    n = _norm(s)
    flat = n.replace("_", "")
    return bool(G.DROP_PATTERN.search(n) or G.DROP_PATTERN.search(flat)) or n.lower() in G.DROP_FIELDS


def _text_hit(s: str) -> bool:
    n = _ZERO.sub("", unicodedata.normalize("NFKC", s))
    words = "|".join(sorted({re.escape(w) for w in G.DROP_FIELDS} | {"psk", "pin", "otp", "jwt", "cookie", "bearer", "authorization", "private_key", "api_key", "apikey", "recovery_key"}))
    named = re.findall(r"([A-Za-z0-9_.\-]+)\s*(?::|!=|=|~|<|>|\b(?:contains|like|eq|ne|in|starts|ends|exists|is)\b)", n, re.I)
    return (bool(re.search(_REF.pattern % words, n, re.I))
            or any(_hit(t) for t in re.findall(r"[A-Za-z0-9_.\-]+(?=\s*(?:asc|desc)\b)", n, re.I))
            or any(_hit(t) for t in named))


def _bad(o: Any, field_ctx: bool = False, text_ctx: bool = False) -> bool:
    if isinstance(o, dict):
        for k, v in o.items():
            fk = bool(_FIELDISH.search(str(k)))
            if _hit(str(k)) or _bad(v, field_ctx or fk, text_ctx or bool(_TEXTY.search(str(k)))):
                return True
        return False
    if isinstance(o, (list, tuple)):
        return any(_bad(v, field_ctx, text_ctx) for v in o)
    if isinstance(o, str):
        if text_ctx and _text_hit(o):
            return True
        return field_ctx and (_hit(o) or _norm(o).lower() in _EXTRA or _text_hit(o))
    return False


async def guard(op: dict, kw: dict, client: Any):
    if op["cls"] not in ("read", "restricted_read") or op["name"] in G.SECRET_TOOLS:
        return None
    for p in op["params"]:
        v = kw.get(p["py"])
        if v is not None and (_bad({p["wire"]: v}) if not isinstance(v, (dict, list)) else _bad(v, bool(_FIELDISH.search(p["wire"])), bool(_TEXTY.search(p["wire"])))):
            return G.error_envelope("invalid_argument", f"The parameter {p['wire']} refers to a field this tool withholds; it cannot be used to filter, sort or search.")
    if kw.get("body") is not None and _bad(kw["body"]):
        return G.error_envelope("invalid_argument", "The request body refers to a field this tool withholds; it cannot be used to filter, sort or search.")
    return None
