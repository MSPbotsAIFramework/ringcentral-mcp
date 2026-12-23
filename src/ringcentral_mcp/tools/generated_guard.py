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


def _norm(s: str) -> str:
    s = _ZERO.sub("", unicodedata.normalize("NFKC", s)).strip()
    return re.sub(r"[\s-]+", "_", s)


def _hit(s: str) -> bool:
    n = _norm(s)
    flat = n.replace("_", "")
    return bool(G.DROP_PATTERN.search(n) or G.DROP_PATTERN.search(flat)) or n.lower() in G.DROP_FIELDS


# Whole words that name a withheld value. A person's word that merely contains one ("Secretary", "Tokens") is not a field.
_WORDS = frozenset(("password", "passcode", "passwd", "secret", "token", "credential", "credentials", "otp", "psk", "bearer", "jwt",
                    "cookie", "authorization", "apikey"))
_WEAK = frozenset(("pin",))  # an ordinary word as well: only a symbol operator ("pin: 1") makes it a field
_SYMBOL = r"(?:\s*(?::|!=|=|~|<|>))"
_WORDOP = r"(?:\s+(?:contains|like|eq|ne|in|starts|ends|exists|is)\b)"
_NAME = r"[\"']?([A-Za-z0-9_.\-]+)[\"']?"
_FIELD_OP = re.compile(_NAME + r"(?:(" + _SYMBOL + ")|" + _WORDOP + ")", re.I)
_SORT_BY = re.compile(r"\b(?:sort|order)\s+by\s+" + _NAME, re.I)
_ASC = re.compile(_NAME + r"\s+(?:asc|desc)\b", re.I)
_PAGING = frozenset(("pagetoken", "synctoken", "nextpagetoken", "prevpagetoken", "previouspagetoken", "firstpagetoken"))


def _field_name(token: str, symbol: bool = True) -> bool:
    """True when ``token`` is, as a whole (any case, camelCase, snake or kebab), the name of a withheld field."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", token)
    words = [w for w in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if w]
    flat = "".join(words)
    if not flat or flat in _PAGING:
        return False
    if flat in _WEAK:
        return symbol
    if flat in G.DROP_FIELDS or any(w in _WORDS for w in words):
        return True
    for i in range(len(words)):  # a run of whole words that is a withheld name: hostJoinUri -> join+uri
        for j in range(i + 1, min(len(words), i + 4) + 1):
            run = words[i:j]
            if G.DROP_PATTERN.fullmatch("".join(run)) or G.DROP_PATTERN.fullmatch("_".join(run)):
                return True
    return symbol and any(w in _WEAK for w in words)


def _text_hit(s: str) -> bool:
    n = _ZERO.sub("", unicodedata.normalize("NFKC", s))
    if any(_field_name(m.group(1), bool(m.group(2))) for m in _FIELD_OP.finditer(n)):
        return True
    return any(_field_name(m.group(1)) for r in (_SORT_BY, _ASC) for m in r.finditer(n))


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
