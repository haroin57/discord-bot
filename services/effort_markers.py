"""Per-message effort markers (ADR-0079).

A marker is the effort-only system message the Messages API reads as "reply
at this effort from here on": placed right after a user turn with new input it
applies to that turn's reply and holds until the next marker. Markers are
never stored. A user row keeps the level its turn asked for in ``effort``, and
every request rebuilds the markers from the rows with ``next_effort_marker``,
the one rule both the replay walk and the live turn use, so a replayed turn
carries the bytes it was sent with.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable
from contextvars import ContextVar
from typing import TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")

MID_CONVERSATION_OUTPUT_CONFIG_BETA = "mid-conversation-output-config-2026-07-01"
EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Models documented to take per-message effort (thinking on). Any other model
# gets the markers stripped at request time, so its requests do not change.
PER_MESSAGE_EFFORT_MODELS = (
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-mythos-5-2",
    "claude-mythos-5-1",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
)

# Level the pipeline routed this turn to (None: the configured effort).
current_turn_effort_route: ContextVar[str | None] = ContextVar(
    "current_turn_effort_route", default=None,
)
# Marker the agent loop appends right after the live user turn. The provider
# sets it around the first loop call of a request only, so auto-resume and
# revision turns (inside the stored expansion) never get one, as on replay.
live_effort_marker: ContextVar[dict | None] = ContextVar(
    "live_effort_marker", default=None,
)

# Set once when the API rejects the markers (fail-safe): from then on this
# process sends none and ignores stored levels. A restart re-enables them.
_disabled_reason: str | None = None

_REJECTIONS = (
    re.compile(r"messages\.\d+\.output_config: Extra inputs are not permitted"),
    re.compile(r"output_config\.effort requires a model that supports per-turn effort"),
    re.compile(
        r"(output_config|effort)[^\n]*thinking|thinking[^\n]*(output_config|effort)",
        re.IGNORECASE,
    ),
)


def effort_markers_enabled() -> bool:
    """EFFORT_ROUTER_ENABLED, unless the fail-safe turned markers off."""
    import config

    return bool(getattr(config, "EFFORT_ROUTER_ENABLED", False)) and _disabled_reason is None


def configured_effort() -> str:
    """The top-level effort every request sends (CLAUDE_EFFORT)."""
    import config

    return str(config.CLAUDE_EFFORT)


def effort_level(value: object) -> str | None:
    return value if isinstance(value, str) and value in EFFORT_LEVELS else None


def effort_marker(effort: str) -> dict:
    return {"role": "system", "content": [], "output_config": {"effort": effort}}


def is_effort_marker(message: object) -> bool:
    return (
        isinstance(message, dict)
        and message.get("role") == "system"
        and isinstance(message.get("output_config"), dict)
    )


def next_effort_marker(
    current: str, level: str | None, configured: str,
) -> tuple[str | None, str]:
    """Marker to place after a user turn with new input, and the level after it.

    ``current`` is the level in force before the turn (the configured effort
    at the start of the replay window). A turn that asked for ``level`` gets a
    marker when that differs from ``current``; a turn that asked for nothing
    gets a restore marker back to ``configured`` when ``current`` differs.
    """
    target = level or configured
    if target == current:
        return None, current
    return target, target


def requested_effort(forced: object, routed: object) -> str | None:
    """Level a turn asks for: a /effort override wins over the router."""
    return effort_level(forced) or effort_level(routed)


def live_marker(replay_current: object, level: str | None) -> dict | None:
    """Marker for the live user turn, continuing the replay walk.

    ``replay_current`` is the level in force after the replayed rows
    (``ReplayLoad.effort_current``; anything else means nothing was replayed),
    so this is the step the walk takes for the same row on the next request.
    """
    configured = configured_effort()
    current = replay_current if isinstance(replay_current, str) else configured
    marker, _ = next_effort_marker(current, level, configured)
    return effort_marker(marker) if marker is not None else None


async def with_live_marker(marker: dict | None, coro: Awaitable[T]) -> T:
    """Await one agent loop call with ``marker`` as its live effort marker."""
    token = live_effort_marker.set(marker)
    try:
        return await coro
    finally:
        live_effort_marker.reset(token)


def has_effort_markers(messages: object) -> bool:
    return isinstance(messages, list) and any(is_effort_marker(m) for m in messages)


def strip_effort_markers(messages: list[dict]) -> list[dict]:
    return [m for m in messages if not is_effort_marker(m)]


def supports_per_message_effort(model: str | None) -> bool:
    name = (model or "").strip().lower()
    return any(name == m or name.startswith(m + "-") for m in PER_MESSAGE_EFFORT_MODELS)


def markers_sendable(model: str | None) -> bool:
    return effort_markers_enabled() and supports_per_message_effort(model)


def is_effort_marker_rejection(exc: BaseException) -> bool:
    """A 400 that names the per-message effort field or its prerequisites."""
    if getattr(exc, "status_code", None) != 400:
        return False
    text = str(exc)
    return any(pattern.search(text) for pattern in _REJECTIONS)


def disable_effort_markers(reason: str) -> bool:
    """Turn markers off for the rest of the process; logs once."""
    global _disabled_reason
    if _disabled_reason is not None:
        return False
    _disabled_reason = reason
    log.warning(
        "effort markers disabled for this process (%s); stored levels are "
        "ignored until restart",
        reason,
    )
    return True
