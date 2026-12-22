"""Per-turn latency marks, logged as one ``[TURN_TIMING]`` line (#151).

``begin()`` activates a mutable :class:`TurnTiming` in a ContextVar at the
start of ``on_message``. Tasks and ``asyncio.to_thread`` copy the context, so
they see the same object and their marks land on the same turn. ``mark()`` is
first-write-wins and a no-op when no timing is active, so instrumented code
paths (renderer, HTTP hooks) cost one ContextVar read outside a Discord turn.

``services/claude_api/tool_loop.py`` is hash-pinned by the release gate
(``docs/2026-07-14-refactor-protected-manifest.sha256``), so the Messages API
marks come from httpx event hooks on the shared OAuth client instead: that
client serves only ``call_with_tools``.

Every mark is logged in milliseconds relative to the message's arrival time,
which is derived from the Discord snowflake. Only ``entry`` (arrival to
``begin()``) uses the wall clock; every later mark is ``entry`` plus a
``time.monotonic()`` delta from ``begin()``, so a clock step during the turn
cannot distort the intervals. The line carries durations and counts only:
never message, channel or user ids, and never text.

``TURN_TIMING_LOG_ENABLED`` (default ``"1"``) is read at ``begin()``; with
``"0"`` nothing is allocated and nothing is logged.
"""

from __future__ import annotations

import contextvars
import logging
import os
import time

from services.correlation import get_request_id

log = logging.getLogger(__name__)

DISCORD_EPOCH_MS = 1420070400000

# Canonical order of the marks in the log line. Marks not listed here are
# appended after these, in the order they were first recorded.
MARK_ORDER = (
    "entry",
    "admitted",
    "fifo_acquired",
    "staged",
    "recall_start",
    "recall_end",
    "prep_start",
    "prep_end",
    "first_byte",
    "first_thinking_delta",
    "first_text_delta",
    "first_draft_sent",
    "end",
)


class TurnTiming:
    """Monotonic marks of one turn, shared by every task of that turn.

    ``entry_offset`` is arrival → ``begin()`` in seconds (wall clock);
    ``anchor`` is ``time.monotonic()`` at ``begin()``.
    """

    __slots__ = ("entry_offset", "anchor", "marks", "values", "emitted")

    def __init__(self, entry_offset: float, anchor: float) -> None:
        self.entry_offset = entry_offset
        self.anchor = anchor
        self.marks: dict[str, float] = {"entry": anchor}
        self.values: dict[str, int] = {}
        self.emitted = False

    def render(self) -> str:
        """Return the ``key=value`` body of the log line (no prefix)."""
        parts: list[str] = []
        names = [name for name in MARK_ORDER if name in self.marks]
        names.extend(name for name in self.marks if name not in MARK_ORDER)
        for name in names:
            since_arrival = self.entry_offset + (self.marks[name] - self.anchor)
            parts.append(f"{name}={int(since_arrival * 1000)}")
        for name, value in self.values.items():
            parts.append(f"{name}={value}")
        return " ".join(parts)


_CURRENT: contextvars.ContextVar[TurnTiming | None] = contextvars.ContextVar(
    "turn_timing", default=None
)

Token = contextvars.Token


def enabled() -> bool:
    # TURN_TIMING_LOG_ENABLED: "1" (default) logs one [TURN_TIMING] line per
    # admitted turn; "0" restores the old behaviour (no timing object, no line).
    return os.environ.get("TURN_TIMING_LOG_ENABLED", "1") == "1"


def arrival_from_snowflake(snowflake: int) -> float:
    """Unix time (seconds) at which Discord created the message."""
    return ((snowflake >> 22) + DISCORD_EPOCH_MS) / 1000


def begin(message_id: object) -> Token[TurnTiming | None] | None:
    """Activate timing for the turn of ``message_id``; None when disabled."""
    if not enabled() or not isinstance(message_id, int) or message_id <= 0:
        return None
    entry_offset = time.time() - arrival_from_snowflake(message_id)
    return _CURRENT.set(TurnTiming(entry_offset, time.monotonic()))


def current() -> TurnTiming | None:
    return _CURRENT.get()


def mark(name: str) -> None:
    """Record ``name`` at the current time unless it was already recorded."""
    timing = _CURRENT.get()
    if timing is None or timing.emitted or name in timing.marks:
        return
    timing.marks.setdefault(name, time.monotonic())


def mark_when_done(future: object, name: str) -> None:
    """Mark ``name`` when ``future`` (an asyncio task) completes, if timing is on."""
    timing = _CURRENT.get()
    add_done_callback = getattr(future, "add_done_callback", None)
    if timing is None or add_done_callback is None:
        return

    def _done(_future: object) -> None:
        if not timing.emitted and name not in timing.marks:
            timing.marks.setdefault(name, time.monotonic())

    add_done_callback(_done)


def record(name: str, value: int) -> None:
    """Record an integer value (e.g. a duration in ms); first write wins."""
    timing = _CURRENT.get()
    if timing is None or timing.emitted:
        return
    timing.values.setdefault(name, int(value))


def incr(name: str, amount: int = 1) -> None:
    """Add ``amount`` to a per-turn counter."""
    timing = _CURRENT.get()
    if timing is None or timing.emitted:
        return
    timing.values[name] = timing.values.get(name, 0) + amount


def _is_messages_post(request: object) -> bool:
    if getattr(request, "method", None) != "POST":
        return False
    path = getattr(getattr(request, "url", None), "path", "")
    return isinstance(path, str) and path.endswith("/v1/messages")


async def httpx_request_hook(request: object) -> None:
    """httpx hook: each Messages API POST counts as one call; the first one
    ends the preparation phase (``prep_end``). Never raises: it runs inside
    every API request of the shared client."""
    try:
        if _CURRENT.get() is None or not _is_messages_post(request):
            return
        mark("prep_end")
        incr("api_calls")
    except Exception as exc:
        log.debug("turn timing request hook skipped: %s", exc)


async def httpx_response_hook(response: object) -> None:
    """httpx hook: response headers of the first Messages API call
    (``first_byte``; the SDK yields ``message_start`` right after them).
    Never raises (``httpx.Response.request`` raises when it is unset)."""
    try:
        if _CURRENT.get() is None:
            return
        if not _is_messages_post(getattr(response, "request", None)):
            return
        mark("first_byte")
    except Exception as exc:
        log.debug("turn timing response hook skipped: %s", exc)


def emit() -> None:
    """Log the active turn's line once; later calls and marks are ignored."""
    timing = _CURRENT.get()
    if timing is None or timing.emitted:
        return
    timing.marks.setdefault("end", time.monotonic())
    timing.emitted = True
    try:
        log.info("[TURN_TIMING] rid=%s %s", get_request_id(), timing.render())
    except Exception as exc:  # logging must never break a turn
        log.debug("turn timing emit failed: %s", exc)


def finish(token: Token[TurnTiming | None] | None, *, require: str | None = None) -> None:
    """Emit (only if mark ``require`` was recorded) and deactivate the timing."""
    if token is None:
        return
    try:
        timing = _CURRENT.get()
        if timing is not None and (require is None or require in timing.marks):
            emit()
    finally:
        _CURRENT.reset(token)


__all__ = [
    "MARK_ORDER",
    "TurnTiming",
    "arrival_from_snowflake",
    "begin",
    "current",
    "emit",
    "enabled",
    "finish",
    "httpx_request_hook",
    "httpx_response_hook",
    "incr",
    "mark",
    "mark_when_done",
    "record",
]
