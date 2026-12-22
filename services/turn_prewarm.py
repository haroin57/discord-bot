"""Start a turn's MCP selection and replay load while recall runs (#151 A4).

``call_with_tools`` runs ``_prepare_mcp_and_replay`` (MCP server selection plus
the JSONL replay load) only after recall and prompt building. Neither input
depends on the recall result, so ``on_message`` starts it in a tracked task as
soon as the turn holds its FIFO slot and has staged its request.
``call_with_tools`` consumes the result once, through :func:`take_or_run`, when
the key of its own call matches; on a mismatch, a failure or a cancelled
prewarm it runs the inline call exactly as before, so an exception from the
inline call propagates unchanged.

The OAuth token check is deliberately not prewarmed: a prewarm can be
cancelled, and cancelling an in-flight refresh could lose a rotated token.

``TURN_PREWARM_ENABLED`` (default ``"1"``) is read at :func:`start`.
"""

from __future__ import annotations

import asyncio
import contextvars
import importlib
import logging
import os
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

PrepareFn = Callable[[str, int, "int | None"], Awaitable[Any]]


class TurnPrewarm:
    """One prewarmed ``_prepare_mcp_and_replay`` result, consumable once."""

    __slots__ = ("key", "task", "consumed")

    def __init__(self, key: tuple, task: asyncio.Task) -> None:
        self.key = key
        self.task = task
        self.consumed = False


current_turn_prewarm: contextvars.ContextVar[TurnPrewarm | None] = contextvars.ContextVar(
    "current_turn_prewarm", default=None
)


def enabled() -> bool:
    # TURN_PREWARM_ENABLED: "1" (default) starts MCP selection + replay load
    # right after the turn is staged; "0" restores the old order (inline in
    # call_with_tools, after recall).
    return os.environ.get("TURN_PREWARM_ENABLED", "1") == "1"


def make_key(raw_user_text: str, channel_id: int, user_id: int | None) -> tuple:
    """Everything that influences the prepared result.

    The replay load reads the turn's conversation policy (provenance keys of
    private turns), so the policy object in effect is part of the key.
    """
    from services.work_context import current_conversation

    return (raw_user_text, channel_id, user_id, current_conversation.get())


def _consume_outcome(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


def start(
    *,
    raw_user_text: str,
    channel_id: int,
    user_id: int | None,
    track_task: Callable[..., asyncio.Task],
    prepare: PrepareFn | None = None,
) -> contextvars.Token[TurnPrewarm | None] | None:
    """Start the prewarm task and publish it to this turn's context.

    ``prepare`` defaults to the ``_prepare_mcp_and_replay`` that
    ``call_with_tools`` calls, looked up now so a patched one is honoured.
    """
    if not enabled():
        return None
    if prepare is None:
        # Looked up by name: the scoped mypy run checks this module without
        # following the import into services.claude_api.
        entry = importlib.import_module("services.claude_api.entry")
        prepare = entry._prepare_mcp_and_replay
    key = make_key(raw_user_text, channel_id, user_id)
    task = track_task(
        prepare(raw_user_text, channel_id, user_id), name="turn_prewarm",
    )
    task.add_done_callback(_consume_outcome)
    return current_turn_prewarm.set(TurnPrewarm(key, task))


async def take_or_run(
    prepare: PrepareFn,
    raw_user_text: str,
    channel_id: int,
    user_id: int | None,
) -> Any:
    """Return the prewarmed result once if it matches, else run ``prepare``."""
    state = current_turn_prewarm.get()
    if state is not None and not state.consumed:
        state.consumed = True
        task = state.task
        if state.key != make_key(raw_user_text, channel_id, user_id):
            task.cancel()
        else:
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                task.cancel()
                raise
            if not task.cancelled() and task.exception() is None:
                return task.result()
            log.debug("turn prewarm unusable; running MCP selection inline")
    return await prepare(raw_user_text, channel_id, user_id)


async def finish(token: contextvars.Token[TurnPrewarm | None] | None) -> None:
    """Cancel and drain this turn's prewarm task; deactivate it."""
    if token is None:
        return
    state = current_turn_prewarm.get()
    try:
        if state is not None:
            if not state.task.done():
                state.task.cancel()
            await asyncio.gather(state.task, return_exceptions=True)
    finally:
        current_turn_prewarm.reset(token)


__all__ = [
    "TurnPrewarm",
    "current_turn_prewarm",
    "enabled",
    "finish",
    "make_key",
    "start",
    "take_or_run",
]
