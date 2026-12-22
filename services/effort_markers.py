"""Per-message effort markers (ADR-0079).

A marker is the effort-only system message the Messages API reads as "reply
at this effort from here on": placed right after a user turn it applies to that
turn's reply and holds until the next marker. The top-level effort never
changes per turn (changing it loses the message cache).

Markers are stored as sent, never derived. A user row carries
``effort_marker`` only when its request actually contained the marker, and
replay puts exactly the stored markers back. Inserting, moving or removing a
marker inside history that was already sent makes the API drop the thinking
blocks after it, so nothing here re-computes old markers. The live turn walks
the markers in the request it is building to find the level in force and adds
a marker only when the level it wants differs.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")

EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Models documented to take per-message effort (thinking on). Exact ids, plus
# an optional dated snapshot suffix; anything else never gets a marker.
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
_MODEL_RE = re.compile(
    "(?:" + "|".join(re.escape(m) for m in PER_MESSAGE_EFFORT_MODELS) + r")(?:-\d{8})?",
)

# 400 messages (the error's ``message`` field) that mean the API refused a
# marker. Both were seen on 2026-12-22: an invalid marker value, and a marker
# sent to a model without per-turn effort (claude-opus-4-8). Anything else is
# not ours to handle.
_REJECTIONS = (
    re.compile(r"^messages\.\d+\.output_config\b"),
    re.compile(r"^output_config\.effort requires a model that supports per-turn effort"),
)


@dataclass(frozen=True)
class EffortRoute:
    """What the pipeline's router decided from the message alone."""

    level: str | None
    chars: int = 0
    checks: dict[str, bool] = field(default_factory=dict)


# Router decision for this turn (None: router off or not consulted).
current_turn_effort_route: ContextVar[EffortRoute | None] = ContextVar(
    "current_turn_effort_route", default=None,
)
# Marker the agent loop appends right after the live user turn. The provider
# sets it around the loop call for the user turn only; the loop consumes it,
# so auto-resume, revision and nested (Agent tool) loops never get one.
live_effort_marker: ContextVar[dict | None] = ContextVar(
    "live_effort_marker", default=None,
)

# Fail-safe: model ids the API refused markers for, with the reason. Requests
# to them carry no marker until the process restarts.
_disabled: dict[str, str] = {}


def router_enabled() -> bool:
    import config

    return bool(getattr(config, "EFFORT_ROUTER_ENABLED", False))


def markers_replay_enabled() -> bool:
    import config

    return bool(getattr(config, "EFFORT_MARKERS_REPLAY", True))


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


def has_effort_markers(messages: object) -> bool:
    return isinstance(messages, list) and any(is_effort_marker(m) for m in messages)


def strip_effort_markers(messages: list[dict]) -> list[dict]:
    return [m for m in messages if not is_effort_marker(m)]


def stored_effort_marker(value: object) -> dict | None:
    """The marker a user row stored as sent, rebuilt verbatim (None: none)."""
    if isinstance(value, dict) and effort_level(value.get("effort")) is not None:
        return {"role": "system", "content": [], "output_config": dict(value)}
    return None


def level_in_effect(history: list[dict], top_level: str | None) -> str | None:
    """The effort the markers in ``history`` leave in force at its end."""
    current = top_level
    for message in history:
        if is_effort_marker(message):
            current = effort_level(message["output_config"].get("effort")) or current
    return current


def live_marker(
    history: list[dict], top_level: str | None, wanted: str | None,
) -> dict | None:
    """Marker for the live user turn: only when ``wanted`` is not in force.

    ``top_level`` is the request's top-level effort; ``wanted`` None means
    "the top-level effort", which restores it after an earlier marker.
    """
    target = effort_level(wanted) or effort_level(top_level)
    if target is None or target == level_in_effect(history, top_level):
        return None
    return effort_marker(target)


def requested_effort(forced: object, route: object) -> str | None:
    """Level a turn asks for: a /effort override wins over the router."""
    level = getattr(route, "level", None)
    return effort_level(forced) or effort_level(level)


async def with_live_marker(marker: dict | None, coro: Awaitable[T]) -> T:
    """Await one agent loop call with ``marker`` as its live effort marker."""
    token = live_effort_marker.set(marker)
    try:
        return await coro
    finally:
        live_effort_marker.reset(token)


def _model_key(model: str | None) -> str:
    return (model or "").strip().lower()


def supports_per_message_effort(model: str | None) -> bool:
    return _MODEL_RE.fullmatch(_model_key(model)) is not None


def markers_disabled_for(model: str | None) -> bool:
    return _model_key(model) in _disabled


def markers_sendable(model: str | None, fallback_models: tuple[str, ...] = ()) -> bool:
    """True when a request to ``model`` may carry markers.

    ``model`` and every model the server may switch the same request to
    (``fallback_models``) must take them, and none may have been refused by
    the fail-safe. EFFORT_MARKERS_REPLAY=0 turns them all off.
    """
    if not markers_replay_enabled():
        return False
    return all(
        supports_per_message_effort(m) and not markers_disabled_for(m)
        for m in (model, *fallback_models)
    )


def server_fallback_models(model: str | None) -> tuple[str, ...]:
    """Models the server may answer a request to ``model`` with.

    Mirrors the ``fallbacks`` body field the request declares (only for
    families that accept it). The client-side refusal retry is not here: it
    sends its own request, and the loop drops markers from it when the
    retry model does not take them (``messages_for_model``).
    """
    import config

    target = config.refusal_fallback_target(model)
    if (
        target
        and config.SERVER_SIDE_FALLBACK_ENABLED
        and config.server_side_fallback_supported(model)
    ):
        return (target,)
    return ()


def request_markers_sendable(model: str | None) -> bool:
    return markers_sendable(model, server_fallback_models(model))


def messages_for_model(messages: list[dict], model: str | None) -> list[dict]:
    """``messages`` as sent to ``model``: without markers if it cannot take them.

    The history itself is not changed, so the marker the turn sent to its
    primary model is still stored as sent.
    """
    if not has_effort_markers(messages) or markers_sendable(model):
        return messages
    return strip_effort_markers(messages)


def rejection_message(exc: BaseException) -> str:
    """The API error's ``message`` field ("" when there is none)."""
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return error["message"]
    return ""


def is_effort_marker_rejection(exc: BaseException) -> bool:
    """A 400 whose message names the per-message effort field."""
    if getattr(exc, "status_code", None) != 400:
        return False
    message = rejection_message(exc)
    return any(pattern.search(message) for pattern in _REJECTIONS)


def disable_effort_markers(model: str | None, reason: str) -> bool:
    """Stop sending markers to ``model`` for the rest of the process."""
    key = _model_key(model)
    if not key or key in _disabled:
        return False
    _disabled[key] = reason
    log.warning(
        "effort markers disabled for %s in this process (%s); requests to it "
        "carry none until restart",
        key, reason,
    )
    return True
