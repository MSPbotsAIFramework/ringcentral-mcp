"""In-process cache of the access tokens obtained with the JWT credentials.

RingCentral allows about 5 token requests per user per minute, so signing in on
every tool call fails after a handful of calls. This is the exception SOP §3.4
allows for derived tokens: the key is a hash of the complete credentials and
every entry expires. Only the access token is kept, in memory; the client
secret and the JWT are not, and nothing is written to disk or logged.
"""

import asyncio
import hashlib
import json
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any

# Stop using a token this long before RingCentral expires it.
SAFETY_MARGIN_SECONDS = 120
MAX_ENTRIES = 1000

_clock = time.monotonic

# key -> (access token, time after which it is no longer used)
_tokens: dict[str, tuple[str, float]] = {}
# key -> the sign-in under way; concurrent callers with the same credentials share it
_pending: dict[str, asyncio.Task[str]] = {}


def cache_key(*credentials: str | None) -> str:
    """Hash of every credential field plus the server; any difference is another entry."""
    # JSON keeps the field boundaries, so ("ab", "c") and ("a", "bc") differ.
    return hashlib.sha256(json.dumps(credentials).encode()).hexdigest()


def clear() -> None:
    _tokens.clear()
    _pending.clear()


def cached(key: str) -> str | None:
    entry = _tokens.get(key)
    if entry is None:
        return None
    if _clock() >= entry[1]:
        del _tokens[key]
        return None
    return entry[0]


def discard(key: str, token: str) -> None:
    """Forget ``token``; a newer one stored by a concurrent call stays."""
    entry = _tokens.get(key)
    if entry is not None and entry[0] == token:
        del _tokens[key]


async def sign_in_once(key: str, sign_in: Callable[[], Awaitable[tuple[str, Any]]]) -> str:
    """Run ``sign_in`` (returns token, expires_in) once for all concurrent callers.

    A failure reaches everyone who was waiting and is not cached.
    """
    task = _pending.get(key)
    if task is None:
        task = asyncio.create_task(_run(key, sign_in))
        _pending[key] = task
        task.add_done_callback(lambda done: _finished(key, done))
    # shield: one caller going away must not cancel the sign-in for the others.
    return await asyncio.shield(task)


async def _run(key: str, sign_in: Callable[[], Awaitable[tuple[str, Any]]]) -> str:
    started = _clock()
    token, expires_in = await sign_in()
    _store(key, token, expires_in, started)
    return token


def _finished(key: str, task: asyncio.Task[str]) -> None:
    if _pending.get(key) is task:
        del _pending[key]
    if not task.cancelled():
        task.exception()  # mark as seen when every caller has already gone


def _store(key: str, token: str, expires_in: Any, started: float) -> None:
    try:
        lifetime = float(expires_in)
    except (TypeError, ValueError):
        return  # no usable lifetime: use the token once, do not keep it
    if not math.isfinite(lifetime) or lifetime <= SAFETY_MARGIN_SECONDS:
        return
    now = _clock()
    for expired in [k for k, (_, until) in _tokens.items() if until <= now]:
        del _tokens[expired]
    _tokens.pop(key, None)
    while len(_tokens) >= MAX_ENTRIES:
        del _tokens[next(iter(_tokens))]  # oldest sign-in first
    _tokens[key] = (token, started + lifetime - SAFETY_MARGIN_SECONDS)
